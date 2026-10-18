import base64
import json
import secrets
from dataclasses import replace

import pytest

from contracts.assistant_v2.rules import ContractRefusal
from scr.exchange.keys import load_keys
from scr.shared.service_auth import ServiceAuthConfigurationError, ServicePurpose


def test_service_material_cannot_be_shared_between_purposes_or_sites(world):
    key = world.keys[ServicePurpose.JOBS]
    for changed in (replace(key, key_id="TEST-copy", purpose=ServicePurpose.CHAT_METADATA), replace(key, key_id="TEST-copy", site="other.test")):
        settings = replace(world.auth, keys=(key, changed))
        with pytest.raises(ServiceAuthConfigurationError):
            settings.validate()


def test_aes_key_rotation_encrypts_with_active_key_and_keeps_retiring_decryption(tmp_path):
    path = tmp_path / 'keys.json'
    active, retiring = secrets.token_bytes(32), secrets.token_bytes(32)
    rows = [dict(site='university.test', key_id=identifier, key_b64=base64.b64encode(key).decode(), status=status)
            for identifier, key, status in [('TEST-new', active, 'active'), ('TEST-old', retiring, 'retiring')]]
    path.write_text(json.dumps(rows))
    path.chmod(0o600)
    lookup = load_keys(path)
    assert lookup('university.test') == ('TEST-new', active)
    assert lookup('university.test', 'TEST-old') == ('TEST-old', retiring)
    with pytest.raises(ContractRefusal):
        lookup('other.test', 'TEST-old')
    path.chmod(0o644)
    with pytest.raises(RuntimeError):
        load_keys(path)
