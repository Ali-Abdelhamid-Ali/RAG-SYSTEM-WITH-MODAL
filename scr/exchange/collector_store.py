"""Private signed metadata handoff from independent operator-local collectors.

The API only reads. No HTTP upload, arbitrary executable/provider import, native
credentials, Frappe connection, or log/content reader exists on Host3. Producers
call publish locally after collecting observations; each authority has its own
key. Missing, stale, wrong-authority or cross-binding records fail closed.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from contracts.assistant_v2.models import ErrorCode
from contracts.assistant_v2.rules import ContractRefusal, canonical_json
from scr.exchange.observations import HOOKS, delete_identity

AUTHORITIES = {'delete_writer': 'writer', 'native_delete': 'native', 'delete_native': 'native', 'cleanup_intent': 'native',
    'index': 'writer', 'purge': 'writer', 'modal_execution': 'modal', 'failure': 'fault',
    'lifecycle': 'lifecycle', 'hygiene': 'hygiene', 'status': 'native', 'negative': 'native',
    'revocation_barrier': 'native', 'revocation_state': 'native', 'error_log': 'native', 'network': 'network'}
FORBIDDEN = {'question', 'answer', 'prompt', 'text', 'content', 'ciphertext', 'ciphertext_b64', 'nonce', 'nonce_b64',
    'key_id', 'secret', 'password', 'token', 'email', 'native_owner', 'envelope_json', 'manifest_json', 'error', 'traceback'}
# A closed key vocabulary prevents a new nested field becoming a content tunnel.
KEYS = set('''run_id binding site job_id owner_pseudonym channel_id source_id source_revision sequence status card_id answer_id answer_mode
state resource kind resource_id resource_version course_id lesson_id placement_id semester_id version_id pdf_sha256 readback_verified
request_id http_request_id modal_http_request_id execution_id deployment started_at_ms completed_at_ms account_verified network_destination_verified
app_name deployment_id workspace model_id content_manifest_sha256 tokenizer_sha256 image_digest template_digest policy_version policy_digest
compute_region routing_region gpu approval_version cold_start_policy cold_start_approval_version min_containers max_containers buffer_containers target_concurrency max_concurrency
stage decision held_before_release held_before_view checkpoint_id issued_at_ms enrolled revoked_at_ms decided_at_ms next_release
released_bytes_after_revoke general_fallback_requests hold_released authorised fault fault_scope upstream_attempted native_status
fallback_requests plaintext_logged card_plaintext fault_restored status_evidence events payload cause committed_at_ms published_at_ms
reconnect vault_committed_at_ms terminal outcome retrieved_resources cited_resources fallback_used
complete samples component collected records content_sha256 forbidden_matches scanned_canary_digests backend_to_frappe_connections
error_log finished_at_ms error_count_before error_count_after error_groups method n tombstone_id writer_receipt_id writer_fenced
producers_drained vector_count text_count vault_count duplicate edit restart event_id replayed_event_id submissions_observed job_count
receipt_count card_count upstream_dispatches vault_id previous_binding previous_release stale_events_applied instance_before instance_after
sequence_before sequence_after cursor_before cursor_after durable_snapshot destination_allowed evidence_sha256 doctype name resources job_ids intent_id intent_sha256 owner_approval_sha256
created_at_ms expires_at_ms deleted_at_ms observed_at_ms native_absent native_cleanup_at_ms writer_cleanup_at_ms
site_timezone started_at_utc finished_at_utc absence_verified absence_evidence counts
catalog_count encrypted_chunk_count in_flight_writers unknown_writers vector_counts'''.split())
MAX_BYTES = 98304
COUNTS = set('''source_revision resource_version sequence released_bytes_after_revoke general_fallback_requests fallback_requests
records forbidden_matches backend_to_frappe_connections error_count_before error_count_after n vector_count text_count vault_count
submissions_observed job_count receipt_count card_count upstream_dispatches stale_events_applied sequence_before sequence_after
cursor_before cursor_after min_containers max_containers buffer_containers target_concurrency max_concurrency
catalog_count encrypted_chunk_count in_flight_writers unknown_writers'''.split())
FLAGS = set('''readback_verified account_verified network_destination_verified held_before_release held_before_view enrolled
hold_released authorised upstream_attempted plaintext_logged card_plaintext fault_restored terminal fallback_used complete
collected writer_fenced producers_drained destination_allowed native_absent absence_verified'''.split())


def refused():
    raise ContractRefusal(ErrorCode.UNAVAILABLE)


def native_window(value):
    """Validate the native timezone projection without widening other strings."""
    fields = {'site_timezone', 'started_at_utc', 'finished_at_utc'}
    if not fields.intersection(value):
        return
    if not (fields | {'started_at_ms', 'finished_at_ms'}).issubset(value):
        refused()
    zone = value['site_timezone']
    if (not isinstance(zone, str) or len(zone) > 255
            or re.fullmatch(r'[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*', zone) is None):
        refused()
    try:
        ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError):
        refused()
    stamps = []
    for key in ('started', 'finished'):
        raw = value[key + '_at_utc']
        if (not isinstance(raw, str) or len(raw) > 32 or re.fullmatch(
                r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)', raw) is None):
            refused()
        try:
            stamp = datetime.fromisoformat(raw)
        except ValueError:
            refused()
        epoch = value[key + '_at_ms']
        delta = stamp - datetime(1970, 1, 1, tzinfo=UTC)
        if (type(epoch) is not int or epoch < 0
                or epoch != (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000):
            refused()
        stamps.append(stamp)
    if stamps[1] < stamps[0]:
        refused()


def metadata(value, depth=0):
    if depth > 20:
        refused()
    if isinstance(value, dict):
        if not set(value).issubset(KEYS) or FORBIDDEN.intersection(value):
            refused()
        native_window(value)
        for key, item in value.items():
            if key == 'vector_counts':
                # Dynamic keys are allowed ONLY for content-free collection
                # counters, never as a new arbitrary nested metadata tunnel.
                if (not isinstance(item, dict) or not 1 <= len(item) <= 1000
                        or any(not isinstance(k, str) or re.fullmatch(r'assistant_(?:academic|private)_(?:dense|hybrid)_v2_[0-9a-f]{64}', k) is None
                            or type(v) is not int or v < 0 for k, v in item.items())):
                    refused()
                continue
            if key in {'site_timezone', 'started_at_utc', 'finished_at_utc'}:
                continue  # Validated together above, including their exact types.
            if item is not None and (key in COUNTS or key.endswith('_at_ms')) and (type(item) is not int or item < 0):
                refused()
            if key in FLAGS and type(item) is not bool:
                refused()
            metadata(item, depth + 1)
    elif isinstance(value, list):
        if len(value) > 1000:
            refused()
        for item in value:
            metadata(item, depth + 1)
    elif isinstance(value, str):
        if value not in ('Session Stopped', 'LMS Enrollment') and re.fullmatch(r'[A-Za-z0-9_.:/-]{1,255}', value) is None:
            refused()
    elif value is not None and type(value) not in (bool, int):
        refused()


def private_bytes(path, maximum=MAX_BYTES):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > maximum:
            refused()
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            return stream.read(maximum + 1)
    finally:
        os.close(fd)


class CollectorStore:
    def __init__(self, root, keys, *, release_commit, commissioned_hooks=(), signing_keys=None):
        self.root = Path(root)
        info = self.root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or re.fullmatch('[0-9a-f]{40}', release_commit) is None:
            refused()
        if any(role not in set(AUTHORITIES.values()) or len(key) != 32 for role, key in keys.items()):
            refused()
        if len(set(keys.values())) != len(keys):
            refused()
        self.keys, self.release_commit = keys, release_commit
        self.signing_keys = signing_keys or {}
        self.hooks = tuple(commissioned_hooks)
        if 'delete' in self.hooks and not {'native', 'writer'}.issubset(keys):
            refused()
        if not set(self.hooks).issubset((*HOOKS, 'delete')) or (set(HOOKS).issubset(self.hooks) and not set(AUTHORITIES.values()).issubset(keys)):
            refused()

    @classmethod
    def for_operator(cls, root, private_keys, *, public_keys=None, **kwargs):
        signers = {role: Ed25519PrivateKey.from_private_bytes(key) for role, key in private_keys.items()}
        keys = {**(public_keys or {}), **{role: key.public_key().public_bytes_raw() for role, key in signers.items()}}
        return cls(root, keys, signing_keys=signers, **kwargs)

    @classmethod
    def configured(cls):
        path = os.environ.get('ASSISTANT_ACCEPTANCE_COLLECTORS_FILE')
        if not path:
            return None
        config = json.loads(private_bytes(path))
        keys = json.loads(private_bytes(config['observer_public_key_file']))
        return cls(config['directory'], {role: base64.b64decode(key, validate=True) for role, key in keys.items()},
            release_commit=config['release_commit'], commissioned_hooks=config['commissioned_hooks'])

    def path(self, kind, principal, selectors):
        if kind not in AUTHORITIES:
            refused()
        identity = [kind, principal.site, principal.owner_user_id, principal.channel_id, selectors]
        return self.root / (hashlib.sha256(canonical_json(identity)).hexdigest() + '.json')

    def publish(self, kind, principal, selectors, payload, *, observed_at_ms, expires_at_ms):
        """Local authority composition only. No API endpoint calls this method."""
        metadata(payload)
        metadata(selectors)
        now = time.time_ns() // 1_000_000
        if not (type(observed_at_ms) is int and type(expires_at_ms) is int
                and observed_at_ms <= now < expires_at_ms <= observed_at_ms + 30 * 86400000):
            refused()
        frame = {'kind': kind, 'site': principal.site, 'owner_pseudonym': principal.owner_user_id,
            'channel_id': principal.channel_id, 'selectors': selectors, 'payload': payload,
            'observed_at_ms': observed_at_ms, 'expires_at_ms': expires_at_ms, 'release_commit': self.release_commit}
        key = self.signing_keys.get(AUTHORITIES[kind])
        if key is None:
            refused()  # The API's verifier-only configuration cannot publish.
        signature = base64.b64encode(key.sign(b'acceptance-observation-v2\0' + canonical_json(frame))).decode()
        raw = canonical_json({'observation': frame, 'signature': signature})
        if len(raw) > MAX_BYTES:
            refused()
        target = self.path(kind, principal, selectors)
        fd, temporary = tempfile.mkstemp(dir=self.root)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def read(self, kind, principal, selectors):
        target = self.path(kind, principal, selectors)
        try:
            item = json.loads(private_bytes(target))
        except FileNotFoundError:
            raise ContractRefusal(ErrorCode.UNAVAILABLE) from None
        frame = item['observation']
        try:
            Ed25519PublicKey.from_public_bytes(self.keys[AUTHORITIES[kind]]).verify(
                base64.b64decode(item['signature'], validate=True), b'acceptance-observation-v2\0' + canonical_json(frame))
        except (InvalidSignature, ValueError):
            refused()
        if (frame['kind'], frame['site'], frame['owner_pseudonym'], frame['channel_id'], frame['selectors'], frame['release_commit']) != (
                kind, principal.site, principal.owner_user_id, principal.channel_id, selectors, self.release_commit):
            refused()
        now = time.time_ns() // 1_000_000
        if not frame['observed_at_ms'] <= now < frame['expires_at_ms'] <= frame['observed_at_ms'] + 30 * 86400000:
            refused()
        payload = frame['payload']
        metadata(payload)
        if 'binding' in payload and any(payload['binding'].get(k) != v for k, v in (
                ('site', principal.site), ('owner_pseudonym', principal.owner_user_id), ('channel_id', principal.channel_id))):
            # Operator collectors use source-specific routing claims for bound
            # observations, just like the existing SQL chain projection.
            refused()
        for name in ('run_id', 'source_id', 'source_revision', 'stage', 'answer_mode', 'request_id', 'doctype', 'name'):
            if name in selectors and name in payload and payload[name] != selectors[name]:
                refused()
        if kind in ('native_delete', 'delete_native', 'delete_writer', 'cleanup_intent'):
            delete_identity(payload, selectors, principal)
            if not now < frame['expires_at_ms'] <= payload['expires_at_ms']:
                refused()
        return payload

    def expire(self, *, now_ms=None):
        now_ms = now_ms if now_ms is not None else time.time_ns() // 1_000_000
        removed = 0
        for path in list(self.root.glob('*.json'))[:10000]:
            if json.loads(private_bytes(path))['observation']['expires_at_ms'] <= now_ms:
                path.unlink()
                removed += 1
        return removed
