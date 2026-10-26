"""Bounded, verified HTTPS and exact offline REST replay. Never record bodies."""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import ssl
from dataclasses import dataclass
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urlsplit
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

from contracts.assistant_v2.models import PromptManifest
from contracts.assistant_v2.rules import dependency_hash
from scr.shared.service_auth import ServiceAuthConfigurationError, ServiceAuthError, ServiceAuthRequest, ServiceAuthSettings, ServicePurpose, sign_http_request, verify_http_request
from tools.raven_linkage.client import Client, LinkageError, NoRedirect, RestError, load_token

MAX_BYTES = 4 * 1024 * 1024


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


class Refused(Exception):
    """Messages are fixed local codes; never propagate remote exception text."""

    def __init__(self, code, *, http_status=None):
        super().__init__(code)
        self.http_status = http_status



def delete_capability(body, context):
    feature = body.get('delete_completion')
    return (isinstance(context.get('site'), str) and bool(context['site'])
        and re.fullmatch('[0-9a-f]{40}', context.get('release_commit', '')) is not None
        and re.fullmatch('[0-9a-f]{32}', context.get('run_id', '')) is not None
        and isinstance(feature, dict) and feature.get('signed') is True
        and isinstance(body.get('hooks'), list) and type(body.get('schema_version')) is int
        and body.get('schema') == 'acceptance-v2-evidence' and body.get('schema_version') == 2
        and body.get('release_commit') == context.get('release_commit') and body.get('content_free') is True
        and body.get('operator_required') == [] and {'delete', 'purge'}.issubset(body.get('hooks', []))
        and feature == {'revision': 'delete-completion-v1', 'route': '/v2/acceptance/native_delete',
            'intent_route': '/v2/acceptance/cleanup_intent', 'selectors': ['run_id', 'doctype', 'name'],
            'resources': ['File', 'LMS Enrollment'], 'signed': True})


def validate_cleanup_proof(proof, *, doctype, name, kind):
    request = proof.get('request', {})
    resource = proof.get('resource', {})
    keys = {'site', 'run_id', 'doctype', 'name'} | ({'owner_pseudonym', 'course_id'} if doctype == 'LMS Enrollment' else set())
    if (doctype not in {'File', 'LMS Enrollment'} or set(resource) != keys or resource.get('doctype') != doctype
        or resource.get('name') != name or request.get('target') != 'evidence' or request.get('method') != 'GET'
        or request.get('path') != '/v2/acceptance/' + kind
        or request.get('params') != {k: resource[k] for k in ('run_id', 'doctype', 'name')}
        or not resource.get('site') or not resource.get('run_id') or not resource.get('name')):
        raise Refused('native_cleanup_contract_required')
    if doctype == 'LMS Enrollment' and (not resource.get('course_id') or not resource.get('owner_pseudonym')
        or request.get('claims', {}).get('owner_pseudonym') != resource['owner_pseudonym']
        or not request.get('claims', {}).get('channel_id')):
        raise Refused('native_cleanup_principal_required')


def validate_delete_plan(plan):
    """Validate EVERY future action before the first live mutation, including cleanup."""
    context = plan['context']
    if (not re.fullmatch('[0-9a-f]{32}', context.get('run_id', ''))
        or not re.fullmatch('[0-9a-f]{64}', context.get('cleanup_course_id', ''))):
        raise Refused('cleanup_plan_bindings_required')
    for group in ('canary', 'revoke', 'restore_enrollment', 'cleanup'):
        for action in plan[group]:
            request = action['request']
            parts = unquote(request['path']).split('/')
            doctype = parts[3]
            method = request['method']
            if method == 'DELETE':
                if len(parts) != 5:
                    raise Refused('native_cleanup_contract_required')
                validate_cleanup_proof(action.get('delete_evidence', {}), doctype=doctype, name=parts[4], kind='native_delete')
            elif method == 'POST' and doctype in {'File', 'LMS Enrollment'}:
                captures = [key for key, path in action.get('capture', {}).items() if path == 'data.name']
                if len(captures) != 1:
                    raise Refused('creation_cleanup_capture_required')
                validate_cleanup_proof(action.get('cleanup_intent', {}), doctype=doctype,
                    name='${' + captures[0] + '}', kind='cleanup_intent')
            else:
                continue
            proof = action['delete_evidence'] if method == 'DELETE' else action['cleanup_intent']
            bound = expand({k: v for k, v in proof['resource'].items() if k != 'name'}, context)
            claims = expand(proof['request'].get('claims', {}), context)
            if bound['site'] != context['site'] or bound['run_id'] != context['run_id']:
                raise Refused('cleanup_plan_bindings_required')
            owner = bound.get('owner_pseudonym', context['owner_a'])
            channels = {context['owner_a']: context['channel_a'], context['owner_b']: context['channel_b']}
            if (owner not in channels or claims != {'owner_pseudonym': owner, 'channel_id': channels[owner]}
                or doctype == 'LMS Enrollment' and bound['course_id'] != context['cleanup_course_id']):
                raise Refused('native_cleanup_principal_required')


