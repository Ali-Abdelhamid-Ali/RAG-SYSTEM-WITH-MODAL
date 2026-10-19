"""Unrelated RG configuration stays private and immutable across native save."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.production.press_rc2 import packet
from test.tools.production import test_press_rc2_build


class PrivateGroupTests(unittest.TestCase):
    def test_only_runtime_timestamps_are_ignored(self):
        a = SimpleNamespace(as_dict=lambda: {'modified': 'old', 'private_config': {'value': 'keep', 'modified': 'old'}, 'apps': [{'app': 'same'}]})
        b = SimpleNamespace(as_dict=lambda: {'modified': 'new', 'private_config': {'value': 'keep', 'modified': 'new'}, 'apps': [{'app': 'same'}]})
        self.assertEqual(packet.stable_group(a), packet.stable_group(b))
        c = SimpleNamespace(as_dict=lambda: {'private_config': {'value': 'changed'}, 'apps': [{'app': 'same'}]})
        self.assertNotEqual(packet.stable_group(a), packet.stable_group(c))

    def test_unrelated_native_save_change_stops_before_candidate_or_commit(self):
        helper = test_press_rc2_build.BuildTests()
        with patch.object(packet, 'stable_group', side_effect=[{'retained': True}, {'retained': False}]):
            events, _, error, _, _ = helper.case()
        self.assertIsInstance(error, packet.Stop)
        self.assertEqual(events, ['save-group'])

    def test_public_context_length_and_depth_are_bounded(self):
        self.assertEqual(packet.public_metadata({'safe': ['Version 16', 1]}), {'safe': ['Version 16', 1]})
        for value in ({'bad': 'x' * 321}, {'bad': ['x'] * 17}, {'bad': object()}, {'bad': 2 ** 65}):
            with self.assertRaises(packet.Stop):
                packet.public_metadata(value)
