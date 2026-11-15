"""Conversation-owned checkpoint ownership reads and scope derivation."""
from dataclasses import dataclass
from sqlalchemy import select
from scr.DB.models.checkpoint_ownership import CheckpointOwnership
from scr.DB.identity_rows import exact_owned_rows
from scr.stores.Orchestration.checkpoint_scope import memory_thread_prefix


@dataclass(frozen=True, slots=True)
class CheckpointView:
    prefix: str
    owner_user_id: str
    site: str
    channel_id: str
    identity_epoch: str


def _view(row):
    return CheckpointView(row.prefix, row.owner_user_id, row.site, row.channel_id, row.identity_epoch)


def lock_owned(session, binding):
    rows = exact_owned_rows(session, CheckpointOwnership, owner=binding.owner_user_id,
                            site=binding.site, epoch=binding.identity_epoch)
    return tuple(_view(row) for row in rows)


def initial_bindings(session, binding):
    rows = session.scalars(select(CheckpointOwnership).where(
        CheckpointOwnership.owner_user_id == binding.owner_user_id,
        CheckpointOwnership.identity_epoch == binding.identity_epoch,
        CheckpointOwnership.site == binding.site))
    return tuple(_view(row) for row in rows)


def locked_prefixes(session, binding):
    return list(session.scalars(select(CheckpointOwnership.prefix).where(
        CheckpointOwnership.owner_user_id == binding.owner_user_id,
        CheckpointOwnership.identity_epoch == binding.identity_epoch,
        CheckpointOwnership.site == binding.site).with_for_update()))


def expected_prefix(row):
    return memory_thread_prefix(owner_user_id=row.owner_user_id, site=row.site,
                                channel_id=row.channel_id, identity_epoch=row.identity_epoch)


def legacy_prefix(row):
    return memory_thread_prefix(owner_user_id=row.user_id, site=row.raven_site, channel_id=row.raven_channel_id)
