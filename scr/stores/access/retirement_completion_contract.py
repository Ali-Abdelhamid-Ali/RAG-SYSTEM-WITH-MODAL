"""Wire and pseudonymous binding contracts for terminal college confirmation."""
from dataclasses import asdict, dataclass
from hashlib import sha256
import re
from scr.DB.validation import validate_access_user_id
from scr.shared.retirement_contract import EPOCH as _EPOCH, REFERENCE as _REFERENCE
from scr.shared.retirement_epoch_contract import canonical_bytes, _site, retired_epoch_digest

COMPLETION_PATH = '/v1/admin/retirement-completions'
_ALIAS = re.compile(r'retired-[0-9a-f]{32}@account\.invalid\Z')


def retirement_binding_digest(*, reference, site, owner_user_id, identity_epoch):
    validate_access_user_id(owner_user_id)
    if not isinstance(reference, str) or not _REFERENCE.fullmatch(reference):
        raise ValueError('terminal reference is invalid')
    retired_epoch_digest(site, identity_epoch)
    return sha256(canonical_bytes(['retirement-binding-v1', reference, site, owner_user_id, identity_epoch])).hexdigest()


@dataclass(frozen=True, slots=True)
class CompletionCommand:
    site: str
    reference: str
    ready_digest: str
    college_completion_digest: str
    retained_user_name: str

    def __post_init__(self):
        _site(self.site)
        if not isinstance(self.reference, str) or not _REFERENCE.fullmatch(self.reference):
            raise ValueError('terminal reference is invalid')
        if any(not isinstance(value, str) or not _EPOCH.fullmatch(value)
               for value in (self.ready_digest, self.college_completion_digest)):
            raise ValueError('terminal digest is invalid')
        if not isinstance(self.retained_user_name, str) or not _ALIAS.fullmatch(self.retained_user_name):
            raise ValueError('terminal retained identity is invalid')

    @classmethod
    def parse(cls, value, *, expected_site):
        fields = {'site', 'reference', 'ready_digest', 'college_completion_digest', 'retained_user_name'}
        if not isinstance(value, dict) or set(value) != fields or value.get('site') != expected_site:
            raise ValueError('terminal command binding is invalid')
        return cls(**value)

    def response(self, *, request_body):
        if not isinstance(request_body, bytes):
            raise ValueError('terminal request bytes are required')
        return dict(reference=self.reference, ready_digest=self.ready_digest,
                    college_completion_digest=self.college_completion_digest,
                    request_sha256=sha256(request_body).hexdigest(), account_deletion_complete=True)

    def wire_bytes(self):
        return canonical_bytes(asdict(self))
