"""Production client + real inbox against the repository fake, no socket."""
from datetime import UTC, datetime, timedelta
import json

import anyio
import httpx
from fastapi.testclient import TestClient

from scr.integrations.frappe_rest.client import FrappeRestClient
from scr.integrations.frappe_rest.delivery import FrappeRestReplyPublisher
from scr.integrations.frappe_rest.inbox import RavenInboxPoller
from scr.integrations.frappe_rest.raven_source import FrappeRestRavenReader
from scr.integrations.frappe_rest.settings import RavenInboxSettings
from test.scr.integrations.frappe_rest._fake_frappe import ASSISTANT_KEY, SERVICE_KEY, settings
from test.scr.integrations.frappe_rest.test_inbox import MemoryCursorStore, RecordingAcceptor
from tools.load.fakes.fake_frappe import RavenState, Settings, create_app


def world():
    state = RavenState(Settings(delay_ms=0))
    client = FrappeRestClient(settings(assistant_user=state.settings.assistant), assistant_credential=ASSISTANT_KEY, service_credential=SERVICE_KEY,
                             http_client=httpx.Client(transport=httpx.MockTransport(state.dispatch)), sleep=lambda _: None)
    return state, client


def control(state, method, path, body=None):
    return state.dispatch(httpx.Request(method, 'http://fake.invalid'+path, json=body))


def test_client_raven3_shapes_edits_threads_pagination_lms_and_attachments():
    fake, client = world()
    user, dm = fake.ensure('lt-17')
    roots = control(fake,'POST','/_load/raven/dm/17/messages',{'batch':[{'text':'What is cornea?'},{'message_type':'Image','filename':'image.png'}]}).json()['messages']
    assert roots[0]['message_batch_id'] == roots[1]['message_batch_id']
    assert client.list_direct_message_channels()[0]['name'] == dm
    assert client.get_channel(dm)['dm_user_1'] == user
    assert set(client.list_channel_members(dm)) == {user,fake.settings.assistant}
    assert len(client.channel_messages(dm,limit=10)) == 2
    assert client.older_channel_messages(dm,from_message=roots[1]['name'],limit=10)[0]['name'] == roots[0]['name']
    assert client.channel_messages(dm,limit=2,base_message=roots[0]['name'])
    assert client.download_file(roots[1]['file']).startswith(b'\x89PNG')
    reply = client.send_message(dm,'<p>⏳</p>',linked_message=roots[0]['name'],json_content={'load':True})
    assert client.edit_message(reply['name'],'<p>القرنية تكسر الضوء</p>')['is_edited'] == 1
    assert client.get_message(reply['name'])['content'] == 'القرنية تكسر الضوء'
    thread = client.create_thread(roots[0]['name'])
    assert thread == roots[0]['name']
    assert client.list_dm_threads(limit=5)[0]['channel_id'] == dm
    assert client.thread_members(thread) == {user,fake.settings.assistant}
    assert client.send_message(thread,'Answer in thread')['channel_id'] == thread
    assert client.get_user(user)['enabled'] == 1
    assert client.list_enrollments(user)[0]['course'] == 'anatomy'
    assert client.list_student_records(user)
    course = client.get_course('anatomy')
    chapter = client.get_document('Course Chapter',course['chapters'][0]['chapter'],principal='service')
    assert client.list_course_lessons('anatomy',names=[chapter['lessons'][0]['lesson']])
    assert json.loads(reply['json']) == {'load':True}


def test_real_inbox_discovers_and_accepts_dm_and_thread_once():
    fake, client = world()
    fake.ensure('2')
    root = control(fake,'POST','/_load/raven/dm/2/messages',{'text':'Explain cornea'}).json()['messages'][0]
    thread = client.create_thread(root['name'])
    control(fake,'POST','/_load/raven/dm/2/messages',{'text':'Explain retina in thread','thread_id':thread})
    now = datetime.now(UTC)+timedelta(seconds=2)
    store, acceptor = MemoryCursorStore(now=now), RecordingAcceptor()
    inbox = RavenInboxPoller(client=client,reader=FrappeRestRavenReader(client),acceptor=acceptor,publisher=FrappeRestReplyPublisher(client),
        cursor_store=store,settings=RavenInboxSettings(settle_seconds=0,initial_lookback_seconds=3600),site='load.invalid',clock=lambda:now)
    async def run():
        await inbox.poll_once()
        count = len(acceptor.received)
        await inbox.poll_once()
        assert count >= 2
        assert len(acceptor.received) == count
        assert any(q.parent_channel_id for q in acceptor.received)
        await inbox.release()
    anyio.run(run)


