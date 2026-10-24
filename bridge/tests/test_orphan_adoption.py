# ruff: noqa: F811 -- imported native fixtures
"""Expired acceptance resources require a fresh, signed, scoped authority transfer."""
import base64
import copy
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from bridge.tests.test_acceptance_collectors import RUN
from bridge.tests.test_delete_completion import cleanup as cleanup
from bridge.tests.test_delete_completion import writer_frame
from bridge.tests.test_v2_runtime import sealed
from bridge.tests.v2_double import A
from bridge.tests.v2_double import site as site

OLD = '8fe7f6a37b958a9f9f1d764266013d4d'
TEMP = '8fc488a5d9'
ORIGINAL = '56f730f04a'
SOURCE = 'q-a'  # Portable delivery fixture; same source/card/Vault shape as 7o2vsbpjma.


@pytest.fixture
def orphan(site, cleanup, tmp_path, monkeypatch):
    native, signer = cleanup
    real_now = site.storage.now_ms
    start = real_now() - 10000
    clock = [start + 1000]
    monkeypatch.setattr(site.storage, 'now_ms', lambda: real_now() if clock[0] is None else clock[0])
    old = site.f.conf['assistant_acceptance_runs'].pop(RUN)
    old.update(started_at_ms=start, expires_at_ms=start + 5000)
    site.f.conf['assistant_acceptance_runs'][OLD] = old
    temporary = site.rows['File'].pop('temporary')
    temporary.update(name=TEMP, file_name='acceptance-' + OLD + '.pdf', owner='operator',
        file_url='/private/files/acceptance.pdf', attached_to_field='content',
        creation=site.storage.utc(start + 100), modified=site.storage.utc(start + 100))
    site.rows['File']['PDF'].update(attached_to_doctype='', attached_to_name='', attached_to_field='')
    site.rows['File'][TEMP] = temporary
    native.bind_cleanup(OLD, 'File', TEMP)
    source = site.rows['Raven Message'].pop('q-a')
    source.update(name=SOURCE, creation=site.storage.utc(start + 1), modified=site.storage.utc(start + 1))
    site.rows['Raven Message'][SOURCE] = source
    # Use the actual delivery, card signature and ready encrypted Vault code.
    site.f.session.user = A
    vault, control, models, rules, result, job = sealed(site, tmp_path)
    native.bind(result.binding)
    vault.store_result(result, job)
    resource = next(d.resource for d in result.manifest.dependencies if d.resource is not None)
    event = models.CatalogEvent(event_id='orphan-catalog', idempotency_key='d' * 64,
        catalog=models.CatalogVersion(catalog_id='orphan-catalog', catalog_version=1, resource=resource,
            source_digest='e' * 64, byte_length=1, page_count=1, upload_id='orphan-upload', part_count=1, generation=1))
    site.put(site.storage.OUTBOX, 'orphan-catalog', site='university.invalid', event_type='catalog',
        source_id=TEMP, state='complete', payload_json=event.model_dump_json())
    receipt = site.storage.row(site.storage.INBOX, site.storage.identity('receipt', 'university.invalid', result.result_id))
    assert receipt['vault_id'] and receipt['card_id']
    site.rows[site.storage.VAULT][receipt['vault_id']]['key_id'] = 'result-aes-v2'
    site.f.db.commit()
    clock[0] = real_now()
    site.f.conf.update(assistant_generation_enabled=False, assistant_general_answer_enabled=False,
        assistant_library_push_enabled=False)
    site.f.session.user = 'operator'
    current = {**old, 'started_at_ms': clock[0] - 1, 'expires_at_ms': clock[0] + 3600000,
        'owner_approval_sha256': 'b' * 64}
    site.f.conf['assistant_acceptance_runs'][RUN] = current
    monkeypatch.setattr(site.f.db, 'count', lambda dt: len(site.rows.get(dt, {})), raising=False)
    native.begin_run(RUN)
    native.prepare_orphan_adoption(RUN, OLD)
    key = Ed25519PrivateKey.generate()
    public = tmp_path / 'owner.json'
    public.write_text(json.dumps({'owner': base64.b64encode(key.public_key().public_bytes_raw()).decode()}))
    public.chmod(0o600)
    site.f.conf['assistant_acceptance_adoption_public_key_file'] = str(public)
    original_bytes = b'%PDF-original-canary'
    site.put('File', ORIGINAL, is_private=1, file_url='/private/files/original.pdf',
        attached_to_doctype='', attached_to_name='', attached_to_field='', get_content=lambda **_kwargs: original_bytes)
    monkeypatch.setattr(site.Doc, 'save', lambda doc: site.rows[doc.doctype][doc.name].update(vars(doc)), raising=False)
    monkeypatch.setattr(site.f, 'delete_doc', lambda dt, name: site.rows[dt].pop(name), raising=False)
    monkeypatch.setattr(site.f.db, 'delete', lambda dt, filters: site.rows[dt].pop(filters['name']), raising=False)
    def approve(inventory=None, *, original_content=None):
        inventory = inventory or native.orphan_inventory(RUN, OLD)
        original_content = original_bytes if original_content is None else original_content
        action = {k: inventory[k] for k in ('old_run_id', 'new_run_id', 'inventory_sha256')}
        target = site.f.conf['assistant_acceptance_runs'][inventory['new_run_id']]
        action.update(owner_approval_sha256=target['owner_approval_sha256'], starts_at_ms=target['started_at_ms'],
            expires_at_ms=target['expires_at_ms'], original_file={'name': ORIGINAL,
                'sha256': hashlib.sha256(original_content).hexdigest(), 'attached_to_field': 'content'})
        return {'action': action, 'signature': base64.b64encode(key.sign(native.ORPHAN_DOMAIN + native.cleanup_bytes(action))).decode()}
    return SimpleNamespace(native=native, signer=signer, key=key, approve=approve, old=old, current=current,
        clock=clock, result=result, receipt=receipt, original_bytes=original_bytes)


