from hashlib import sha256
import pytest
from scr.integrations.raven_multimodal import NativeImageAttachmentReference, VerifiedNativeImageAttachment
from scr.integrations.raven_job_service import (
    _NATIVE_IMAGE_INSTRUCTION, _native_library_additional_instruction,
    _validate_native_image_prompt_budget,
)
from scr.stores.access.backend_client import ChatMessage
from scr.stores.library.retrieval_context import LibraryRetrievalUnavailable
from scr.integrations.vision_context_policy import MEDMO_QWEN_VISUAL_CONTEXT_RESERVE


def image():
    reference=NativeImageAttachmentReference(attachment_id='i',source_message_id='m',source_revision=1,server_handle='h',media_type='image/png',byte_size=3,sha256=sha256(b'png').hexdigest())
    return VerifiedNativeImageAttachment(reference=reference,content=b'png')


class _ExactCharacters:
    """A stand-in exact chat-template counter: one token per byte of content."""

    def count(self, text): return len(text.encode('utf-8'))
    def count_messages(self, messages): return sum(len(content.encode('utf-8')) for _, content in messages)


def test_post_assembly_instruction_would_overflow_and_is_now_guarded():
    exact=_ExactCharacters()
    original=[ChatMessage(role='system',content='policy'),ChatMessage(role='user',content='describe',image=image())]
    limit=exact.count_messages(tuple((m.role,m.content) for m in original))+MEDMO_QWEN_VISUAL_CONTEXT_RESERVE+512
    _validate_native_image_prompt_budget(original,serving_context_tokens=limit,answer_tokens=512,token_counter=exact)
    appended=[ChatMessage(role='system',content='policy\n'+_NATIVE_IMAGE_INSTRUCTION),original[1]]
    with pytest.raises(LibraryRetrievalUnavailable,match='context budget'):
        _validate_native_image_prompt_budget(appended,serving_context_tokens=limit,answer_tokens=512,token_counter=exact)
    # Assembly receives the v4 free-text image policy before the final window check.
    from scr.shared.prompts import image as image_prompts
    instruction=_native_library_additional_instruction(has_image=True)
    assert instruction == image_prompts.SOURCE_FREE and 'JSON object' not in instruction


def test_the_byte_bound_alone_never_rejects_an_image_prompt():
    """Owner, 2026-11-02: only the exact counter may refuse; bytes only report."""
    messages=[ChatMessage(role='system',content='visible observations only'),ChatMessage(role='user',content='ع'*4000,image=image())]
    _validate_native_image_prompt_budget(messages,serving_context_tokens=8192,answer_tokens=512)
    with pytest.raises(LibraryRetrievalUnavailable,match='context budget'):
        _validate_native_image_prompt_budget(
            messages,serving_context_tokens=8192,answer_tokens=512,token_counter=_ExactCharacters(),
        )


def test_visual_guard_reserves_output_and_rejects_multiple_images():
    exact=_ExactCharacters()
    messages=[ChatMessage(role='user',content='describe',image=image())]
    text=exact.count_messages((('user','describe'),))
    limit=text+MEDMO_QWEN_VISUAL_CONTEXT_RESERVE+511
    with pytest.raises(LibraryRetrievalUnavailable):
        _validate_native_image_prompt_budget(messages,serving_context_tokens=limit,answer_tokens=512,token_counter=exact)
    # Two images reserve two visual budgets (2026-11-03); five are refused.
    _validate_native_image_prompt_budget(messages*2,serving_context_tokens=limit*4,answer_tokens=512,token_counter=exact)
    with pytest.raises(LibraryRetrievalUnavailable):
        _validate_native_image_prompt_budget(messages*2,serving_context_tokens=limit,answer_tokens=512,token_counter=exact)
    with pytest.raises(LibraryRetrievalUnavailable):
        _validate_native_image_prompt_budget(messages*5,serving_context_tokens=65536,answer_tokens=512)


def test_visual_guard_uses_the_same_exact_chat_template_counter_when_supplied():
    messages=[ChatMessage(role='user',content='describe',image=image())]

    class ExactTemplateCounter:
        def count(self, _text): return 1
        def count_messages(self, _messages): return 8192 - MEDMO_QWEN_VISUAL_CONTEXT_RESERVE - 512 + 1

    # The raw text is tiny, but the exact renderer reports a template-expanded
    # envelope over budget. The visual reserve stays independently explicit.
    with pytest.raises(LibraryRetrievalUnavailable,match='context budget'):
        _validate_native_image_prompt_budget(
            messages,serving_context_tokens=8192,answer_tokens=512,token_counter=ExactTemplateCounter(),
        )
