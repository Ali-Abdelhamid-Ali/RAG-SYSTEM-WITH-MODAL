# ruff: noqa: F811 -- pytest injects the imported native fixture by name
"""Actual Bridge pump → signed HTTP exchange → runner → encrypted Vault, offline.

SQLite here is a portable store double, never evidence for MariaDB lock semantics.
The native DB/HTTP/inference doubles make no sockets or external service calls.
"""
import asyncio
import base64
import importlib
import json
import secrets
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from bridge.tests.v2_double import site as site  # noqa: F401
from contracts.assistant_v2.models import PromptDependency
from contracts.assistant_v2.rules import ContractRefusal, sha256
from scr.DB.crud.jobs import bound_job, db_now
from scr.DB.models.assistant_v2 import DerivativeText, Permit, Result
from scr.permits.service import PermitService
from scr.runner.dispatcher import Dispatcher
from scr.shared.assistant_v2 import stage_hash
from scr.stores.library.encrypted_text import EncryptedTextStore
from scr.stores.library.qdrant_boundary import Candidate
from scr.stores.library.retrieval_v2 import RunnerRetrieval
from scr.stores.library.tuple_schema import EmbeddingSchema, chunk_id
from test.scr.v2_support import World, deployment, pins


def test_a0_offline_flow(site, monkeypatch, tmp_path, caplog):
    world = World(database_url="sqlite:///" + str(tmp_path / "runner.db"))
    try:
        _flow(site, monkeypatch, tmp_path, world, caplog)
    finally:
        world.client.close()
        world.engine.dispose()


