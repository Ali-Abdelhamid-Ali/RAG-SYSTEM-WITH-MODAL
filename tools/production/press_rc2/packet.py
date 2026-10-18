"""Review-gated native Press RC2 source and build-only stages; no site actions."""
import argparse
import contextlib
import importlib
import json
import os
from pathlib import Path
import signal

from . import audit, reader, receipts

APP = 'raven_chat_bridge'
OWNER = 'Ali-Abdelhamid-Ali'
REPOSITORY = 'https://github.com/Ali-Abdelhamid-Ali/raven_chat_bridge'
BRANCH = 'mvp-0.0.1'
COMMIT = 'ebf7743433879729b48bc9ac3fd6cdb69f5aa6d9'
PRESS_ROOT = Path('/home/frappe/press-platform/apps/press')
FRAPPE_ROOT = Path('/home/frappe/press-platform/apps/frappe')
NATIVE_FILES = tuple('press/press/doctype/' + name + '/' + name + '.py' for name in (
    'app_source', 'app_release', 'release_group', 'deploy_candidate', 'deploy_candidate_build', 'agent_job')) + ('press/hooks.py', 'press/agent.py')
FRAMEWORK_FILES = ('frappe/model/document.py', 'frappe/hooks.py')
EXTRA_SCHEMA_FILES = tuple('press/press/doctype/' + name + '/' + name + '.json' for name in (
    'site_group_deploy', 'marketplace_app', 'yanked_app_release',
    'release_group_server', 'auto_scale_record', 'app_source_version'))
KEYS = ('app', 'source', 'release', 'hash')
PHASES = ('plan', 'audit', 'register-source', 'prepare-build', 'start', 'monitor', 'cancel')


class Stop(RuntimeError):
    pass


def require(ok, code):
    if not ok:
        raise Stop(code)


def file_hash(path):
    import hashlib
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def package_hash():
    return audit.digest({p.name: file_hash(p) for p in sorted(Path(__file__).parent.glob('*.py'))})


def pins(rows):
    return [{key: row.get(key) for key in KEYS} for row in rows]


def identity_digest(spec):
    # Only callback proof may be added after native source naming. The complete
    # phase spec still requires a separately approved exact CLI digest.
    return audit.digest({key: value for key, value in spec.items() if key != 'callback_drain'})


def stable_group(doc):
    # Existing native RG document only, needed by its native save/create API.
    # Values stay in private memory: never serialize, hash, log or receipt them.
    ignored = {'modified', 'modified_by', '__last_sync', '__unsaved'}
    def scrub(value):
        if isinstance(value, dict):
            return {key: scrub(item) for key, item in value.items() if key not in ignored}
        if isinstance(value, list):
            return [scrub(item) for item in value]
        return value
    return scrub(doc.as_dict())


def public_metadata(value, depth=0):
    require(depth <= 6, 'public_metadata_depth')
    if isinstance(value, dict):
        require(len(value) <= 32 and all(isinstance(key, str) and len(key) <= 320 for key in value), 'public_metadata_dict')
        return {key: public_metadata(item, depth + 1) for key, item in value.items()}
    if isinstance(value, list):
        require(len(value) <= 16, 'public_metadata_list')
        return [public_metadata(item, depth + 1) for item in value]
    require(value is None or type(value) in (str, int, bool), 'public_metadata_type')
    if isinstance(value, str):
        require(reader.TEXT.fullmatch(value) is not None, 'public_metadata_text')
    if type(value) is int:
        require(abs(value) < 2 ** 63, 'public_metadata_integer')
    return value


def bounded(f, doctype, filters, fields, cap=20, order='name'):
    rows = f.get_all(doctype, filters=filters, fields=fields, limit_page_length=cap + 1, order_by=order)
    require(isinstance(rows, list) and len(rows) <= cap, 'query_overflow')
    require(all(isinstance(r, dict) and set(r) == set(fields) for r in rows), 'query_shape')
    return [dict(row) for row in rows]