def test_exact_expired_shapes_preview_adopt_delete_complete_then_restore(site, orphan):
    p = orphan; n = p.native
    old_intent = copy.deepcopy(n._cleanup_row(OLD, 'File', TEMP))
    with pytest.raises(PermissionError): n.cleanup_inventory(OLD)
    inventory = n.orphan_inventory(RUN, OLD)
    assert inventory['files'] == [{'doctype': 'File', 'name': TEMP, 'intent_sha256': old_intent['payload_digest']}]
    assert inventory['children'] == [{'job_id': p.result.binding.job_id, 'source_id': SOURCE,
        'source_revision': p.result.binding.source_revision, 'card_id': p.receipt['card_id'], 'vault_id': p.receipt['vault_id']}]
    assert 'ANSWER CANARY' not in json.dumps(inventory) and '@' not in json.dumps(inventory)
    before = set(site.rows[site.storage.INBOX])
    n.orphan_inventory(RUN, OLD)
    assert set(site.rows[site.storage.INBOX]) == before
    approval = p.approve(inventory)
    adopted = n.adopt_orphans(RUN, OLD, approval)
    assert n._orphan_read(site.storage.row(site.storage.INBOX, site.storage.identity('acceptance-adoption', OLD))) == adopted
    assert n.adopt_orphans(RUN, OLD, approval) == adopted
    assert n._cleanup_row(OLD, 'File', TEMP) == old_intent

    intent = n.cleanup_intent(RUN, 'File', TEMP)
    assert intent['expires_at_ms'] == p.current['expires_at_ms']
    with pytest.raises(PermissionError): n.finish_orphan_adoption(RUN, OLD, {})
    assert site.rows['File'][ORIGINAL]['attached_to_name'] == '' and SOURCE in site.rows['Raven Message']
    n.cleanup_deleting(site.f.get_doc('File', TEMP))
    del site.rows['File'][TEMP]
    site.f.db.commit()
    observed = n.native_delete(RUN, 'File', TEMP)
    assert observed['job_ids'] == [p.result.binding.job_id] and observed['vault_count'] == 1
    frame = writer_frame(site, n, p.signer, observed)
    with pytest.raises(PermissionError, match='orphan_completion_required'): n.finish_orphan_adoption(RUN, OLD, frame)
    assert site.rows['File'][ORIGINAL]['attached_to_name'] == ''
    for resource in observed['resources']:
        site.put(site.storage.TOMBSTONE, resource['resource_id'], site='university.invalid', scope_id=resource['resource_id'])
    completed = n.purge_delete_vaults(RUN, 'File', TEMP, frame)
    assert completed['vault_count'] == 0 and completed['writer_receipt_id']
    # Final guard rechecks the signed writer and local completion before restore.
    restored = n.finish_orphan_adoption(RUN, OLD, frame)
    assert restored['purge_verified'] and restored['restored']
    assert site.rows['File'][ORIGINAL]['attached_to_name'] == 'L1'
    assert site.rows['File'][ORIGINAL]['get_content']() == p.original_bytes
    assert SOURCE not in site.rows['Raven Message'] and p.receipt['card_id'] not in site.rows['Raven Message']
    assert p.receipt['vault_id'] not in site.rows[site.storage.VAULT]
    assert n.adopt_orphans(RUN, OLD, approval) == adopted
    assert n.finish_orphan_adoption(RUN, OLD, frame) == restored
    assert n._cleanup_row(OLD, 'File', TEMP) == old_intent


@pytest.mark.parametrize('content', [b'%PDF-ascii-orphan', b'%PDF-binary-orphan\xff\x00'],
                         ids=['text_like_pdf', 'binary_pdf'])
def test_orphan_adoption_hashes_binary_accessor_content(site, orphan, content):
    site.rows['File'][ORIGINAL]['get_content'] = lambda **_kwargs: content

    adopted = orphan.native.adopt_orphans(RUN, OLD, orphan.approve(original_content=content))

    assert adopted['original_file']['sha256'] == hashlib.sha256(content).hexdigest()


