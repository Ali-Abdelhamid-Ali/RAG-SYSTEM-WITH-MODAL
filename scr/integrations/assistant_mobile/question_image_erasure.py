"""Remove specifically evidenced mobile question images, without authorizing a request.

The caller must prove each row belongs to the approved retirement before calling.
This component does not discover rows, establish ownership, or persist completion.
"""
from dataclasses import dataclass
import re
from uuid import UUID

from scr.integrations.assistant_mobile.question_images import (
    FileMobileImageStore, RedisMobileImageStore, forget_question_image_index,
)
from scr.shared.image_type import MAX_QUESTION_IMAGES

_CHANNEL = re.compile(r'\Amobile:[0-9a-f]{64}\Z')


@dataclass(frozen=True, slots=True)
class QuestionImageEvidence:
    channel_id: str
    message_id: str
    index: int

    def validate(self) -> None:
        if not isinstance(self.channel_id, str) or not _CHANNEL.fullmatch(self.channel_id):
            raise ValueError('invalid mobile image evidence')
        if not isinstance(self.message_id, str) or not self.message_id.startswith('mobile:'):
            raise ValueError('invalid mobile image evidence')
        try:
            suffix = self.message_id.removeprefix('mobile:')
            if str(UUID(suffix)) != suffix:
                raise ValueError
        except (ValueError, AttributeError):
            raise ValueError('invalid mobile image evidence') from None
        if type(self.index) is not int or not 0 <= self.index < MAX_QUESTION_IMAGES:
            raise ValueError('invalid mobile image evidence')


def erase_question_images(store, evidence: tuple[QuestionImageEvidence, ...]) -> None:
    """Delete exact proven keys; errors propagate so callers cannot mark completion."""
    if not isinstance(store, (FileMobileImageStore, RedisMobileImageStore)):
        raise ValueError('unknown mobile image store')
    if not isinstance(evidence, tuple) or any(not isinstance(row, QuestionImageEvidence) for row in evidence):
        raise ValueError('invalid mobile image evidence')
    for row in evidence:
        row.validate()
    for row in evidence:
        forget_question_image_index(store, channel_id=row.channel_id, message_id=row.message_id, index=row.index)


def erase_and_verify_file_images(store, root: str, evidence: tuple[QuestionImageEvidence, ...]) -> None:
    """Erase exact keys and verify directory entries are absent, including expired files."""
    import os
    from scr.integrations.assistant_mobile.question_images import _key
    if (not isinstance(store, FileMobileImageStore) or not isinstance(root, str)
            or str(store._root) != root or os.path.islink(root) or not os.path.isdir(root)):
        raise ValueError('shared file image store is required')
    erase_question_images(store, evidence)
    for row in evidence:
        verify_image_path_absent(store._path(_key(row.channel_id, row.message_id, row.index)))


def verify_image_path_absent(path) -> None:
    """Check the directory entry itself, including expired files and symlinks."""
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise ValueError('mobile image deletion was not verified')
