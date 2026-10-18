"""Project bootstrap purpose seeds into the strict frozen runtime formats.

Seeds never become service credentials. HMAC labels separate every purpose;
AES, cursor and retrieval capabilities use independent random source material.
All writes go through prepare_secrets' private atomic staging transaction.
"""
import base64
import hashlib
import hmac
import json

WIRE = {'control': ('jobs', 'chat-metadata'), 'files': ('library-admin',), 'results': ('result-write',), 'gateway': ('gateway',)}


def service_records(raw, family):
    result = []
    for seed in json.loads(raw):
        for purpose in WIRE[family]:
            derived = hmac.digest(base64.b64decode(seed['secret'], validate=True), ('assistant-v2:' + purpose).encode(), hashlib.sha256)
            result.append({**seed, 'key_id': seed['key_id'] + '-' + purpose, 'purpose': purpose,
                           'secret': base64.b64encode(derived).decode()})
    return result


def project(*, out, site, seeds, put, secret, no_bench):
    def write(relative, value):
        put(out / relative, (json.dumps(value, sort_keys=True) + '\n').encode())
    records = {family: service_records(seeds[family], family) for family in WIRE}
    write('runtime/api/inbound.keyring', records['control'] + records['files'])
    write('runtime/api/response.keyring', records['results'])
    write('runtime/dispatcher/gateway.keyring', records['gateway'])
    write('runtime/gateway/inbound.keyring', records['gateway'])
    for name, services in [('parts', ('api', 'mediated-writer')), ('text', ('dispatcher', 'mediated-writer'))]:
        key = bytes.fromhex(secret('keys/' + name + '-aes.key', size=32).decode())
        value = [{'site': site, 'key_id': name + '-aes-v1', 'key_b64': base64.b64encode(key).decode(), 'status': 'active'}]
        for service in services:
            write('runtime/' + service + '/' + name + '.keyring', value)
    cursor = secret('keys/cursor.key')
    put(out / 'runtime/api/cursor.key', cursor + b'\n')
    retrieval = secret('keys/retrieval-token.key')
    for service in ('dispatcher', 'mediated-writer', 'retrieval'):
        put(out / ('runtime/' + service + '/retrieval-token.key'), retrieval + b'\n')
    # An explicit shared sealing capability is exported to native Vault. It is
    # distinct from every signed request key and exists only in the gateway.
    sealing = bytes.fromhex(secret('keys/result-sealing.key', size=32).decode())
    encoded = base64.b64encode(sealing).decode()
    write('runtime/gateway/sealing.keyring', [{'site': site, 'key_id': 'result-aes-v1', 'key_b64': encoded, 'status': 'active'}])
    if not no_bench:
        write('bench/outbound.keyring', records['control'])
        write('bench/library.keyring', records['files'])
        write('bench/response.keyring', records['results'])
        write('bench/answer-vault.keyring', {'keys': {'result-aes-v1': encoded}})
