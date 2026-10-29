"""Purposes come from the API's gate; keyrings are bridge-side, private and local-site only."""
from __future__ import annotations

import json
import re

import pytest

from scr.main import create_app
from scr.shared.service_auth import ServicePurpose
from test.tools.dev_console._support import SECRETS, secret_forms, write_bridge_keyrings, write_keyring
from tools.dev_console.config import identity_by_key
from tools.dev_console.signing import (
    KEYRING_FILES,
    Claims,
    ClaimsRefused,
    ConsoleSigner,
    SigningUnavailable,
    claims_for,
    purpose_for_path,
)

#: The security scheme the API documents for each purpose (``scr/main.py``).
_SCHEME_PURPOSE = {
    "RavenJobsSignature": ServicePurpose.JOBS,
    "RavenMetadataSignature": ServicePurpose.CHAT_METADATA,
    "RavenAdminSignature": ServicePurpose.ADMIN,
    "RavenLibrarySignature": ServicePurpose.LIBRARY,
    "RavenLibraryAdminSignature": ServicePurpose.LIBRARY_ADMIN,
}
_HEALTH = {
    ("/v1/health/chat/live", "GET"),
    ("/v1/health/chat/ready", "GET"),
    ("/v1/health/live", "GET"),
    ("/v1/health/ready", "GET"),
}
# 43 before M8.2 (2026-10-12) removed the six analytics/training operations.
_MINIMUM_OPERATIONS = 37


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "placeholder", path)


def test_every_rendered_operation_has_the_purpose_the_api_documents_for_it(monkeypatch) -> None:
    """Set equality over the rendered schema: the console signs what the gate demands.

    Scanned from ``app.openapi()`` (FastAPI defers ``include_router``, so
    ``app.routes`` would be empty) with an anti-vacuity floor.  WS4: the
    retired bridge's operations are mounted explicitly, so every family the
    console can sign is in the scan.
    """

    monkeypatch.setenv("LEGACY_BRIDGE_ROUTES_ENABLED", "true")
    schema = create_app().openapi()
    documented: dict[tuple[str, str], ServicePurpose | None] = {}
    for path, methods in schema["paths"].items():
        for method, operation in methods.items():
            security = operation.get("security") or []
            names = {name for requirement in security for name in requirement}
            assert len(names) <= 1, (path, method, names)
            documented[(path, method.upper())] = _SCHEME_PURPOSE[names.pop()] if names else None
    assert len(documented) >= _MINIMUM_OPERATIONS

    console = {operation: purpose_for_path(_concrete(operation[0])) for operation in documented}

    assert console == documented
    assert {operation for operation, purpose in console.items() if purpose is None} == _HEALTH


def test_the_console_holds_exactly_the_bridge_signing_keyrings() -> None:
    assert dict(KEYRING_FILES) == {
        "bridge-outbound.json": frozenset({ServicePurpose.JOBS, ServicePurpose.CHAT_METADATA}),
        "bridge-library.json": frozenset({ServicePurpose.LIBRARY, ServicePurpose.LIBRARY_ADMIN}),
        "bridge-admin.json": frozenset({ServicePurpose.ADMIN}),
    }
    signed = {purpose for purposes in KEYRING_FILES.values() for purpose in purposes}
    gated = {purpose_for_path(path) for path in (
        "/v1/raven/jobs", "/v1/chats/x", "/v1/data/x", "/v1/admin/academic-resources", "/v1/admin/x",
    )}
    assert signed == gated


def test_all_bridge_keyrings_load_and_a_missing_one_only_drops_its_purposes(tmp_path) -> None:
    full = ConsoleSigner.from_keyring_dir(write_bridge_keyrings(tmp_path / "full"), api_authority="rag-chat-api:8080")
    assert full.purposes == frozenset(ServicePurpose) - {
        ServicePurpose.NATIVE_READ, ServicePurpose.RESULT_WRITE, ServicePurpose.STREAM_RELAY, ServicePurpose.GATEWAY, ServicePurpose.NATIVE_FEEDBACK,
    }
    partial = ConsoleSigner.from_keyring_dir(
        write_bridge_keyrings(tmp_path / "partial", skip=("bridge-admin.json",)), api_authority="rag-chat-api:8080"
    )
    assert ServicePurpose.NATIVE_FEEDBACK not in full.purposes
    assert ServicePurpose.ADMIN not in partial.purposes


