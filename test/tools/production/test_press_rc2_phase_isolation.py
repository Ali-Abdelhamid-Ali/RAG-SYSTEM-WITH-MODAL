"""Source registration does not invoke guards for unrelated build failure hooks."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.production.press_rc2 import packet, reader


class PhaseIsolationTests(unittest.TestCase):
    def case(self, protect):
        seen = []
        baseline = [dict(app=f'app{i}', source=f'source{i}', release=f'release{i}', hash='a' * 40) for i in range(15)]
        spec = {'baseline': baseline, 'group_apps': [], 'baseline_candidate': 'candidate', 'baseline_build': 'build', 'preserved_sources': []}
        bench = {field: None for field in reader.FIELDS['Bench']}
        bench.update(name=reader.BENCH, group=reader.GROUP, status='Active', candidate='candidate', build='build')
        fake = SimpleNamespace(db=SimpleNamespace(get_value=lambda *args, **kwargs: bench))
        def bounded(f, doctype, filters, fields, cap=20, order='name'):
            seen.append((doctype, filters))
            if doctype == 'Site Group Deploy':
                self.assertNotIn('status', filters)
                return [{'name': 'historical-success-row'}]
            return []
        with patch.object(packet, 'bounded', side_effect=bounded), patch.object(reader, 'children', side_effect=lambda f, dt, *args: baseline if dt == 'Bench App' else []):
            try:
                packet.snapshot(fake, spec, protect_group_deploy=protect)
            except packet.Stop as error:
                return seen, error
        return seen, None

    def test_source_phase_has_no_site_group_deploy_query(self):
        seen, error = self.case(False)
        self.assertIsNone(error)
        self.assertNotIn('Site Group Deploy', [dt for dt, _ in seen])

    def test_build_phase_protects_historical_row_from_native_failure_mutation(self):
        seen, error = self.case(True)
        self.assertIsInstance(error, packet.Stop)
        self.assertIn('Site Group Deploy', [dt for dt, _ in seen])