def exact(f, doctype, name, fields):
    require(isinstance(name, str) and reader.ID.fullmatch(name), 'identity_shape')
    row = f.db.get_value(doctype, name, fields, as_dict=True)
    require(isinstance(row, dict) and set(row) == set(fields), 'exact_shape')
    require(row.get('name', name) == name, 'identity_changed')
    return dict(row)


def verify_spec(spec):
    require(spec['target'] == {'app': APP, 'repository': REPOSITORY, 'branch': BRANCH, 'hash': COMMIT}, 'target_changed')
    require(spec['group'] == reader.GROUP and spec['baseline_bench'] == reader.BENCH, 'baseline_identity')
    require(len(spec['baseline']) == 15 and len({r['app'] for r in spec['baseline']}) == 15 and all(r['app'] != APP for r in spec['baseline']), 'baseline_pins')
    require(len(spec['group_apps']) == 16 and [r['app'] for r in spec['group_apps']].count(APP) == 1, 'group_apps')
    require(spec['source_policy'] == 'CREATE_ONE_DISABLED_PRESERVE_EXISTING', 'source_policy')
    require(spec['capacity']['min_free_bytes'] > 0 and spec['capacity']['min_available_ram_bytes'] > 0, 'capacity_review_missing')
    require(spec['hooks_sha256'] and spec['team'] and spec['version'] and spec['installation_id'], 'review_missing')


def audit_context(f):
    fields = ['name', 'app', 'repository_url', 'repository_owner', 'repository', 'branch', 'enabled', 'team', 'github_installation_id', 'public', 'uninstalled', 'last_github_poll_failed']
    sources = bounded(f, 'App Source', {'app': APP}, fields, 4)
    for source in sources:
        require(source['repository_url'] in (REPOSITORY, 'https://github.com/bdcbiz/RAG-SYSTEM-MVP-UNI'), 'source_url_not_allowlisted')
        for key, value in source.items():
            require(value is None or type(value) in (str, int, bool), 'source_metadata_type')
            if isinstance(value, str):
                require(reader.TEXT.fullmatch(value) is not None, 'source_metadata_shape')
    return public_metadata({'sources': sources,
            'versions': {r['name']: bounded(f, 'App Source Version', {'parent': r['name'], 'parenttype': 'App Source', 'parentfield': 'versions'}, ['idx', 'version'], 2, 'idx') for r in sources},
            'app': exact(f, 'App', APP, ['name', 'title']),
            'group': exact(f, 'Release Group', reader.GROUP, ['name', 'team', 'version', 'enabled']),
            'native_sha256': {str(root / p): file_hash(root / p) for root, paths in ((PRESS_ROOT, NATIVE_FILES), (FRAPPE_ROOT, FRAMEWORK_FILES)) for p in paths}})


def verify_native(spec):
    expected = {str(PRESS_ROOT / p) for p in NATIVE_FILES} | {str(FRAPPE_ROOT / p) for p in FRAMEWORK_FILES}
    require(set(spec['native_sha256']) == expected, 'native_allowlist')
    for name, expected_hash in spec['native_sha256'].items():
        path = Path(name)
        require(not path.is_symlink() and path.is_file() and file_hash(path) == expected_hash, 'native_changed')
    require(set(spec['extra_schema_sha256']) == {str(PRESS_ROOT / p) for p in EXTRA_SCHEMA_FILES}, 'extra_schema_allowlist')
    for name, expected_hash in spec['extra_schema_sha256'].items():
        path = Path(name)
        require(not path.is_symlink() and path.is_file() and file_hash(path) == expected_hash, 'extra_schema_changed')