def _flow(site, monkeypatch, tmp_path, world, caplog):
    control = importlib.import_module('raven_chat_bridge.control')
    auth = importlib.import_module('raven_chat_bridge.service_auth')
    transport = importlib.import_module('raven_chat_bridge.transport')
    vault = importlib.import_module('raven_chat_bridge.vault')
    models = importlib.import_module('raven_chat_bridge.v2_models')
    core = importlib.import_module('scr.shared.service_auth')
    site.f.local.site = 'university.test'
    site.f.conf.update(raven_service_auth_api_authority='rag.test', raven_chat_service_url='https://rag.test')
    site.policy.provision_site_lock()
    active_pins = pins().model_copy(update={'policy_version': '1'})
    active_deployment = deployment()
    site.f.conf['assistant_manifest_pins'] = {'pins': active_pins.model_dump(mode='json'), 'deployment': active_deployment.model_dump(mode='json')}
    keyfile = tmp_path / 'vault.json'
    keyfile.write_text(json.dumps({'keys': {'TEST-vault': base64.b64encode(world.vault_key).decode()}}))
    keyfile.chmod(0o600)
    site.f.conf['assistant_vault_keyring_file'] = str(keyfile)
    monkeypatch.setattr(auth, '_core', lambda: core)
    monkeypatch.setattr(auth, 'settings', lambda purpose: world.response_auth if purpose == 'result-write' else world.auth)
    # Run actual pump scheduling with a bounded fake idle delay.
    ticks = iter(range(0, 1000000, 4))
    monkeypatch.setattr(control, 'time', SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda _: None))
    wire_responses = []

    class Response:
        def __init__(self, response):
            self.response = response
            self.status_code, self.headers = response.status_code, response.headers
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            self.response.close()
        def iter_content(self, chunk_size):
            yield self.response.content

    def http(method, url, *, data, headers, **_options):
        # This fake is the only transport: real HMAC middleware and response
        # verification still execute. No transaction may span the HTTP hop.
        assert site.trace[-1] == ('close',)
        world.clear_rate()
        response = world.client.request(method, url, content=data, headers=headers)
        wire_responses.append(response.content)
        assert response.status_code == 200, response.text
        return Response(response)

    monkeypatch.setattr(transport.requests, 'request', http)
    site.events.enqueue_student_message(site.f.get_doc('Raven Message', 'q-a'))
    source = next(iter(site.rows[site.storage.OUTBOX].values()))
    site.f.db.commit()
    resource = core_resource = site.policy.resources(site.f.session.user, 'C')[0][0]
    # Normalize native wire snapshots at the component boundary.
    from contracts.assistant_v2.models import AcademicTuple
    resource = AcademicTuple.model_validate(core_resource.model_dump(mode='json'))
    chunk = b'OFFLINE_PROTECTED_CHUNK_CANARY'
    identifier = chunk_id(resource, 0)
    dependency = PromptDependency(dependency_id=identifier, kind='chunk', digest=sha256(chunk), version=resource.resource_version, resource=resource)
    service = PermitService(world.sessions)

    class Repository:
        rows = {}
        def put_batch(self, rows):
            self.rows.update({row.chunk_id: row for row in rows})
        def fetch_batch(self, *, tenant, chunk_ids):
            assert tenant == resource.site
            return [self.rows[key] for key in chunk_ids]

    store = EncryptedTextStore(repository=Repository(), keys={'TEST-chunk': secrets.token_bytes(32)}, active_key_id='TEST-chunk', permits=service,
        permit_digest=lambda manifest: stage_hash(manifest.binding, 'text-rerank', manifest.pins.policy_version, manifest.dependencies))
    encrypted = store.seal_batch(resource=resource, chunks={0: chunk})[0]
    with world.sessions.begin() as session:
        session.add(DerivativeText(site=resource.site, dependency_id=identifier, version=resource.resource_version,
            resource_json=resource.model_dump(mode='json'), digest=dependency.digest, generation=1, key_id=encrypted.key_id,
            nonce=encrypted.nonce, ciphertext=encrypted.ciphertext, state='active', created_at=db_now(session), expires_at=db_now(session)+timedelta(days=1)))

    class Boundary:
        schema = EmbeddingSchema(active_pins.embedding_digest, 'a'*64)
        def search(self, *, scope, **_options):
            assert scope.any_of == [resource]
            return [Candidate(identifier, .9, resource, 0, dependency.digest, self.schema.collection('academic'))]

    embeddings = SimpleNamespace(embed_texts=lambda *_args, **_kwargs: [[0.0]*1024])
    reranker = SimpleNamespace(score=lambda *_args, **_kwargs: [1.0])
    used = []
    answer = b'OFFLINE_ANSWER_CANARY'

    class Gateway:
        def generate(self, request):
            assert chunk.decode() in request.prompt
            service.consume(request.permit, binding=request.manifest.binding, stage='generation', dependency_hash=request.dependency_hash)
            used.append(request.permit.permit_id)
            with pytest.raises(ContractRefusal):
                service.consume(request.permit, binding=request.manifest.binding, stage='generation', dependency_hash=request.dependency_hash)
            return world.sealer.seal(result_id=request.request_id, manifest=request.manifest, plaintext=answer, now_ms=0)

    dispatcher = Dispatcher(world.sessions, retrieval=RunnerRetrieval(boundary=Boundary(), embeddings=embeddings, reranker=reranker),
                            text_store=store, gateway=Gateway(), pins=active_pins, deployment=active_deployment)

    errors = []
    send = control._send
    def checked_send(*args, **kwargs):
        try:
            return send(*args, **kwargs)
        except Exception as error:
            errors.append(error)
            raise
    monkeypatch.setattr(control, '_send', checked_send)

    async def run():
        await asyncio.to_thread(control.pump)
        if errors:
            raise errors[0]
        task = asyncio.create_task(dispatcher.run_once())
        for _ in range(150):
            await asyncio.to_thread(control.pump)
            if errors:
                task.cancel()
                raise errors[0]
            if task.done():
                break
            await asyncio.sleep(.01)
        assert await asyncio.wait_for(task, 2)
        for _ in range(3):
            await asyncio.to_thread(control.pump)

    asyncio.run(run())
    assert len(used) == 1
    assert site.rows[site.storage.OUTBOX][source['name']]['state'] == 'complete'
    assert len(site.rows[site.storage.VAULT]) == 1
    row = next(iter(site.rows[site.storage.VAULT].values()))
    # Result transport, SQL, native card and realtime never carry plaintext.
    for wire in wire_responses:
        assert answer not in wire and chunk not in wire
    with world.sessions() as session:
        assert bound_job(session, models.Binding.model_validate(json.loads(row['manifest_json'])['binding'])).state == 'delivered'
        result = session.scalar(select(Result))
        assert result.state == 'receipted' and answer not in result.ciphertext
        assert len(session.scalars(select(Permit).where(Permit.consumed_at.is_not(None))).all()) == 3
    card = site.rows['Raven Message'][row['card_id']]
    assert answer.decode() not in card['text'] and chunk.decode() not in card['text']
    assert set(json.loads(card['text'])) == {'type', 'answer_id', 'job_id', 'status'}
    viewed = vault.view_answer(row['name']).get_json()['message']
    assert viewed['answer'] == answer.decode()
    assert viewed['answer_mode'] == 'grounded'
    assert viewed['citations'] == [{'label': 'S1', 'dependency_id': identifier, 'attribution': 'evidence-derived'}]
    site.state['enrolled'] = False
    with pytest.raises(PermissionError):
        vault.view_answer(row['name'])
    assert 'CANARY' not in caplog.text and 'CANARY' not in repr(site.realtime)
