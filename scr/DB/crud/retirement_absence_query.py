"""Locked generic SQL absence check; identity comparison is byte-exact."""
from sqlalchemy import select
from scr.shared.retirement_contract import RetirementOperationConflict


def require_empty(session, fields, predicate, belongs):
    for row in session.execute(select(*fields).where(predicate).with_for_update()):
        if belongs(tuple(row)):
            raise RetirementOperationConflict('retired account content remains')