def test_a_keyring_for_another_site_stops_the_console(tmp_path) -> None:
    directory = write_bridge_keyrings(tmp_path / "keys")
    write_keyring(directory / "bridge-library.json", KEYRING_FILES["bridge-library.json"], site="erp.university.edu")
    with pytest.raises(SigningUnavailable, match="site other than raven.localhost") as refused:
        ConsoleSigner.from_keyring_dir(directory, api_authority="rag-chat-api:8080")
    assert not any(form in str(refused.value) for form in secret_forms())


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda path: path.chmod(0o644), "must be a private regular file"),
        (lambda path: write_keyring(path, {ServicePurpose.JOBS}), "wrong purposes"),
        (lambda path: path.write_text("[{\"secret\": \"" + "A" * 40 + "\"}]", encoding="utf-8"), "could not be loaded"),
    ],
)
def test_an_unsafe_or_wrong_keyring_is_refused_without_quoting_it(tmp_path, mutate, message) -> None:
    directory = write_bridge_keyrings(tmp_path / "keys")
    mutate(directory / "bridge-outbound.json")
    with pytest.raises(SigningUnavailable, match=message) as refused:
        ConsoleSigner.from_keyring_dir(directory, api_authority="rag-chat-api:8080")
    assert refused.value.__cause__ is None
    assert refused.value.__context__ is None or refused.value.__suppress_context__
    assert "A" * 40 not in str(refused.value)
    assert not any(form in str(refused.value) for form in secret_forms())


def test_a_symlinked_keyring_is_refused(tmp_path) -> None:
    directory = write_bridge_keyrings(tmp_path / "keys", skip=("bridge-admin.json",))
    real = write_keyring(tmp_path / "elsewhere.json", KEYRING_FILES["bridge-admin.json"])
    (directory / "bridge-admin.json").symlink_to(real)
    with pytest.raises(SigningUnavailable, match="private regular file"):
        ConsoleSigner.from_keyring_dir(directory, api_authority="rag-chat-api:8080")


def test_claims_follow_the_gate_policy_of_each_family() -> None:
    student = identity_by_key("student-1")
    assert claims_for("/v1/raven/jobs", student, "abc") == Claims(student.user_id, "abc")
    assert claims_for("/v1/chats/x", student, "abc") == Claims(student.user_id, "abc")
    assert claims_for("/v1/data/documents", student, "abc") == Claims(student.user_id, None)
    assert claims_for("/v1/admin/academic-resources", student, None) == Claims(student.user_id, None)
    assert claims_for("/v1/admin/identity-retirements", student, "abc") == Claims(None, None)
    assert claims_for("/v1/health/live", None, None) == Claims(None, None)
    for path, identity, channel, code in (
        ("/v1/raven/jobs", None, "abc", "dev_console_identity_required"),
        ("/v1/raven/jobs", student, None, "dev_console_channel_required"),
        ("/v1/data/my-files", None, None, "dev_console_identity_required"),
    ):
        with pytest.raises(ClaimsRefused) as refused:
            claims_for(path, identity, channel)
        assert refused.value.code == code


def test_the_signer_never_renders_a_secret(tmp_path) -> None:
    signer = ConsoleSigner.from_keyring_dir(write_bridge_keyrings(tmp_path / "keys"), api_authority="rag-chat-api:8080")
    rendered = repr(signer) + repr(signer._settings) + json.dumps(sorted(p.value for p in signer.purposes))
    assert SECRETS and not any(form in rendered for form in secret_forms())


def test_the_set_equality_detects_a_gate_that_drops_a_family(monkeypatch) -> None:
    """Mutation check: if the gate stopped covering ``/v1/chats``, the sweep fails."""

    import scr.integrations.service_auth as service_auth

    real = service_auth._route_policy

    def without_chats(scope):
        return None if scope.get("path", "").startswith("/v1/chats") else real(scope)

    monkeypatch.setattr(service_auth, "_route_policy", without_chats)
    assert purpose_for_path("/v1/chats/x") is None
    with pytest.raises(AssertionError):
        test_every_rendered_operation_has_the_purpose_the_api_documents_for_it(monkeypatch)


def test_generic_console_cannot_sign_native_source_revision(tmp_path):
    signer=ConsoleSigner.from_keyring_dir(write_bridge_keyrings(tmp_path/'keys'),api_authority='rag-chat-api:8080')
    with pytest.raises(SigningUnavailable,match='no keyring holds'):
        signer.sign(purpose=ServicePurpose.NATIVE_FEEDBACK,method='PATCH',url=None,
                    body=b'{"feedback":"like","native_source_revision":1}',claims=None,content_type='application/json')