def test_orphan_adoption_refuses_string_payload_with_binary_accessor_reason(site, orphan):
    site.rows['File'][ORIGINAL]['get_content'] = lambda **_kwargs: '%PDF-decoded-orphan'

    with pytest.raises(PermissionError, match='file_content_not_bytes: binary File accessor required'):
        orphan.native.adopt_orphans(RUN, OLD, orphan.approve())
    assert not orphan.native.rows('acceptance-adoption')


@pytest.mark.parametrize('field,value,reason', [
    ('file_name', 'lecture.pdf', 'orphan_not_acceptance'), ('owner', 'Administrator', 'orphan_not_acceptance'),
    ('is_private', 0, 'orphan_not_acceptance'), ('attached_to_name', 'foreign', 'orphan_other_scope'),
    ('creation', 0, 'orphan_not_acceptance')])
def test_non_acceptance_files_never_adopted(site, orphan, field, value, reason):
    site.rows['File'][TEMP][field] = site.storage.utc(value) if field == 'creation' else value
    with pytest.raises(PermissionError, match=reason): orphan.native.orphan_inventory(RUN, OLD)
    assert not orphan.native.rows('acceptance-adoption')


@pytest.mark.parametrize('change', ['signature', 'approval', 'inventory', 'old', 'expiry', 'original'])
def test_owner_approval_is_fresh_exact_and_signed(site, orphan, change):
    p = orphan; approval = p.approve()
    if change == 'signature': approval['signature'] = base64.b64encode(b'x' * 64).decode()
    else:
        field, value = {'approval': ('owner_approval_sha256', 'c' * 64), 'inventory': ('inventory_sha256', 'c' * 64),
            'old': ('old_run_id', 'c' * 32), 'expiry': ('expires_at_ms', p.clock[0]),
            'original': ('original_file', {'name': TEMP, 'sha256': 'c' * 64, 'attached_to_field': 'content'})}[change]
        approval['action'][field] = value
        approval['signature'] = base64.b64encode(p.key.sign(p.native.ORPHAN_DOMAIN + p.native.cleanup_bytes(approval['action']))).decode()
    with pytest.raises(PermissionError): p.native.adopt_orphans(RUN, OLD, approval)
    assert not p.native.rows('acceptance-adoption') and TEMP in site.rows['File']


@pytest.mark.parametrize('change,reason', [('scope', 'orphan_other_scope'), ('site', 'orphan_other_scope'),
    ('same_approval', 'adoption_unapproved'), ('not_disarmed', 'orphan_not_disarmed'), ('enabled', 'orphan_not_disarmed')])
def test_scope_disarm_and_new_approval_guards(site, orphan, change, reason):
    p = orphan
    if change == 'scope': p.current['lesson'] = 'foreign'
    elif change == 'site':
        row = site.rows[site.storage.INBOX][site.storage.identity('acceptance-disarmed', OLD)]
        snapshot = p.native._orphan_read(row); snapshot['site'] = 'foreign.invalid'
        row['creation_metadata_json'] = json.dumps(p.native._orphan_seal(snapshot))
    elif change == 'same_approval': p.current['owner_approval_sha256'] = p.old['owner_approval_sha256']
    elif change == 'enabled': site.f.conf['assistant_generation_enabled'] = True
    else: del site.rows[site.storage.INBOX][site.storage.identity('acceptance-disarmed', OLD)]
    with pytest.raises(PermissionError, match=reason): p.native.orphan_inventory(RUN, OLD)


def test_live_run_cannot_be_disarmed_and_expired_run_cannot_be_revived(orphan):
    p = orphan
    with pytest.raises(PermissionError, match='run_not_expired'): p.native.disarm_orphan_run(RUN)
    p.old['expires_at_ms'] = p.clock[0] + 10000
    assert OLD not in p.native.runs()
    with pytest.raises(PermissionError): p.native.cleanup_inventory(OLD)


def test_new_run_cannot_extend_window_after_begin_and_adopted_run_cannot_change_scope(orphan):
    p = orphan
    p.current['expires_at_ms'] += 1
    with pytest.raises(PermissionError, match='adoption_unapproved'): p.native.orphan_inventory(RUN, OLD)
    p.current['expires_at_ms'] -= 1
    p.native.adopt_orphans(RUN, OLD, p.approve())
    p.current['lesson'] = 'foreign'
    with pytest.raises(PermissionError, match='adoption_unapproved'): p.native.cleanup_intent(RUN, 'File', TEMP)


def test_live_adopter_cannot_be_readopted_and_modified_source_refuses(site, orphan):
    p = orphan
    approval = p.approve()
    source = site.rows['Raven Message'][SOURCE]
    source['creation'] = site.storage.utc(p.old['expires_at_ms'])
    with pytest.raises(PermissionError, match='orphan_other_scope'): p.native.adopt_orphans(RUN, OLD, approval)
    source['creation'] = site.storage.utc(p.old['started_at_ms'] + 1)
    p.native.adopt_orphans(RUN, OLD, approval)
    other = 'c' * 32
    site.f.conf['assistant_acceptance_runs'][other] = dict(p.current)
    with pytest.raises(PermissionError, match='orphan_bound_to_live_run'): p.native.adopt_orphans(other, OLD, approval)


