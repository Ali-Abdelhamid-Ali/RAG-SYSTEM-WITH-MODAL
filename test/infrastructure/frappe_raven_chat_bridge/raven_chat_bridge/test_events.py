"""Native A0 replacement tests: delivery/crash/revoke semantics share the fixture."""
from bridge.tests.test_v2_runtime import (
    test_crash_after_commit_preserves_outbox_for_watchdog,
    test_crash_before_commit_rolls_back_message_and_outbox,
    test_every_view_rechecks_binding_expiry_dependencies,
    test_hook_is_one_tiny_row_no_network_enqueue_provisioning,
    test_no_backend_fallback_or_http_on_web_hook,
    test_result_is_ciphertext_card_and_receipt_in_same_transaction,
    test_result_retry_after_lost_receipt_is_one_card_one_vault,
    test_revoke_after_generation_permit_prevents_delivery,
    test_view_decrypts_locally_and_revoke_between_checkpoint_delivery_and_view_denies,
)
from bridge.tests.v2_double import site  # noqa: F401