@dataclass
class Reply:
    status: int
    body: dict


def expand(value, context):
    """Literal substitutions only. Path segments are quoted; nothing is evaluated."""
    if isinstance(value, str) and re.fullmatch(r"\$\{[a-z_][a-z_0-9]*\}", value):
        key = value[2:-1]
        if key not in context:
            raise Refused("missing_binding")
        return context[key]
    if isinstance(value, str):
        def replacement(match):
            if match[1] not in context:
                raise Refused("missing_binding")
            return str(context[match[1]])
        return re.sub(r"\$\{([a-z_][a-z_0-9]*)\}", replacement, value)
    if isinstance(value, dict):
        return {key: expand(item, {k: quote(str(v), safe="") for k, v in context.items()} if key == "path" else context) for key, item in value.items()}
    if isinstance(value, list):
        return [expand(item, context) for item in value]
    return value


class Replay:
    """Synthetic sanitized recordings, matched by target AND exact request."""
    def __init__(self, records):
        self.records = records
        self.position = 0
        self.calls = []

    def send(self, spec, context):
        request = expand(spec, context)
        if self.position >= len(self.records):
            raise Refused("fixture_exhausted")
        recorded = self.records[self.position]
        # Synthetic transcripts bind a fresh question digest into the actual
        # wire manifest. Derive only its canonical hash, never execute templates.
        if recorded.get("derive_manifest_digest"):
            manifest = PromptManifest.model_validate(expand(recorded["body"]["manifest"], context))
            context[manifest.answer_mode + "_manifest_digest"] = dependency_hash(manifest)
        record = expand(recorded, context)
        if record["request"] != request:
            raise Refused("fixture_request_mismatch")
        self.position += 1
        self.calls.append(request)
        return Reply(record["status"], record.get("body", {}))

    def finish(self):
        if self.position != len(self.records):
            raise Refused("fixture_not_consumed")


class NativeClient(Client):
    """Keep native HTTP status, including Frappe's DELETE 202/message envelope."""
    def request_reply(self, method, path, *, params=None, data=None, timeout=20):
        if not path.startswith("/api/") or "?" in path or "#" in path:
            raise Refused("invalid_rest_path")
        url = self.site + path + ("?" + urlencode(params) if params else "")
        request = Request(url, method=method, data=None if data is None else json.dumps(data).encode(), headers={
            "Authorization": "token " + self._token, "Accept": "application/json", "Content-Type": "application/json"})
        try:
            with self._opener.open(request, timeout=timeout) as response:
                status = response.status
                allowed = (200, 202, 204) if method == "DELETE" else (200, 201)
                if status not in allowed:
                    return Reply(status, {})
                if response.headers.get("Content-Encoding"):
                    raise Refused("compressed_response_refused")
                raw = response.read(MAX_BYTES + 1)
        except HTTPError as error:
            status = error.code
            error.close()
            return Reply(status, {})
        except (URLError, TimeoutError, OSError, HTTPException):
            raise Refused("transport_unavailable") from None
        if len(raw) > MAX_BYTES:
            raise Refused("response_too_large")
        if status == 204 and not raw:
            return Reply(status, {})
        try:
            body = json.loads(raw, object_pairs_hook=unique_object)
        except (ValueError, UnicodeError, RecursionError):
            raise Refused("invalid_response_json") from None
        if not isinstance(body, dict) or "exc" in body or "exception" in body:
            raise Refused("invalid_rest_envelope")
        return Reply(status, body)