def snapshot(f, spec, bridge_source=None, owned_build=None, protect_group_deploy=True):
    # Select only metadata. Do not fetch Bench, Server or App Source documents.
    bench = exact(f, 'Bench', reader.BENCH, list(reader.FIELDS['Bench']))
    require(bench['group'] == reader.GROUP and bench['status'] == 'Active' and bench['candidate'] == spec['baseline_candidate'] and bench['build'] == spec['baseline_build'], 'baseline_changed')
    base = reader.children(f, 'Bench App', reader.BENCH, 'Bench')
    require(pins(base) == pins(spec['baseline']), 'baseline_pins_changed')
    rows = reader.children(f, 'Release Group App', reader.GROUP, 'Release Group')
    expected = [dict(r, source=bridge_source) if r['app'] == APP and bridge_source else r for r in spec['group_apps']]
    require(rows == expected, 'group_rows_changed')
    sources = bounded(f, 'App Source', {'app': APP}, ['name', 'app', 'repository_url', 'repository_owner', 'repository', 'branch', 'enabled', 'team'], 4)
    for before in spec['preserved_sources']:
        require(before in sources, 'preserved_source_changed')
    conflicts = bounded(f, 'Deploy Candidate Build', {'group': reader.GROUP, 'status': ['in', ['Draft', 'Scheduled', 'Pending', 'Preparing', 'Running']]}, ['name'], 12)
    require(all(r['name'] == owned_build for r in conflicts), 'active_build_conflict')
    if protect_group_deploy:
        # Native DC failure handler mutates ANY matching row, without status.
        # Historical Success rows are protected too. Source registration cannot
        # reach that handler, so it deliberately does not query this DocType.
        require(not bounded(f, 'Site Group Deploy', {'release_group': reader.GROUP, 'site': ['is', 'not set'], 'bench': ['is', 'not set']}, ['name'], 1), 'group_deploy_failure_side_effect')
    return {'bench': bench, 'sources': sources}


def matching_sources(f, spec):
    return bounded(f, 'App Source', {'app': APP, 'repository_url': REPOSITORY, 'branch': BRANCH, 'team': spec['team']}, ['name'], 4)


def source_state(f, spec, name):
    fields = ['name', 'app', 'repository_url', 'repository_owner', 'repository', 'branch', 'team', 'enabled', 'public', 'uninstalled', 'last_github_poll_failed', 'github_installation_id']
    value = exact(f, 'App Source', name, fields)
    require(value['app'] == APP and value['repository_url'] == REPOSITORY and value['repository_owner'] == OWNER and value['repository'] == APP and value['branch'] == BRANCH and value['team'] == spec['team'], 'source_identity')
    require(not value['enabled'] and not value['public'] and not value['uninstalled'] and not value['last_github_poll_failed'] and str(value['github_installation_id']) == str(spec['installation_id']), 'source_flags')
    versions = bounded(f, 'App Source Version', {'parent': name, 'parenttype': 'App Source', 'parentfield': 'versions'}, ['version', 'idx'], 2, 'idx')
    require([r['version'] for r in versions] == [spec['version']], 'source_version')


def release_state(f, spec, source):
    rows = bounded(f, 'App Release', {'app': APP, 'source': source}, ['name', 'app', 'source', 'hash', 'team', 'status', 'public'], 2)
    require(len(rows) == 1, 'release_count_or_branch_drift')
    value = rows[0]
    require(value['hash'] == COMMIT and value['team'] == spec['team'] and value['status'] in ('Draft', 'Approved') and not value['public'], 'release_identity')
    require(not bounded(f, 'Yanked App Release', {'hash': COMMIT}, ['name'], 1), 'release_yanked')
    return value