@pytest.mark.parametrize('change', ['intent_signature', 'disarm_signature', 'source_marker', 'source_owner',
    'source_revision', 'card_text', 'vault_binding', 'vault_time', 'original_bytes'])
def test_provenance_is_not_inferred_from_names_or_today_configuration(site, orphan, change):
    p = orphan
    approval = p.approve()
    if change in ('intent_signature', 'disarm_signature'):
        row = (p.native._cleanup_row(OLD, 'File', TEMP) if change == 'intent_signature' else
            site.storage.row(site.storage.INBOX, site.storage.identity('acceptance-disarmed', OLD)))
        sealed_value = json.loads(row['creation_metadata_json']); sealed_value['signature'] = '0' * 64
        site.rows[site.storage.INBOX][row['name']]['creation_metadata_json'] = json.dumps(sealed_value)
    elif change == 'source_marker':
        marker = p.native.rows('acceptance-source', cursor=OLD)[0]
        site.rows[site.storage.INBOX][marker['name']]['stream_owner'] = 'foreign'
    elif change == 'source_owner': site.rows['Raven Message'][SOURCE]['owner'] = 'Administrator'
    elif change == 'source_revision': site.rows['Raven Message'][SOURCE]['modified'] = site.storage.utc(0)
    elif change == 'card_text': site.rows['Raven Message'][p.receipt['card_id']]['text'] = '{"forged":true}'
    elif change == 'vault_binding': site.rows[site.storage.VAULT][p.receipt['vault_id']]['source_id'] = 'foreign'
    elif change == 'vault_time': site.rows[site.storage.VAULT][p.receipt['vault_id']]['created_at'] = site.storage.utc(p.old['expires_at_ms'])
    else: site.rows['File'][ORIGINAL]['get_content'] = lambda: b'changed bytes'
    with pytest.raises(PermissionError): p.native.adopt_orphans(RUN, OLD, approval)
    assert not p.native.rows('acceptance-adoption') and TEMP in site.rows['File']


def test_adoption_and_restore_require_current_operator_and_unexpired_new_run(site, orphan):
    p = orphan; approval = p.approve()
    site.f.session.user = A
    with pytest.raises(PermissionError): p.native.adopt_orphans(RUN, OLD, approval)
    with pytest.raises(PermissionError): p.native.finish_orphan_adoption(RUN, OLD, {})
    site.f.session.user = 'operator'
    p.native.adopt_orphans(RUN, OLD, approval)
    p.clock[0] = p.current['expires_at_ms']
    with pytest.raises(PermissionError): p.native.cleanup_inventory(RUN)
    with pytest.raises(PermissionError): p.native.finish_orphan_adoption(RUN, OLD, {})
    assert site.rows['File'][ORIGINAL]['attached_to_name'] == ''


def test_adoption_journals_use_existing_thirty_day_metadata_sweep(orphan):
    assert {'acceptance-adoption', 'acceptance-disarmed', 'acceptance-restored'} <= set(orphan.native.KINDS)


def next_run(site, p, previous, target, *, disarm=True):
    p.clock[0] = site.f.conf['assistant_acceptance_runs'][previous]['expires_at_ms']
    if disarm:
        p.native.disarm_orphan_run(previous)
    value = {**p.current, 'started_at_ms': p.clock[0], 'expires_at_ms': p.clock[0] + 3600000,
        'owner_approval_sha256': target * 2}
    site.f.conf['assistant_acceptance_runs'][target] = value
    p.native.begin_run(target)
    return value


def test_expired_adopter_transfers_twice_with_immutable_linked_history(site, orphan):
    p = orphan; n = p.native
    first = n.adopt_orphans(RUN, OLD, p.approve())
    original_rows = copy.deepcopy(site.rows[site.storage.INBOX])
    previous = RUN
    expected_chain = [OLD, RUN]
    for target in ('c' * 32, 'd' * 32):
        next_run(site, p, previous, target)
        before_preview = copy.deepcopy(site.rows[site.storage.INBOX])
        inventory = n.orphan_inventory(target, OLD)
        assert inventory['adoption_chain'] == expected_chain
        assert inventory['previous_run_id'] == previous
        assert site.rows[site.storage.INBOX] == before_preview
        approval = p.approve(inventory)
        adopted = n.adopt_orphans(target, OLD, approval)
        assert n.adopt_orphans(target, OLD, approval) == adopted
        assert n._adoption_record(target, OLD)[1] == adopted
        assert n.cleanup_intent(target, 'File', TEMP)['resource']['run_id'] == target
        for name, row in original_rows.items():
            assert site.rows[site.storage.INBOX][name] == row
        original_rows = copy.deepcopy(site.rows[site.storage.INBOX])
        with pytest.raises(PermissionError): n._adoption_record(previous, OLD)
        expected_chain.append(target)
        previous = target
    assert len(n.rows('acceptance-adoption')) == 3
    assert n._orphan_read(site.storage.row(site.storage.INBOX,
        site.storage.identity('acceptance-adoption', OLD))) == first


