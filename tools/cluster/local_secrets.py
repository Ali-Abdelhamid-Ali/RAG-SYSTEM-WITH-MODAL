"""Generate persistent synthetic-only credentials; never copy university/Compose secrets."""
from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import secrets


def bundle(namespace: str) -> dict[str, dict[str, str]]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    if namespace not in {'rag-assistant', 'rag-shadow'}:
        raise ValueError('synthetic namespace required')
    def token():
        return secrets.token_hex(32)
    def private(key):
        return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                 serialization.NoEncryption()).decode()
    now = datetime.now(timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'RAG synthetic local CA')])
    ca = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(ca_key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
          .not_valid_after(now + timedelta(days=90)).add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
          .sign(ca_key, hashes.SHA256()))
    ca_pem = ca.public_bytes(serialization.Encoding.PEM).decode()
    def certificate(service):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cert = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, service)]))
                .issuer_name(subject).public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=30))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(service), x509.DNSName(service + '.' + namespace + '.svc'), x509.DNSName('localhost')]), False)
                .sign(ca_key, hashes.SHA256()))
        return cert.public_bytes(serialization.Encoding.PEM).decode(), private(key)
    gateway_cert, gateway_key = certificate('gateway')
    api_cert, api_key = certificate('api')
    fake_cert, fake_key = certificate('fake-modal')
    purposes = ['jobs','chat-metadata','library','library-admin','admin','result-write','native-read','stream-relay','gateway','native-feedback']
    records = [{'key_id':purpose+'-v1', 'purpose':purpose, 'site':'fake-frappe',
                'secret':base64.b64encode(secrets.token_bytes(32)).decode(), 'status':'active','not_after':None}
               for purpose in purposes]
    db_password, root_password, read_password, qdrant_key, gateway_token = (token() for _ in range(5))
    fqdn = 'mariadb-rag.' + namespace + '.svc.cluster.local'
    frappe_key = token() + ':' + token()
    result = {
        'rag-app-env':{'DATABASE_URL':f'mysql+pymysql://rag_app:{db_password}@mariadb-rag:3306/rag_assistant',
                       'RAVEN_CHAT_SERVICE_TOKEN':token(),'RAVEN_CHAT_CURSOR_SECRET':token(),
                       'MODEL_GATEWAY_API_KEY':gateway_token,'RAVEN_LIBRARY_QDRANT_API_KEY':qdrant_key,
                       'RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD':'true'},
        'rag-gateway-env':{'GATEWAY_API_KEYS':gateway_token,'MODAL_PROXY_TOKEN':token(),
                           'MEDMO_SERVER_URL':'https://fake-modal:8080','BGE_SERVER_URL':'https://fake-modal:8080',
                           'RERANKER_SERVER_URL':'https://fake-modal:8080','HYBRID_BGE_SERVER_URL':'https://fake-modal:8080',
                           'GPU_SCALE_URL':'https://fake-modal:8080/scale'},
        'rag-app-files':{'api-runtime.json':json.dumps(records),'frappe-assistant.key':frappe_key,
                         'frappe-service.key':frappe_key,'internal-ca.crt':ca_pem,'metrics-token':token()},
        'rag-api-tls':{'tls.crt':api_cert,'tls.key':api_key},
        'rag-fake-modal-tls':{'tls.crt':fake_cert,'tls.key':fake_key},
        'rag-gateway-files':{'gateway-inbound.json':json.dumps([r for r in records if r['purpose']=='gateway']),
                             'tls.crt':gateway_cert,'tls.key':gateway_key,'ca-bundle.pem':ca_pem},
        'rag-database':{'mariadb_app_password':db_password,'mariadb_root_password':root_password,
                        'exporter.my.cnf':f'[client]\nuser=rag_monitor\npassword={read_password}\nhost=127.0.0.1\nport=3306\n'},
        'rag-qdrant':{'QDRANT__SERVICE__API_KEY':qdrant_key},
        'rag-scaler':{'mysql-connection':f'rag_monitor:{read_password}@tcp({fqdn}:3306)/rag_assistant',
                       'QUEUE_METRICS_DATABASE_URL':f'mysql+pymysql://rag_monitor:{read_password}@{fqdn}:3306/rag_assistant'},
        'rag-ingress-ca':{'ca.crt':ca_pem},
        'rag-local-db-init':{'10-local.sql':f"CREATE USER IF NOT EXISTS 'rag_monitor'@'%' IDENTIFIED BY '{read_password}';\nGRANT SELECT ON rag_assistant.* TO 'rag_monitor'@'%';\nGRANT PROCESS, REPLICATION CLIENT ON *.* TO 'rag_monitor'@'%';\n"},
        'grafana-admin':{'admin-user':'local-admin','admin-password':token()},
    }
    return result


def load_or_create(state: Path, namespace: str) -> dict:
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    if state.stat().st_mode & 0o077:
        raise ValueError('state directory must have mode 0700')
    path = state / ('synthetic-secrets-' + namespace + '.json')
    if path.exists():
        if path.is_symlink() or path.stat().st_mode & 0o077:
            raise ValueError('private regular secret bundle required')
        return json.loads(path.read_text())
    value = bundle(namespace)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'w') as output:
        json.dump(value, output)
    return value


def documents(values: dict, namespace: str) -> list[dict]:
    return [{'apiVersion':'v1','kind':'Secret','metadata':{'name':name,'namespace':'monitoring' if name=='grafana-admin' else namespace},
             'type':'Opaque','data':{key:base64.b64encode(value.encode()).decode() for key,value in keys.items()}}
            for name,keys in values.items()]
