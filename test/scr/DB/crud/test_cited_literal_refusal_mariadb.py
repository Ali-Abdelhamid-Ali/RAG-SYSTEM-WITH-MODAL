"""A0 has no plaintext answer writer or legacy cited-answer callback."""
from scr.DB.crud.jobs import RagChatJobRepository


def test_plaintext_writer_is_retired_and_results_use_encrypted_outbox():
    assert not hasattr(RagChatJobRepository, "persist_native_answer_if_fenced")
    from scr.DB.models.assistant_v2 import Result
    assert "ciphertext" in Result.__table__.columns
    assert "answer_content" not in Result.__table__.columns