@pytest.mark.parametrize('change,reason', [('not_disarmed', 'orphan_not_disarmed'),
    ('operator', 'disarm_actor_unknown'), ('scope', 'orphan_other_scope'),
    ('approval', 'adoption_unapproved'), ('original', 'adoption_unapproved'),
    ('journal_signature', 'adoption_signature_invalid')])
def test_transfer_rechecks_authority_and_provenance(site, orphan, change, reason):
    p = orphan; n = p.native
    n.adopt_orphans(RUN, OLD, p.approve())
    target = 'c' * 32
    value = next_run(site, p, RUN, target, disarm=change != 'not_disarmed')
    if change == 'operator':
        site.f.session.user = 'Administrator'
        site.f.get_roles = lambda _user: ['System Manager']
    elif change == 'scope': value['lesson'] = 'foreign'
    elif change == 'approval': value['owner_approval_sha256'] = p.current['owner_approval_sha256']
    elif change == 'journal_signature':
        row = site.rows[site.storage.INBOX][site.storage.identity('acceptance-adoption', OLD)]
        forged = json.loads(row['creation_metadata_json']); forged['signature'] = '0' * 64
        row['creation_metadata_json'] = json.dumps(forged)
    before = copy.deepcopy(site.rows[site.storage.INBOX])
    with pytest.raises(PermissionError, match=reason):
        inventory = n.orphan_inventory(target, OLD)
        approval = p.approve(inventory)
        if change == 'original':
            approval['action']['original_file']['attached_to_field'] = 'body'
            approval['signature'] = base64.b64encode(p.key.sign(
                n.ORPHAN_DOMAIN + n.cleanup_bytes(approval['action']))).decode()
        n.adopt_orphans(target, OLD, approval)
    assert site.rows[site.storage.INBOX] == before


