"""Extra DocType schema pins are fixed, exact and cannot expand file reads."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from tools.production.press_rc2 import packet


class SchemaPinTests(unittest.TestCase):
    def spec(self):
        return json.loads(Path(packet.__file__).with_name('source-spec.review.json').read_text())

    def test_actual_review_spec_has_all_six_schema_pins(self):
        spec = self.spec()
        expected = {str(packet.PRESS_ROOT / p) for p in packet.EXTRA_SCHEMA_FILES}
        self.assertEqual(set(spec['extra_schema_sha256']), expected)
        values = {**spec['native_sha256'], **spec['extra_schema_sha256']}
        with patch.object(Path, 'is_file', return_value=True), patch.object(Path, 'is_symlink', return_value=False), patch.object(packet, 'file_hash', side_effect=lambda p: values[str(p)]):
            packet.verify_native(spec)

    def test_extra_schema_path_expansion_stops_before_reading_it(self):
        spec = self.spec()
        spec['extra_schema_sha256']['/forbidden/site_config.json'] = 'not-read'
        reads = []
        def file_hash(path):
            reads.append(str(path))
            return spec['native_sha256'][str(path)]
        with patch.object(Path, 'is_file', return_value=True), patch.object(Path, 'is_symlink', return_value=False), patch.object(packet, 'file_hash', side_effect=file_hash):
            with self.assertRaises(packet.Stop):
                packet.verify_native(spec)
        self.assertNotIn('/forbidden/site_config.json', reads)