def test_control_cursor_observes_edits_files_batch_and_reset():
    app = create_app(Settings(delay_ms=0))
    with TestClient(app) as client:
        path = '/_load/raven/dm/1/messages'
        first = client.post(path,json={'text':'question'}).json()['messages'][0]
        cursor = client.get(path).json()['cursor']
        assert client.put(path+'/'+first['name'],json={'text':'edited'}).status_code == 200
        changed = client.get(path,params={'after':cursor}).json()
        assert changed['messages'][0]['content'] == 'edited'
        assert changed['cursor'] != cursor
        assert client.post(path,json={'message_type':'File','filename':'sample.pdf'}).status_code == 201
        assert client.put('/_load/raven/dm/2/messages/'+first['name'],json={'text':'steal'}).status_code == 404
        assert client.get('/api/method/unknown').status_code == 404
        assert client.post('/_load/reset').json() == {'reset':True}
        assert client.get('/stats').json()['messages'] == 0


def test_failure_rates_and_capacity_are_observable():
    with TestClient(create_app(Settings(delay_ms=0,rate_429=1))) as c:
        r = c.get('/api/resource/User')
        assert r.status_code == 429 and r.headers['Retry-After'] == '1'
        assert c.get('/stats').json()['calls']['injected_429'] == 1
    with TestClient(create_app(Settings(delay_ms=0,rate_503=1))) as c:
        assert c.get('/api/resource/User').status_code == 503


def test_empty_inbox_and_real_lms_catalog_content_are_valid():
    from scr.integrations.frappe_rest.lms_reader import FrappeRestLmsReader
    from scr.integrations.frappe_rest.settings import LmsRestReaderSettings
    fake, client = world()
    assert client.list_direct_message_channels() == []
    assert client.list_dm_threads(limit=5) == []
    reader = FrappeRestLmsReader(client,settings=LmsRestReaderSettings(),max_file_bytes=1024*1024)
    pages = list(reader.catalog_pages())
    assert {node.kind for page in pages for node in page.items} == {'course','chapter','lesson'}
    content = reader.lesson_content('anatomy-lesson-1')
    assert 'cornea' in content.body_html.lower()
    assert len(content.attachments) == 1
    attachment = content.attachments[0]
    assert reader.file_bytes(attachment.file,attachment.size).startswith(b'The cornea')


def test_placeholder_edit_is_visible_via_both_control_reads_and_message_lookup():
    """A bot edits ⏳ in place: no second bot message is created."""
    fake, client = world()
    owner, dm = fake.ensure('51')
    root = control(fake,'POST','/_load/raven/dm/51/messages',{'text':'Explain cornea'}).json()['messages'][0]
    initial = control(fake,'GET','/_load/raven/dm/51/messages').json()
    placeholder = client.send_message(dm,'<p>⏳</p>',linked_message=root['name'])
    first = control(fake,'GET','/_load/raven/dm/51/messages?after='+initial['cursor']).json()
    assert first['messages'][0]['name'] == placeholder['name']
    assert first['messages'][0]['edited'] is False
    client.edit_message(placeholder['name'],'<p>القرنية تكسر الضوء</p>')
    changed = control(fake,'GET','/_load/raven/dm/51/messages?after='+first['cursor']).json()
    row = changed['messages'][0]
    assert row['name'] == placeholder['name'] and row['edited'] is True
    assert row['is_edited'] == 1 and row['modified'] > placeholder['modified']
    assert row['linked_message'] == root['name'] and row['owner'] != owner
    # Equivalent to the journey: pin the first reply, then reread that id.
    pinned = first['messages'][0]['name']
    final = control(fake,'GET','/_load/raven/messages/'+pinned).json()['message']
    assert '⏳' not in final['content'] and final['content'] == 'القرنية تكسر الضوء'
    legacy = control(fake,'GET','/_load/raven/dm/51/messages?after='+placeholder['name']).json()
    assert legacy['messages'][-1] == final
    assert len(fake.channel_rows[dm]) == 2
    assert control(fake,'GET','/_load/raven/messages/unknown').status_code == 404


def test_fake_frappe_stamps_messages_in_the_site_time_zone():
    """Real Frappe returns naive site-local timestamps; a UTC stamp hid every new message from the inbox cursor."""

    import importlib.util
    from datetime import datetime, timedelta, timezone
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "fake_frappe_tz", Path(__file__).resolve().parents[3] / "tools/load/fakes/fake_frappe.py"
    )
    module = importlib.util.module_from_spec(spec)
    import sys
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    stamp = module.RavenState(module.Settings(timezone="Africa/Khartoum")).stamp()
    local = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S.%f")
    khartoum_now = datetime.now(timezone(timedelta(hours=2))).replace(tzinfo=None)
    assert abs((local - khartoum_now).total_seconds()) < 60
