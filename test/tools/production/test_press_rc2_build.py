"""Native build packet preserves all existing application pins and is build-only."""
from contextlib import ExitStack
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.production.press_rc2 import audit, packet, reader


class Row:
    def __init__(self, value):
        self.__dict__.update(value)

    def as_dict(self):
        return dict(self.__dict__)


class BuildTests(unittest.TestCase):
    def case(self, drift=False, callback=True):
        events = []
        baseline = [dict(app=f'app{i}', source=f'source{i}', release=f'release{i}', hash='a' * 40) for i in range(15)]
        group_apps = [dict(idx=i + 1, app=r['app'], source=r['source'], enable_auto_deploy=0, pin_to_deployed_release=int(i < 12)) for i, r in enumerate(baseline)] + [dict(idx=16, app=packet.APP, source='source-preserved-main', enable_auto_deploy=0, pin_to_deployed_release=1)]
        spec = {'baseline': baseline, 'group_apps': group_apps, 'team': 'team', 'builder': 'builder', 'hooks_sha256': 'reviewed', 'callback_drain': {'approved': callback, 'source': 'source-mvp-native', 'release': 'release-mvp-native', 'evidence_sha256': 'f' * 64}}
        rows = [dict(r) for r in baseline] + [dict(app=packet.APP, source='source-mvp-native', release='release-mvp-native', hash=packet.COMMIT)]
        if drift:
            rows[3]['hash'] = 'b' * 40
        build = SimpleNamespace(name='build-native', status='Draft', run_build=False, patch_build=False, deploy_after_build=False, deploy_on_server=None, retry_count=3, insert=lambda: events.append('build-insert'))
        def create_build(**kwargs):
            self.assertEqual(kwargs, dict(run_build=False, patch_build=False, deploy_after_build=False, platform='x86_64', build_server='builder', no_build=False, no_push=False, no_cache=False, retry_count=3, deploy_on_server=None))
            events.append('create-build')
            return build
        dc = SimpleNamespace(name='candidate-native', group=reader.GROUP, team='team', requires_intel_build=True, requires_arm_build=False, apps=[Row(r) for r in rows], create_build=create_build)
        def create_candidate(**kwargs):
            self.assertTrue(kwargs['validate_pre_candidate_checks'])
            self.assertEqual(kwargs['apps_to_update'], [{'app': r['app'], 'release': r['release']} for r in baseline] + [{'app': packet.APP, 'release': 'release-mvp-native'}])
            events.append('create-candidate')
            return dc
        rg = SimpleNamespace(team='team', enabled=1, apps=[Row(r) for r in group_apps], save=lambda: events.append('save-group'), create_deploy_candidate=create_candidate)
        rg.as_dict = lambda: {'team': rg.team, 'enabled': rg.enabled, 'apps': [r.as_dict() for r in rg.apps], 'private_configuration': {'retained': True}}
        fake = SimpleNamespace(get_doc=lambda dt, name: rg, db=SimpleNamespace(commit=lambda: events.append('commit')))
        records = []
        def record(state, **kwargs):
            records.append((state, kwargs))
        with ExitStack() as stack:
            for name in ('snapshot', 'source_state', 'check_builder', 'build_capacity'):
                stack.enter_context(patch.object(packet, name))
            stack.enter_context(patch.object(packet, 'release_state', return_value={'name': 'release-mvp-native'}))
            stack.enter_context(patch.object(audit, 'verify'))
            stack.enter_context(patch.object(reader, 'children', return_value=rows))
            try:
                result = packet.prepare_build(fake, spec, {'source': 'source-mvp-native', 'release': 'release-mvp-native'}, record)
            except BaseException as error:
                return events, records, error, rg, group_apps
        return events, records, result, rg, group_apps

    def test_build_is_inert_and_existing_rows_flags_unchanged(self):
        events, records, result, rg, before = self.case()
        self.assertEqual(events, ['save-group', 'create-candidate', 'create-build', 'build-insert', 'commit'])
        self.assertEqual([r.as_dict() for r in rg.apps[:15]], before[:15])
        self.assertEqual(rg.apps[-1].source, 'source-mvp-native')
        self.assertFalse(rg.apps[-1].enable_auto_deploy)
        self.assertTrue(result['no_site_or_bench_action'])
        self.assertEqual(records[-2][0], 'COMMITTING_UNKNOWN_NO_RETRY')

    def test_any_existing_app_hash_drift_stops_before_build_insert_commit(self):
        events, _, error, _, _ = self.case(drift=True)
        self.assertIsInstance(error, packet.Stop)
        self.assertNotIn('create-build', events)
        self.assertNotIn('commit', events)

    def test_callback_drain_required_before_group_edit(self):
        events, _, error, _, _ = self.case(callback=False)
        self.assertIsInstance(error, packet.Stop)
        self.assertEqual(events, [])

    def test_start_is_native_once_with_durable_unknown_marker(self):
        events = []
        dc = SimpleNamespace(name='candidate')
        build = SimpleNamespace(name='build', status='Draft', pre_build=lambda: events.append('native-pre-build'))
        with ExitStack() as stack:
            stack.enter_context(patch.object(packet, 'owned', return_value=(dc, build)))
            for name in ('snapshot', 'check_builder', 'build_capacity'):
                stack.enter_context(patch.object(packet, name))
            stack.enter_context(patch.object(packet, 'jobs', return_value=[]))
            packet.build_action(object(), {}, 'start', {'source': 'source'}, lambda state, **kw: events.append(state))
        self.assertEqual(events, ['STARTING_UNKNOWN_NO_RETRY', 'native-pre-build', 'START_RETURNED_NO_RETRY'])

    def test_start_existing_job_never_dispatches(self):
        events = []
        dc = SimpleNamespace(name='candidate')
        build = SimpleNamespace(name='build', status='Draft', pre_build=lambda: events.append('dispatch'))
        with ExitStack() as stack:
            stack.enter_context(patch.object(packet, 'owned', return_value=(dc, build)))
            for name in ('snapshot', 'check_builder', 'build_capacity'):
                stack.enter_context(patch.object(packet, name))
            stack.enter_context(patch.object(packet, 'jobs', return_value=[{'name': 'existing'}]))
            with self.assertRaises(packet.Stop):
                packet.build_action(object(), {}, 'start', {'source': 'source'}, lambda *a, **kw: None)
        self.assertEqual(events, [])
