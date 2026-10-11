from hashlib import sha256
import pytest
from scr.integrations.raven_multimodal import NativeImageAttachmentReference, VerifiedNativeImageAttachment
from scr.integrations.raven_job_service import (
    _NATIVE_IMAGE_INSTRUCTION, _native_library_additional_instruction,
    _validate_native_image_prompt_budget,
)
from scr.stores.access.backend_client import ChatMessage
from scr.stores.library.retrieval_context import ConservativeUtf8TokenCounter, LibraryRetrievalUnavailable, _prompt_tokens
from scr.integrations.vision_context_policy import MEDMO_QWEN_VISUAL_CONTEXT_RESERVE


def image():
    reference=NativeImageAttachmentReference(attachment_id='i',source_message_id='m',source_revision=1,server_handle='h',media_type='image/png',byte_size=3,sha256=sha256(b'png').hexdigest())
    return VerifiedNativeImageAttachment(reference=reference,content=b'png')


def test_post_assembly_instruction_would_overflow_and_is_now_guarded():
    original=[ChatMessage(role='system',content='policy'),ChatMessage(role='user',content='describe',image=image())]
    limit=_prompt_tokens(tuple((m.role,m.content) for m in original),ConservativeUtf8TokenCounter(),128)+MEDMO_QWEN_VISUAL_CONTEXT_RESERVE+512
    _validate_native_image_prompt_budget(original,serving_context_tokens=limit,answer_tokens=512)
    appended=[ChatMessage(role='system',content='policy\n'+_NATIVE_IMAGE_INSTRUCTION),original[1]]
    with pytest.raises(LibraryRetrievalUnavailable,match='context budget'):
        _validate_native_image_prompt_budget(appended,serving_context_tokens=limit,answer_tokens=512)
    # Assembly now receives both policies before trimming sources/history.
    instruction=_native_library_additional_instruction(structured=True,has_image=True)
    assert _NATIVE_IMAGE_INSTRUCTION in instruction
    assert 'JSON object' in instruction


def test_visual_only_path_rejects_large_text_even_without_rag_sources():
    messages=[ChatMessage(role='system',content='visible observations only'),ChatMessage(role='user',content='ع'*4000,image=image())]
    with pytest.raises(LibraryRetrievalUnavailable,match='context budget'):
        _validate_native_image_prompt_budget(messages,serving_context_tokens=8192,answer_tokens=512)


def test_visual_guard_reserves_output_and_rejects_multiple_images():
    messages=[ChatMessage(role='user',content='describe',image=image())]
    text=_prompt_tokens((('user','describe'),),ConservativeUtf8TokenCounter(),128)
    limit=text+MEDMO_QWEN_VISUAL_CONTEXT_RESERVE+511
    with pytest.raises(LibraryRetrievalUnavailable):
        _validate_native_image_prompt_budget(messages,serving_context_tokens=limit,answer_tokens=512)
    with pytest.raises(LibraryRetrievalUnavailable):
        _validate_native_image_prompt_budget(messages*2,serving_context_tokens=8192,answer_tokens=512)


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