class Live:
    def __init__(self, targets, *, timeout=20):
        self.targets = targets
        self.timeout = timeout
        self.clients = {}
        self.response_replay = ResponseReplay()
        self.delete_release = None
        self.session_binding = None
        self.opener = build_opener(ProxyHandler({}), NoRedirect(), HTTPSHandler(context=ssl.create_default_context(cafile=os.getenv("SSL_CERT_FILE"))))

    def start_session(self, context):
        """Capabilities are the mandatory first request of each bound live session."""
        binding = (context.get('site'), context.get('release_commit'), context.get('run_id'))
        if self.session_binding == binding:
            return
        if self.session_binding is not None:
            raise Refused('delete_capability_required_before_mutation')
        if 'evidence' not in self.targets:
            raise Refused('delete_capability_required_before_mutation')
        self.session_binding = binding
        try:
            self.send({'target': 'evidence', 'method': 'GET', 'path': '/v2/bridge/evidence/capabilities'}, context)
            if self.delete_release != binding:
                raise Refused('delete_capability_required_before_mutation')
        except Exception:
            self.session_binding = None
            self.delete_release = None
            raise

    def send(self, spec, context):
        # Health-only clients lack a run binding. Every bound session with an
        # evidence target starts with the signed capability, including probes.
        if ('evidence' in self.targets and all(context.get(k) for k in ('site', 'release_commit', 'run_id'))
            and spec.get('path') != '/v2/bridge/evidence/capabilities'):
            self.start_session(context)
        spec = expand(spec, context)
        target = spec["target"]
        config = self.targets[target]
        origin = config["origin"]
        parsed = urlsplit(origin)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise Refused("invalid_https_origin")
        path, method = spec["path"], spec["method"]
        if path == "/v2/bridge/evidence/capabilities":
            self.delete_release = None
        if not path.startswith("/") or path.startswith("//") or "?" in path or "#" in path or ".." in path:
            raise Refused("invalid_request_path")
        if target in {"admin", "student_a", "student_b"}:
            if method != 'GET' and self.delete_release != (context.get('site'), context.get('release_commit'), context.get('run_id')):
                raise Refused('delete_capability_required_before_mutation')
            if target not in self.clients:
                self.clients[target] = NativeClient(origin, load_token(config["token_env"], config.get("token_file")))
            try:
                return self.clients[target].request_reply(method, path, params=spec.get("params"), data=spec.get("data"))
            except RestError as error:
                return Reply(error.status, {})
        if method != "GET":
            raise Refused("service_mutation_refused")
        query = urlencode(spec.get("params", {}))
        url = origin.rstrip("/") + path + ("?" + query if query else "")
        headers = {"Accept": "application/json"}
        response_auth = None
        if config.get("keyring_file"):
            auth = ServiceAuthSettings.from_keyring_file(environment="production", authority=parsed.netloc,
                keyring_file=config["keyring_file"], replay_redis_url="redis://unused.invalid/0")
            purpose = ServicePurpose(config["purpose"])
            if path.startswith(('/v2/bridge/evidence', '/v2/acceptance/')) and purpose != ServicePurpose.EVIDENCE:
                raise Refused('dedicated_evidence_purpose_required')
            facts = ServiceAuthRequest("GET", "https", parsed.netloc, path, query, {}, b"")
            claims = spec.get('claims', config)
            if not config.get("response_keyring_file"):
                raise Refused("response_keyring_required")
            response_auth = ServiceAuthSettings.from_keyring_file(environment="production", authority=parsed.netloc,
                keyring_file=config["response_keyring_file"], replay_redis_url="redis://unused.invalid/0")
            headers.update(sign_http_request(facts, key=auth.signing_key(purpose=purpose, site=context["site"]),
                owner_user_id=claims["owner_pseudonym"], channel_id=claims["channel_id"], nonce=secrets.token_urlsafe(24)))
        elif target not in {"api", "gateway", "retrieval"} or path not in {"/readyz", "/v1/health/ready"}:
            raise Refused("evidence_hmac_required")
        try:
            with self.opener.open(Request(url, headers=headers, method="GET"), timeout=self.timeout) as response:
                if response.headers.get("Content-Encoding"):
                    raise Refused("compressed_response_refused")
                raw = response.read(MAX_BYTES + 1)
                status = response.status
                response_headers = list(response.headers.items())
        except HTTPError as error:
            status = error.code
            error.close()
            return Reply(status, {})
        except (URLError, TimeoutError, OSError, HTTPException):
            raise Refused("transport_unavailable") from None
        if len(raw) > MAX_BYTES:
            raise Refused("response_too_large")
        if response_auth is not None:
            normalized = {}
            for name, value in response_headers:
                if name.lower() in normalized:
                    raise Refused("duplicate_response_header")
                normalized[name.lower()] = value
            response_facts = ServiceAuthRequest("GET", "https", parsed.netloc, path, query, normalized, raw)
            try:
                principal = asyncio.run(verify_http_request(response_facts, settings=response_auth,
                    purpose=ServicePurpose.RESULT_WRITE, expected_site=context["site"], replay_store=self.response_replay,
                    require_owner_channel=True))
                if (principal.owner_user_id, principal.channel_id) != (claims["owner_pseudonym"], claims["channel_id"]):
                    raise Refused("response_binding_mismatch")
            except (ServiceAuthError, ServiceAuthConfigurationError):
                raise Refused("response_signature_refused") from None
        try:
            body = json.loads(raw, object_pairs_hook=unique_object)
        except (ValueError, UnicodeError, RecursionError):
            raise Refused("invalid_response_json") from None
        if not isinstance(body, dict):
            raise Refused("invalid_response_shape")
        if path == '/v2/bridge/evidence/capabilities':
            self.delete_release = ((context.get('site'), context.get('release_commit'), context.get('run_id'))
                if status == 200 and response_auth is not None and delete_capability(body, context) else None)
            self.session_binding = self.delete_release
        return Reply(status, body)

    def finish(self):
        pass


class ResponseReplay:
    """One CLI run owns this ledger; a new run never resumes an old journal.

    Keep all verified nonces for the run, including pending responses. Refuse
    exhaustion instead of dropping replay protection. No Redis or native access.
    """
    def __init__(self):
        self.seen = set()

    async def consume(self, *, key, ttl_seconds):  # noqa: ARG002 - retain every nonce until this CLI run ends
        if key in self.seen or len(self.seen) >= 65536:
            return False
        self.seen.add(key)
        return True


TRANSPORT_ERRORS = (Refused, LinkageError, ServiceAuthError, ServiceAuthConfigurationError,
    ValueError, KeyError, TypeError, AttributeError, IndexError, OSError, HTTPException, RecursionError)
