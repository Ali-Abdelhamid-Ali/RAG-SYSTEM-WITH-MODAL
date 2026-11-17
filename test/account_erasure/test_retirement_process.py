"""Composition of the explicit retirement worker without touching services."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from scr.stores.access.retirement_process import run_retirement_process


class RetirementProcessTests(unittest.TestCase):
    def test_missing_roots_fail_before_opening_services(self):
        with patch('scr.stores.access.retirement_process.create_session_factory') as factory:
            with self.assertRaises(ValueError): run_retirement_process({},stop_event=Mock())
        factory.assert_not_called()

    def test_missing_semantic_root_fails_before_opening_services(self):
        with tempfile.TemporaryDirectory() as root:
            env={"RAVEN_LIBRARY_ORIGINAL_ROOT":root, "RAVEN_LIBRARY_SEMANTIC_CHECKPOINT_ROOT":str(Path(root)/"missing")}
            with patch("scr.stores.access.retirement_process.create_session_factory") as factory:
                with self.assertRaisesRegex(ValueError,"RAVEN_LIBRARY_SEMANTIC_CHECKPOINT_ROOT"):
                    run_retirement_process(env,stop_event=Mock())
            factory.assert_not_called()

    def test_shared_roots_and_dependencies_are_passed_to_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            roots={name:str(Path(tmp)/name) for name in ('original','semantic','images')}
            for root in roots.values(): Path(root).mkdir()
            env={'RAVEN_LIBRARY_ORIGINAL_ROOT':roots['original'],
                 'RAVEN_LIBRARY_SEMANTIC_CHECKPOINT_ROOT':roots['semantic'],
                 'ASSISTANT_MOBILE_IMAGE_STORE':'file','ASSISTANT_MOBILE_IMAGE_DIR':roots['images']}
            factory=Mock(); factory.kw={'bind':Mock()}; qdrant=Mock(); stop=Mock()
            with (patch('scr.stores.access.retirement_process.create_session_factory',return_value=factory),
                  patch('scr.stores.access.retirement_process.DatabaseSettings.from_environment'),
                  patch('scr.stores.access.retirement_process.LibraryQdrantSettings.from_environment'),
                  patch('scr.stores.access.retirement_process.LibraryHybridQdrantStore',return_value=qdrant),
                  patch('scr.stores.access.retirement_process.NativeMySQLCheckpoints') as checkpoint,
                  patch('scr.stores.access.retirement_process.create_retirement_trace_client',return_value=(Mock(),Mock())) as trace,
                  patch('scr.stores.access.retirement_process.run_retirement_loop') as loop):
                run_retirement_process(env,stop_event=stop)
            self.assertEqual(loop.call_args.args,(factory,))
            self.assertEqual(loop.call_args.kwargs['stop_event'],stop)
            args=loop.call_args.kwargs['worker_arguments']
            self.assertEqual(args['image_root'],roots['images'])
            self.assertEqual(args['semantic_root'],roots['semantic'])
            self.assertEqual(args['checkpoint_store'],checkpoint.return_value)
            self.assertTrue(args['retry_failed'])
            trace.return_value[1].close.assert_called_once()
            qdrant.close.assert_called_once(); factory.kw['bind'].dispose.assert_called_once()

    def test_loop_failure_closes_cleanup_client(self):
        for close_fails in (False, True):
            with tempfile.TemporaryDirectory() as tmp:
                roots = {name: str(Path(tmp) / name) for name in ('original', 'semantic', 'images')}
                for root in roots.values(): Path(root).mkdir()
                env = {'RAVEN_LIBRARY_ORIGINAL_ROOT': roots['original'],
                       'RAVEN_LIBRARY_SEMANTIC_CHECKPOINT_ROOT': roots['semantic'],
                       'ASSISTANT_MOBILE_IMAGE_STORE': 'file', 'ASSISTANT_MOBILE_IMAGE_DIR': roots['images'],
                       'RAG_TRACE_EXPORT_ENABLED': 'false'}
                factory = Mock(); factory.kw = {'bind': Mock()}; client = Mock(); qdrant = Mock()
                if close_fails: client.close.side_effect = RuntimeError('close')
                with (patch('scr.stores.access.retirement_process.create_session_factory', return_value=factory),
                      patch('scr.stores.access.retirement_process.DatabaseSettings.from_environment'),
                      patch('scr.stores.access.retirement_process.LibraryQdrantSettings.from_environment'),
                      patch('scr.stores.access.retirement_process.LibraryHybridQdrantStore', return_value=qdrant),
                      patch('scr.stores.access.retirement_process.NativeMySQLCheckpoints'),
                      patch('scr.stores.access.retirement_process.create_retirement_trace_client', return_value=(Mock(), client)),
                      patch('scr.stores.access.retirement_process.run_retirement_loop', side_effect=RuntimeError('loop'))):
                    with self.assertRaisesRegex(RuntimeError, 'close' if close_fails else 'loop'): run_retirement_process(env, stop_event=Mock())
                client.close.assert_called_once(); qdrant.close.assert_called_once()
                factory.kw['bind'].dispose.assert_called_once()