def register_source(f, spec, record):
    snapshot(f, spec, protect_group_deploy=False)
    require(not matching_sources(f, spec), 'matching_source_exists_no_retry')
    require(not bounded(f, 'Marketplace App', {'app': APP, 'status': 'Published'}, ['name'], 1), 'marketplace_source_guard')
    source = f.get_doc({'doctype': 'App Source', 'app': APP, 'app_title': spec['app_title'], 'team': spec['team'], 'repository_url': REPOSITORY, 'repository_owner': OWNER, 'repository': APP, 'branch': BRANCH, 'enabled': 0, 'public': 0, 'github_installation_id': str(spec['installation_id']), 'versions': [{'version': spec['version']}]})
    response = source.poll_github()
    require(response.status_code == 200, 'branch_head_request_failed')
    require(response.json().get('commit', {}).get('sha') == COMMIT, 'branch_head_drift')
    audit.verify(f, require, spec['hooks_sha256'])
    record('HEAD_VERIFIED_NO_RETRY')
    source.insert()
    require(isinstance(source.name, str) and source.name not in [r['name'] for r in spec['preserved_sources']], 'new_source_identity')
    record('INSERTED_UNCOMMITTED_NO_RETRY', source=source.name)
    source_state(f, spec, source.name)
    # Native insertion already invokes after_insert/on_update create_release.
    # Do not force or poll again: a different HEAD release must stop the window.
    release = release_state(f, spec, source.name)
    require(matching_sources(f, spec) == [{'name': source.name}], 'duplicate_source_race')
    require(not bounded(f, 'Release Group App', {'source': source.name}, ['name'], 1), 'source_referenced_before_callback_drain')
    snapshot(f, spec, protect_group_deploy=False)
    audit.verify(f, require, spec['hooks_sha256'])
    record('COMMITTING_UNKNOWN_NO_RETRY', source=source.name, release=release['name'])
    f.db.commit()
    record('COMMITTED_CALLBACK_PENDING_NO_RETRY', source=source.name, release=release['name'])
    return {'source': source.name, 'release': release['name'], 'hash': COMMIT, 'callback_drain_required': True}


def validated_source_receipt(path, spec):
    value = receipts.read(path)
    require(value['state'] == 'COMMITTED_CALLBACK_PENDING_NO_RETRY' and value['identity_sha256'] == identity_digest(spec), 'source_receipt')
    require(value.get('source') and value.get('release'), 'source_receipt_identity')
    return value


def build_capacity(spec):
    # Must run on the actual reviewed build server, not Press coordinator by assumption.
    import socket
    require(socket.getfqdn() in spec['capacity']['allowed_local_hostnames'], 'capacity_host_mismatch')
    disk = os.statvfs('/home/frappe/agent/.docker-builds')
    memory = dict(line.split(':', 1) for line in Path('/proc/meminfo').read_text().splitlines())
    free = disk.f_bavail * disk.f_frsize
    ram = int(memory['MemAvailable'].strip().split()[0]) * 1024
    require(free >= spec['capacity']['min_free_bytes'] and ram >= spec['capacity']['min_available_ram_bytes'], 'insufficient_capacity')
    return {'free_bytes': free, 'available_ram_bytes': ram}


def check_builder(f, spec):
    row = exact(f, 'Server', spec['builder'], list(reader.FIELDS['Server']))
    require(row['platform'] == 'x86_64' and row['status'] == 'Active' and row['use_for_build'] and not row['halt_agent_jobs'] and not row['stop_deployments'], 'builder_unavailable')
    require(not bounded(f, 'Auto Scale Record', {'primary_server': spec['builder'], 'status': ['in', ['Running', 'Pending']]}, ['name'], 1), 'autoscale_conflict')
    servers = bounded(f, 'Release Group Server', {'parent': reader.GROUP, 'parenttype': 'Release Group', 'parentfield': 'servers'}, ['server', 'idx'], 2, 'idx')
    require([r['server'] for r in servers] == [spec['builder']], 'group_servers_changed')


def exact_candidate(rows, spec, source, release):
    require(len(rows) == 16 and pins(rows[:15]) == pins(spec['baseline']), 'candidate_baseline_changed')
    require(pins(rows[15:]) == [dict(app=APP, source=source, release=release, hash=COMMIT)], 'candidate_target_changed')


