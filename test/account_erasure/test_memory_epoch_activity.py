"""Native UI activity writes the verified epoch's state, never legacy NULL."""
from pathlib import Path
import sys
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import unittest
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from sqlalchemy import select, create_engine, event
from sqlalchemy.pool import StaticPool
from sqlalchemy.orm import sessionmaker
from scr.DB.crud.conversation_activity import NativeConversationActivityRepository, NativeConversationEventLedger
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.DB.schemas.conversation_activity import NativeChatEventCreate
from scr.DB.schemas.raven_provenance import RavenConversationRef
import test_memory_epoch_state as fixture


class ActivityEpochTests(unittest.TestCase):
    setUp = fixture.MemoryEpochTests.setUp

    def test_route_passes_verified_epoch_to_actual_event_writer(self):
        from scr.integrations.api_contracts import ChatEventPayload
        from scr.integrations.chat_metadata_api import record_chat_event
        engine = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread':False})
        self.addCleanup(engine.dispose)
        @event.listens_for(engine, 'connect')
        def collation(conn, _): conn.create_collation('utf8mb4_unicode_ci', lambda a,b: (a>b)-(a<b))
        UserMemoryFact.__table__.create(engine)
        factory = sessionmaker(engine)
        access = SimpleNamespace(owner=self.new, session_factory=factory)
        reference = RavenConversationRef(owner_user_id=self.new.user_id,site='site',channel_id='channel')
        request = SimpleNamespace(state=SimpleNamespace(request_id=None),app=SimpleNamespace(state=SimpleNamespace()))
        payload = ChatEventPayload(event_id=uuid4(),ui_session_id=uuid4(),event_type='open')
        with patch('scr.integrations.chat_metadata_api.resolve_chat_access', AsyncMock(return_value=access)), \
             patch('scr.integrations.chat_metadata_api.configured_native_read_facade', return_value=object()), \
             patch('scr.integrations.chat_metadata_api._configured_event_ledger', return_value=NativeConversationEventLedger()), \
             patch('scr.integrations.chat_metadata_api._native_conversation_reference', return_value=reference):
            result = asyncio.run(record_chat_event(uuid4(),payload,request))
        self.assertEqual(result['status'],'recorded')
        with factory() as session:
            row = session.scalar(select(UserMemoryFact))
            self.assertEqual(row.owner_identity_epoch,'b'*64)

    def test_record_event_creates_bound_state_not_null(self):
        reference = RavenConversationRef(owner_user_id=self.new.user_id,site='site',channel_id='channel')
        event = NativeChatEventCreate(event_id=uuid4(),ui_session_id=uuid4(),event_type='open')
        with self.factory.begin() as session:
            status, _ = NativeConversationActivityRepository(session).record_event(
                reference=reference,payload=event,ledger=NativeConversationEventLedger(),identity_epoch=self.new.identity_epoch)
            self.assertEqual(status,'recorded')
        with self.factory() as session:
            rows = list(session.scalars(select(UserMemoryFact)))
            self.assertEqual(len(rows),1)
            self.assertEqual(rows[0].owner_identity_epoch,'b'*64)


if __name__ == '__main__': unittest.main()
