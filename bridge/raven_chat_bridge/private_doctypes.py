"""Exact private ledger identities; no framework/controller import."""
PRIVATE_DOCTYPES=frozenset({'Assistant Outbox','Assistant Inbox Receipt','Assistant Policy Lock','Assistant Answer Vault','Assistant Tombstone','Assistant Personal Ownership','Assistant Personal Conversation','Assistant Personal File','Assistant Full Session','Assistant Full Auth Grant','Assistant Full Auth Event','Assistant Full Source','Assistant Full Academic Event','Assistant Full Academic Transfer','Assistant Full Turn','Assistant Full Decision','Assistant Full Private Resource','Assistant Full Academic Dirty'})

NATIVE_PERSONAL_DOCTYPES=frozenset({'Raven Bot','Raven User','Raven Channel','Raven Channel Member','Raven Message'})


def is_private_doctype(doctype):
    return isinstance(doctype,str) and doctype in PRIVATE_DOCTYPES