def prepare_build(f, spec, source_receipt, record):
    source, release = source_receipt['source'], source_receipt['release']
    require(spec['callback_drain']['approved'] is True and spec['callback_drain']['source'] == source and spec['callback_drain']['release'] == release and spec['callback_drain']['evidence_sha256'], 'callback_drain_not_reviewed')
    snapshot(f, spec)
    source_state(f, spec, source)
    require(release_state(f, spec, source)['name'] == release, 'release_changed')
    check_builder(f, spec)
    build_capacity(spec)
    # Native explicit updates for ALL sixteen apps prevent advancement of the
    # three existing unpinned apps; no edit of their Release Group rows.
    updates = [{'app': r['app'], 'release': r['release']} for r in spec['baseline']] + [{'app': APP, 'release': release}]
    rg = f.get_doc('Release Group', reader.GROUP)
    require(rg.team == spec['team'] and rg.enabled, 'group_identity')
    target = next(r for r in rg.apps if r.app == APP)
    require(target.source == next(r['source'] for r in spec['group_apps'] if r['app'] == APP) and not target.enable_auto_deploy and target.pin_to_deployed_release, 'bridge_group_flags')
    target.source = source
    expected_group = stable_group(rg)
    rg.save()
    require(stable_group(rg) == expected_group, 'unrelated_group_save_change')
    require([{k: r.as_dict().get(k) for k in reader.FIELDS['Release Group App']} for r in rg.apps] == [dict(r, source=source) if r['app'] == APP else r for r in spec['group_apps']], 'group_save_changed')
    dc = rg.create_deploy_candidate(apps_to_update=updates, validate_pre_candidate_checks=True)
    require(dc is not None and dc.group == reader.GROUP and dc.team == spec['team'] and dc.requires_intel_build and not dc.requires_arm_build, 'candidate_identity_or_platform')
    exact_candidate([r.as_dict() for r in dc.apps], spec, source, release)
    record('CANDIDATE_INSERTED_UNCOMMITTED_NO_RETRY', source=source, release=release, candidate=dc.name)
    build = dc.create_build(run_build=False, patch_build=False, deploy_after_build=False, platform='x86_64', build_server=spec['builder'], no_build=False, no_push=False, no_cache=False, retry_count=3, deploy_on_server=None)
    build.insert()
    require(build.status == 'Draft' and not build.run_build and not build.patch_build and not build.deploy_after_build and not build.deploy_on_server and build.retry_count == 3, 'inert_build_flags')
    snapshot(f, spec, source, build.name)
    require(stable_group(f.get_doc('Release Group', reader.GROUP)) == expected_group, 'unrelated_group_persisted_change')
    exact_candidate(reader.children(f, 'Deploy Candidate App', dc.name, 'Deploy Candidate'), spec, source, release)
    audit.verify(f, require, spec['hooks_sha256'])
    record('COMMITTING_UNKNOWN_NO_RETRY', source=source, release=release, candidate=dc.name, build=build.name)
    f.db.commit()
    record('PREPARED_COMMITTED_NO_RETRY', source=source, release=release, candidate=dc.name, build=build.name)
    return {'candidate': dc.name, 'build': build.name, 'inert': True, 'no_site_or_bench_action': True}


def owned(f, spec, prepared, lock=False):
    require(prepared['state'] == 'PREPARED_COMMITTED_NO_RETRY' and prepared['spec_sha256'] == audit.digest(spec), 'prepared_receipt')
    dc = f.get_doc('Deploy Candidate', prepared['candidate'])
    build = f.get_doc('Deploy Candidate Build', prepared['build'], for_update=lock)
    exact_candidate([r.as_dict() for r in dc.apps], spec, prepared['source'], prepared['release'])
    require(dc.group == reader.GROUP and dc.team == spec['team'] and build.group == reader.GROUP and build.team == spec['team'] and build.deploy_candidate == dc.name, 'owned_identity')
    require(build.platform == 'x86_64' and build.build_server == spec['builder'] and not build.run_build and not build.patch_build and not build.deploy_after_build and not build.deploy_on_server and not build.no_build and not build.no_push and build.retry_count == 3, 'owned_flags')
    require(not dc.arm_build and (not dc.intel_build or dc.intel_build == build.name), 'unexpected_build')
    for doctype in ('Deploy', 'Bench'):
        require(not bounded(f, doctype, {'candidate': dc.name}, ['name'], 1), 'unexpected_deploy_or_bench')
    return dc, build


