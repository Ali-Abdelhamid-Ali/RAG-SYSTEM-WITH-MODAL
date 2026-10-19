"""A0 native hook registrations use the same contract as portable tests."""
from bridge.tests.test_hooks import (
    test_all_hook_targets_exist_and_native_policy_mutations_are_covered,
    test_no_after_request_or_raven_class_rpc_overrides,
    test_python_314_has_no_removed_stdlib_or_deprecated_aio_loop_policy,
    test_tiny_raven_hooks_have_no_network_enqueue_or_provisioning,
)