def test_operator_cli_preview_lists_signed_transfer_chain(site, orphan, tmp_path):
    p = orphan; n = p.native
    n.adopt_orphans(RUN, OLD, p.approve())
    target = 'c' * 32
    next_run(site, p, RUN, target)
    preview = n.orphan_inventory(target, OLD)
    # Exercise the actual CLI with a bench transport returning native metadata.
    inventory = tmp_path / 'native-inventory.json'
    inventory.write_text(json.dumps(preview))
    adapter = tmp_path / 'bench.py'
    adapter.write_text('import pathlib, sys\n'
        'assert sys.argv[3] == "raven_chat_bridge.commissioning.orphan_inventory"\n'
        'print(pathlib.Path(sys.argv[1]).read_text())\n')
    config = tmp_path / 'config.json'
    config.write_text(json.dumps({'run_id': target, 'expired_run_id': OLD,
        'bench_prefix': [sys.executable, str(adapter), str(inventory)],
        'bench_kwargs_format': 'python-literal-v1'}))
    config.chmod(0o600)
    output = tmp_path / 'preview.json'
    result = subprocess.run([sys.executable, '-m', 'tools.acceptance_v2.deploy.orphans',
        'list', '--config', str(config), '--output', str(output)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    listed = json.loads(output.read_text())
    assert listed == preview
    assert listed['adoption_chain'] == [OLD, RUN]
    assert listed['previous_run_id'] == RUN


def test_transferred_cleanup_completes_and_restores_original(site, orphan):
    p = orphan; n = p.native
    n.adopt_orphans(RUN, OLD, p.approve())
    target = 'c' * 32
    next_run(site, p, RUN, target)
    n.adopt_orphans(target, OLD, p.approve(n.orphan_inventory(target, OLD)))
    n.cleanup_deleting(site.f.get_doc('File', TEMP))
    del site.rows['File'][TEMP]
    site.f.db.commit()
    observed = n.native_delete(target, 'File', TEMP)
    assert observed['job_ids'] == [p.result.binding.job_id]
    frame = writer_frame(site, n, p.signer, observed)
    frame['observation']['selectors']['run_id'] = target
    frame['signature'] = base64.b64encode(p.signer.sign(
        b'acceptance-observation-v2\0' + n.cleanup_bytes(frame['observation']))).decode()
    for resource in observed['resources']:
        site.put(site.storage.TOMBSTONE, resource['resource_id'], site='university.invalid', scope_id=resource['resource_id'])
    assert n.purge_delete_vaults(target, 'File', TEMP, frame)['vault_count'] == 0
    assert n.finish_orphan_adoption(target, OLD, frame)['restored']
    assert site.rows['File'][ORIGINAL]['attached_to_name'] == 'L1'


def test_transfer_link_cannot_skip_predecessor_even_with_valid_local_seal(site, orphan):
    p = orphan; n = p.native
    n.adopt_orphans(RUN, OLD, p.approve())
    target = 'c' * 32
    next_run(site, p, RUN, target)
    n.adopt_orphans(target, OLD, p.approve(n.orphan_inventory(target, OLD)))
    row = site.rows[site.storage.INBOX][site.storage.identity('acceptance-adoption', OLD, RUN)]
    snapshot = n._orphan_read(row)
    snapshot['previous_run_id'] = OLD
    row['creation_metadata_json'] = json.dumps(n._orphan_seal(snapshot))
    with pytest.raises(PermissionError, match='orphan_other_scope'):
        n._adoption_record(target, OLD)


@pytest.fixture
def admin_disarmed(site, orphan):
    """C39 topology: original canary -> expired adopter disarmed by admin."""
    p = orphan; n = p.native
    n.adopt_orphans(RUN, OLD, p.approve())
    p.clock[0] = p.current['expires_at_ms']
    site.f.session.user = 'Administrator'
    site.f.get_roles = lambda user: ['System Manager'] if user in ('Administrator', 'operator') else []
    disarmed = n.disarm_orphan_run(RUN)
    site.f.session.user = 'operator'
    target = 'c' * 32
    value = next_run(site, p, RUN, target, disarm=False)
    return SimpleNamespace(p=p, n=n, target=target, value=value, disarmed=disarmed)


def approve_disarm(n, key, target, value, snapshot):
    action = {'run_id': target, 'disarmed_run_id': snapshot['run_id'], 'site': snapshot['site'],
        'administrator': snapshot['operator'], 'owner_approval_sha256': value['owner_approval_sha256'],
        'disarm_record_sha256': hashlib.sha256(n.cleanup_bytes(snapshot)).hexdigest()}
    return {'action': action, 'signature': base64.b64encode(key.sign(
        b'assistant-disarm-actor-v1\0' + n.cleanup_bytes(action))).decode()}


def test_owner_approved_admin_sealed_disarm_allows_transfer(site, admin_disarmed):
    a = admin_disarmed
    a.value['disarm_administrator_approval'] = approve_disarm(a.n, a.p.key, a.target, a.value, a.disarmed)
    before = copy.deepcopy(site.rows[site.storage.INBOX])
    inventory = a.n.orphan_inventory(a.target, OLD)
    assert site.rows[site.storage.INBOX] == before
    adopted = a.n.adopt_orphans(a.target, OLD, a.p.approve(inventory))
    assert adopted['operator'] == a.n.policy.opaque('owner', 'operator')
    for name, row in before.items():
        assert site.rows[site.storage.INBOX][name] == row


@pytest.mark.parametrize('change', ['missing', 'signature', 'actor', 'digest', 'run', 'seal', 'key'])
def test_unknown_or_unapproved_disarm_actor_refuses(site, admin_disarmed, change):
    a = admin_disarmed
    approval = approve_disarm(a.n, a.p.key, a.target, a.value, a.disarmed)
    a.value['disarm_administrator_approval'] = approval
    if change == 'missing': del a.value['disarm_administrator_approval']
    elif change == 'signature': approval['signature'] = base64.b64encode(b'x' * 64).decode()
    elif change == 'key':
        a.value['disarm_administrator_approval'] = approve_disarm(
            a.n, Ed25519PrivateKey.generate(), a.target, a.value, a.disarmed)
    else:
        field = {'actor': 'administrator', 'digest': 'owner_approval_sha256',
            'run': 'run_id', 'seal': 'disarm_record_sha256'}[change]
        approval['action'][field] = '0' * 64
        approval['signature'] = base64.b64encode(a.p.key.sign(
            b'assistant-disarm-actor-v1\0' + a.n.cleanup_bytes(approval['action']))).decode()
    before = copy.deepcopy(site.rows[site.storage.INBOX])
    with pytest.raises(PermissionError, match='^disarm_actor_unknown$'):
        a.n.orphan_inventory(a.target, OLD)
    assert site.rows[site.storage.INBOX] == before


def test_operator_corrective_append_repairs_c39_without_editing_journal(site, admin_disarmed):
    a = admin_disarmed
    with pytest.raises(PermissionError, match='^disarm_actor_unknown$'):
        a.n.orphan_inventory(a.target, OLD)
    before = copy.deepcopy(site.rows[site.storage.INBOX])
    # The historical config may already have been removed; sealed scope wins.
    del site.f.conf['assistant_acceptance_runs'][RUN]
    correction = a.n.prepare_orphan_adoption(a.target, OLD)
    assert correction['previous_record_sha256'] == hashlib.sha256(a.n.cleanup_bytes(a.disarmed)).hexdigest()
    assert correction['operator'] == a.n.policy.opaque('owner', 'operator')
    assert len(site.rows[site.storage.INBOX]) == len(before) + 1
    after = copy.deepcopy(site.rows[site.storage.INBOX])
    assert a.n.prepare_orphan_adoption(a.target, OLD) == correction
    assert site.rows[site.storage.INBOX] == after
    for name, row in before.items():
        assert after[name] == row
    inventory = a.n.orphan_inventory(a.target, OLD)
    assert a.n.adopt_orphans(a.target, OLD, a.p.approve(inventory))['new_run_id'] == a.target
    assert a.n.cleanup_intent(a.target, 'File', TEMP)['resource']['run_id'] == a.target
    assert RUN not in a.n.runs()


@pytest.mark.parametrize('which', ['root', 'correction'])
def test_invalid_disarm_hmac_never_falls_back_or_gets_repaired(site, admin_disarmed, which):
    a = admin_disarmed
    correction = a.n.prepare_orphan_adoption(a.target, OLD)
    name = site.storage.identity('acceptance-disarmed', RUN)
    if which == 'correction':
        name = site.storage.identity('acceptance-disarmed', RUN, correction['previous_record_sha256'])
    row = site.rows[site.storage.INBOX][name]
    sealed_value = json.loads(row['creation_metadata_json']); sealed_value['signature'] = '0' * 64
    row['creation_metadata_json'] = json.dumps(sealed_value)
    before = copy.deepcopy(site.rows[site.storage.INBOX])
    for operation in (a.n.orphan_inventory, a.n.prepare_orphan_adoption):
        with pytest.raises(PermissionError, match='^disarm_signature_invalid$'):
            operation(a.target, OLD)
    assert site.rows[site.storage.INBOX] == before


def test_latest_unknown_actor_cannot_fall_back_to_earlier_operator_seal(site, admin_disarmed):
    a = admin_disarmed
    a.n.prepare_orphan_adoption(a.target, OLD)
    site.f.session.user = 'unknown-manager'
    site.f.get_roles = lambda _user: ['System Manager']
    latest = a.n.disarm_orphan_run(RUN)
    site.f.session.user = 'operator'
    assert latest['operator'] == a.n.policy.opaque('owner', 'unknown-manager')
    with pytest.raises(PermissionError, match='^disarm_actor_unknown$'):
        a.n.orphan_inventory(a.target, OLD)


@pytest.mark.parametrize('change', ['scope', 'actor', 'enabled'])
def test_corrective_prepare_remains_scoped_and_disarmed(site, admin_disarmed, change):
    a = admin_disarmed
    if change == 'scope': a.value['lesson'] = 'foreign'
    elif change == 'actor': site.f.session.user = 'Administrator'
    else: site.f.conf['assistant_library_push_enabled'] = True
    before = copy.deepcopy(site.rows[site.storage.INBOX])
    with pytest.raises(PermissionError):
        a.n.prepare_orphan_adoption(a.target, OLD)
    assert site.rows[site.storage.INBOX] == before


def test_real_commission39_descriptor_and_actor_mismatch_fixture(site, orphan):
    n = orphan.native
    fixture = json.loads((Path(__file__).parent / 'fixtures/commission39-disarm.json').read_text())
    old = fixture['creator_disarm_snapshot']; previous = fixture['previous_disarm_snapshot']
    assert previous['operator'] != old['operator']
    assert fixture['resources'] == {'file_id': TEMP, 'source_id': '7o2vsbpjma', 'original_file_id': ORIGINAL}
    for kind, snapshot in [('acceptance-disarmed', previous), ('acceptance-errors', fixture['previous_descriptor'])]:
        name = site.storage.identity(kind, previous['run_id'])
        site.storage.insert(site.storage.INBOX, name, site='university.invalid', record_kind=kind,
            event_id=name, creation_metadata_json=n.cleanup_bytes(n._orphan_seal(snapshot)).decode())
    chain = [('c39-adoption', {'new_run_id': previous['run_id'], 'operator': old['operator']})]
    with pytest.raises(PermissionError, match='^disarm_actor_unknown$'):
        n._adoption_binding(old, chain, RUN, orphan.current)
    orphan.current['disarm_administrator_approval'] = approve_disarm(n, orphan.key, RUN, orphan.current, previous)
    assert n._adoption_binding(old, chain, RUN, orphan.current) == previous


def approve_adoption_actor(n, key, target, value, snapshot):
    action = {'run_id': target, 'old_run_id': snapshot['old_run_id'],
        'adopted_run_id': snapshot['new_run_id'], 'site': n.config.site(),
        'administrator': snapshot['operator'], 'owner_approval_sha256': value['owner_approval_sha256'],
        'adoption_record_sha256': hashlib.sha256(n.cleanup_bytes(snapshot)).hexdigest()}
    return {'action': action, 'signature': base64.b64encode(key.sign(
        b'assistant-adoption-actor-v1\0' + n.cleanup_bytes(action))).decode()}


@pytest.fixture
def admin_adopted(site, orphan):
    p = orphan; n = p.native
    snapshot = n.adopt_orphans(RUN, OLD, p.approve())
    snapshot = {**snapshot, 'operator': n.policy.opaque('owner', 'Administrator')}
    row = site.rows[site.storage.INBOX][site.storage.identity('acceptance-adoption', OLD)]
    row['creation_metadata_json'] = json.dumps(n._orphan_seal(snapshot))
    target = 'c' * 32
    value = next_run(site, p, RUN, target)
    value['adoption_administrator_approval'] = approve_adoption_actor(n, p.key, target, value, snapshot)
    return SimpleNamespace(p=p, n=n, target=target, value=value, snapshot=snapshot, row=row)


def test_owner_approved_historical_admin_adoption_transfers_as_operator(site, admin_adopted):
    a = admin_adopted
    before = copy.deepcopy(site.rows[site.storage.INBOX])
    inventory = a.n.orphan_inventory(a.target, OLD)
    assert site.rows[site.storage.INBOX] == before
    adopted = a.n.adopt_orphans(a.target, OLD, a.p.approve(inventory))
    assert adopted['operator'] == a.n.policy.opaque('owner', 'operator')
    assert a.n.adopt_orphans(a.target, OLD, a.p.approve(inventory)) == adopted
    for name, row in before.items():
        assert site.rows[site.storage.INBOX][name] == row


@pytest.mark.parametrize('change', ['missing', 'signature', 'key', 'administrator', 'run_id',
    'old_run_id', 'adopted_run_id', 'site', 'owner_approval_sha256', 'adoption_record_sha256', 'unknown_actor'])
def test_unapproved_adoption_actor_refused_precisely(site, admin_adopted, change):
    a = admin_adopted
    approval = a.value['adoption_administrator_approval']
    if change == 'missing': del a.value['adoption_administrator_approval']
    elif change == 'signature': approval['signature'] = base64.b64encode(b'x' * 64).decode()
    elif change == 'key':
        a.value['adoption_administrator_approval'] = approve_adoption_actor(
            a.n, Ed25519PrivateKey.generate(), a.target, a.value, a.snapshot)
    elif change == 'unknown_actor':
        a.snapshot['operator'] = a.n.policy.opaque('owner', 'unknown-manager')
        a.row['creation_metadata_json'] = json.dumps(a.n._orphan_seal(a.snapshot))
    else:
        approval['action'][change] = '0' * 64
        approval['signature'] = base64.b64encode(a.p.key.sign(
            b'assistant-adoption-actor-v1\0' + a.n.cleanup_bytes(approval['action']))).decode()
    before = copy.deepcopy(site.rows[site.storage.INBOX])
    with pytest.raises(PermissionError, match='^adoption_actor_unknown$'):
        a.n.orphan_inventory(a.target, OLD)
    assert site.rows[site.storage.INBOX] == before


@pytest.mark.parametrize('change', ['signature', 'snapshot', 'key_id', 'json'])
def test_invalid_adoption_seal_refused_before_actor_approval(site, admin_adopted, change):
    a = admin_adopted
    seal = json.loads(a.row['creation_metadata_json'])
    if change == 'snapshot': seal['snapshot']['operator'] = a.n.policy.opaque('owner', 'operator')
    else: seal[change] = 'invalid'
    a.row['creation_metadata_json'] = 'invalid' if change == 'json' else json.dumps(seal)
    before = copy.deepcopy(site.rows[site.storage.INBOX])
    with pytest.raises(PermissionError, match='^adoption_signature_invalid$'):
        a.n.orphan_inventory(a.target, OLD)
    assert site.rows[site.storage.INBOX] == before


def test_real_c40_adoption_actor_after_corrective_disarm(site, orphan):
    n = orphan.native
    fixture = json.loads((Path(__file__).parent / 'fixtures/commission40-adoption.json').read_text())
    old = fixture['creator_disarm_snapshot']; previous = fixture['latest_disarm']
    assert old['operator'] == previous['operator'] == fixture['operator_digest']
    assert fixture['adoption_operator'] != old['operator']
    assert fixture['adoption_chain'] == [OLD, previous['run_id']]
    for kind, snapshot in [('acceptance-disarmed', previous), ('acceptance-errors', fixture['previous_descriptor'])]:
        name = site.storage.identity(kind, previous['run_id'])
        site.storage.insert(site.storage.INBOX, name, site='university.invalid', record_kind=kind,
            event_id=name, creation_metadata_json=n.cleanup_bytes(n._orphan_seal(snapshot)).decode())
    # C40 exports the actor but not the full adoption snapshot: use a sealed
    # portable record with the observed run IDs and actor, never a live signature.
    snapshot = {'old_run_id': OLD, 'new_run_id': previous['run_id'], 'operator': fixture['adoption_operator']}
    name = site.storage.identity('acceptance-adoption', OLD)
    site.storage.insert(site.storage.INBOX, name, site='university.invalid', record_kind='acceptance-adoption',
        event_id=name, creation_metadata_json=n.cleanup_bytes(n._orphan_seal(snapshot)).decode())
    chain, _ = n._adoption_chain(OLD)
    with pytest.raises(PermissionError, match='^adoption_actor_unknown$'):
        n._adoption_binding(old, chain, fixture['new_run_id'], orphan.current)
    orphan.current['adoption_administrator_approval'] = approve_adoption_actor(
        n, orphan.key, fixture['new_run_id'], orphan.current, snapshot)
    assert n._adoption_binding(old, chain, fixture['new_run_id'], orphan.current) == previous