def jobs(f, spec, build):
    rows = bounded(f, 'Agent Job', {'reference_doctype': 'Deploy Candidate Build', 'reference_name': build}, ['name', 'reference_doctype', 'reference_name', 'server', 'server_type', 'job_type', 'status'], 1)
    require(all(r['reference_doctype'] == 'Deploy Candidate Build' and r['reference_name'] == build and r['server'] == spec['builder'] and r['server_type'] == 'Server' and r['job_type'] == 'Run Remote Builder' for r in rows), 'foreign_agent_job')
    return rows


def build_action(f, spec, phase, prepared, record):
    dc, build = owned(f, spec, prepared, lock=phase in ('start', 'cancel'))
    if phase == 'monitor':
        return {'candidate': dc.name, 'build': build.name, 'status': build.status, 'jobs': jobs(f, spec, build.name), 'no_deploy_or_bench': True}
    if phase == 'start':
        require(build.status == 'Draft', 'not_draft_no_retry')
        snapshot(f, spec, prepared['source'], build.name)
        check_builder(f, spec)
        build_capacity(spec)
        require(not jobs(f, spec, build.name), 'job_exists_no_retry')
        record('STARTING_UNKNOWN_NO_RETRY', candidate=dc.name, build=build.name)
        build.pre_build()  # Native internal commits and remote side effects.
        record('START_RETURNED_NO_RETRY', candidate=dc.name, build=build.name)
        return {'candidate': dc.name, 'build': build.name, 'status': build.status, 'retry': False}
    rows = jobs(f, spec, build.name)
    require(len(rows) == 1 and rows[0]['status'] in ('Pending', 'Undelivered', 'Running'), 'not_single_cancellable_owned_job')
    record('CANCELLING_UNKNOWN_NO_RETRY', candidate=dc.name, build=build.name, job=rows[0]['name'])
    module = importlib.import_module('press.press.doctype.deploy_candidate_build.deploy_candidate_build')
    require(jobs(f, spec, build.name) == rows, 'job_changed')
    result = module.fail_remote_job(build.name)
    record('CANCEL_RETURNED_NOT_TERMINATION_PROOF', candidate=dc.name, build=build.name)
    return {'returned': bool(result), 'termination_proven': False, 'retry': False}


