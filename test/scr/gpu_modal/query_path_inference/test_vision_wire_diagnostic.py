"""No model/network: privacy, one-shot, exact serialized bytes and failure isolation."""
import base64
from copy import deepcopy
import hashlib
from io import BytesIO
import json
import logging

from PIL import Image
import pytest

from scr.gpu_modal.query_path_inference import vision_wire_diagnostic as diagnostic

RID = "9b339c21-52f7-4e18-a9f9-d4adb54e471b"


def _body():
    image = BytesIO()
    Image.new("RGB", (64, 64), (255, 0, 0)).save(image, format="PNG")
    raw = image.getvalue()
    uri = "data:image/png;base64," + base64.b64encode(raw).decode()
    return {"rid": RID, "model": "MODEL_SECRET", "messages": [
        {"role": "system", "content": "SYSTEM_SECRET"},
        {"role": "user", "content": [{"type": "text", "text": "USER_SECRET"},
            {"type": "image_url", "image_url": {"url": uri}}]}],
        "max_tokens": 512, "n": 1, "stream": True, "response_format": {"private": "SCHEMA_SECRET"},
        "UNKNOWN_SECRET_KEY": "UNKNOWN_SECRET_VALUE"}, raw, uri


def _records(caplog):
    return [json.loads(r.getMessage().removeprefix("vision_wire_diagnostic "))
            for r in caplog.records if r.name == diagnostic.__name__]


@pytest.mark.parametrize("configured", [None, "00000000-0000-0000-0000-000000000000"])
def test_disabled_or_mismatched_gate_does_no_metadata_or_image_work(monkeypatch, configured):
    body, _, _ = _body()
    def forbidden(*args): raise AssertionError("metadata must not run")
    monkeypatch.setattr(diagnostic, "_metadata", forbidden)
    observer = diagnostic.VisionWireDiagnostic(configured)
    observer.observe(body, b"unchanged")
    assert observer.consumed is False


def test_one_shot_privacy_metadata_and_no_mutation(caplog):
    caplog.set_level(logging.WARNING, logger=diagnostic.__name__)
    body, raw, uri = _body()
    before = deepcopy(body)
    payload = json.dumps(body, separators=(",", ":")).encode()
    observer = diagnostic.VisionWireDiagnostic(RID)
    observer.observe(body, payload)
    observer.observe(body, payload)
    records = _records(caplog)
    assert len(records) == 1 and observer.consumed is True
    record = records[0]
    assert record["payload_sha256"] == hashlib.sha256(payload).hexdigest()
    assert record["unknown_key_count"] == 1
    assert record["image_count"] == 1
    assert record["images"] == [{"decoded_sha256": hashlib.sha256(raw).hexdigest(), "byte_size": len(raw),
        "media_type": "image/png", "width": 64, "height": 64,
        "data_uri_sha256": hashlib.sha256(uri.encode()).hexdigest()}]
    assert record["sampling"] == {key: "not_explicit" for key in diagnostic._SAMPLING_KEYS}
    for secret in ["SYSTEM_SECRET", "USER_SECRET", "MODEL_SECRET", "SCHEMA_SECRET",
                   "UNKNOWN_SECRET_KEY", "UNKNOWN_SECRET_VALUE", uri, base64.b64encode(raw).decode()]:
        assert secret not in caplog.text
    assert body == before


@pytest.mark.parametrize("value,expected", [(0, 0), (0.7, 0.7), (-1, -1), (float('nan'), 'not_numeric_finite'),
    (float('inf'), 'not_numeric_finite'), (True, 'not_numeric_finite'), ('SAMPLING_SECRET', 'not_numeric_finite'),
    ({'SECRET': 'VALUE'}, 'not_numeric_finite'), (10**1000, 'not_numeric_finite')])
def test_sampling_only_reports_explicit_bounded_finite_numbers(value, expected, caplog):
    body, _, _ = _body()
    body['temperature'] = value
    diagnostic.VisionWireDiagnostic(RID).observe(body, b"payload")
    assert _records(caplog)[0]['sampling']['temperature'] == expected
    assert 'SAMPLING_SECRET' not in caplog.text


def test_collection_failure_consumes_gate_and_never_logs_error_details(monkeypatch, caplog):
    calls = []
    def broken(*args):
        calls.append(1)
        raise RuntimeError("SECRET_ERROR_CONTENT")
    monkeypatch.setattr(diagnostic, '_metadata', broken)
    observer = diagnostic.VisionWireDiagnostic(RID)
    observer.observe({'rid': RID}, b'payload')
    observer.observe({'rid': RID}, b'payload')
    assert len(calls) == 1
    assert _records(caplog) == [{'event':'vision_wire_diagnostic', 'schema_version':1,
                                'status':'capture_failed', 'request_id':RID}]
    assert 'SECRET_ERROR_CONTENT' not in caplog.text


def test_logging_failure_never_escapes_and_gate_stays_consumed(monkeypatch):
    def broken(*args, **kwargs): raise RuntimeError('SECRET_LOG_FAILURE')
    monkeypatch.setattr(diagnostic._LOG, 'warning', broken)
    body, _, _ = _body()
    observer = diagnostic.VisionWireDiagnostic(RID)
    observer.observe(body, b'payload')
    assert observer.consumed is True