def plan():
    return {'mode': 'REVIEW_ONLY', 'package_sha256': package_hash(), 'target': {'app': APP, 'repository': REPOSITORY, 'branch': BRANCH, 'hash': COMMIT}, 'source_policy': 'CREATE_ONE_DISABLED_PRESERVE_EXISTING', 'phases': PHASES, 'audit_queries': audit.QUERIES, 'audit_doctypes': audit.DOCTYPES, 'native_files': NATIVE_FILES, 'framework_files': FRAMEWORK_FILES, 'extra_schema_files': EXTRA_SCHEMA_FILES, 'source_callback': 'Native after_insert/on_update release creation; keep unreferenced until reviewed drain proof', 'effects': {'register-source': 'ONE disabled native source + native HEAD release; commit; callback pending', 'prepare-build': 'ONLY RG bridge source changes + exact16 candidate + inert build; commit', 'start': 'one logical owned DCB; native transport may redeliver same Agent Job; no tool retry', 'monitor': 'read metadata only, no logs', 'cancel': 'native fail_remote_job for unique owned job only; no termination claim'}, 'forbidden': ['University DB', 'manual SQL', 'site/config reads', 'site creation', 'bench creation', 'move', 'install', 'deployment', 'enable bridge', 'automatic tool retry', 'force release']}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--phase', choices=PHASES, default='plan')
    parser.add_argument('--spec', type=Path)
    parser.add_argument('--spec-sha256')
    parser.add_argument('--approved-package-sha256')
    parser.add_argument('--root-reviewed', action='store_true')
    parser.add_argument('--receipt')
    parser.add_argument('--source-receipt')
    parser.add_argument('--prepared-receipt')
    args = parser.parse_args(argv)
    if args.phase not in ('plan', 'audit'):
        print(json.dumps({'status': 'RETIRED_NO_EXECUTION', 'replacement': 'tools.press_rollout', 'retry': False}))
        return 2
    if args.phase == 'plan':
        print(json.dumps(plan(), sort_keys=True))
        return 0
    require(args.root_reviewed and args.approved_package_sha256 == package_hash(), 'reviewed_package_required')
    require(Path.cwd().resolve() == reader.SITES, 'press_sites_required')
    spec = None
    if args.phase != 'audit':
        require(args.spec, 'spec_required')
        spec = json.loads(args.spec.read_text())
        require(audit.digest(spec) == args.spec_sha256, 'reviewed_spec_required')
        verify_spec(spec)
        verify_native(spec)
    state = {'state': 'RESERVED_NO_RETRY', 'phase': args.phase, 'spec_sha256': audit.digest(spec), 'identity_sha256': identity_digest(spec) if spec else None, 'package_sha256': package_hash()}
    mutation = args.phase not in ('audit', 'monitor')
    if mutation:
        require(args.receipt, 'private_receipt_required')
        receipts.reserve(args.receipt, state)
    def record(next_state, **values):
        state.update(state=next_state, **values)
        receipts.update(args.receipt, state)
    f = None
    result = {'status': 'STOP_NO_RETRY', 'phase': args.phase, 'retry': False}
    def timeout(*_):
        raise TimeoutError()
    previous = signal.signal(signal.SIGALRM, timeout)
    signal.alarm(180 if mutation else 60)
    try:
        with open(os.devnull, 'w') as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            f = importlib.import_module('frappe')
            f.init(site=reader.SITE, sites_path=str(reader.SITES))
            f.connect()
            f.set_user('Administrator')
            if args.phase == 'audit':
                data = audit.collect(f, require)
                result['result'] = data
                require(data['zero_automations'], 'active_automation_stop')
                data['context'] = audit_context(f)
            else:
                audit.verify(f, require, spec['hooks_sha256'])
                if args.phase == 'register-source':
                    data = register_source(f, spec, record)
                elif args.phase == 'prepare-build':
                    data = prepare_build(f, spec, validated_source_receipt(args.source_receipt, spec), record)
                else:
                    data = build_action(f, spec, args.phase, receipts.read(args.prepared_receipt), record)
            result.update(status='PHASE_RETURNED_NOT_PRODUCTION_ACCEPTANCE', result=data)
    except BaseException as error:
        result['errorclass'] = type(error).__name__
        result['outcome_unknown'] = state['state'] in ('COMMITTING_UNKNOWN_NO_RETRY', 'STARTING_UNKNOWN_NO_RETRY', 'CANCELLING_UNKNOWN_NO_RETRY')
        if mutation:
            try:
                record(state['state'], errorclass=type(error).__name__, no_retry=True)
            except BaseException:
                result['receipt_update_failed'] = True
    finally:
        if f is not None:
            with open(os.devnull, 'w') as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                try:
                    f.db.rollback()
                    result['rollback_remaining_transaction'] = True
                except BaseException:
                    result['status'] = 'STOP_NO_RETRY'
                try:
                    f.destroy()
                    result['destroy_proven'] = True
                except BaseException:
                    result['status'] = 'STOP_NO_RETRY'
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    print(json.dumps(result, sort_keys=True))
    return 0 if result['status'] == 'PHASE_RETURNED_NOT_PRODUCTION_ACCEPTANCE' else 2


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (Stop, ValueError, KeyError, OSError) as error:
        print(json.dumps({'status': 'STOP_NO_RETRY', 'errorclass': type(error).__name__, 'retry': False}))
        raise SystemExit(2)
