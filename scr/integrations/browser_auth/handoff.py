"""Browser-owned acceptance using current signed native envelopes and shared use cases."""
import asyncio
import json
import httpx
from scr.shared.service_auth import MAX_SIGNED_BODY_BYTES, ServicePurpose, sign_service_request
from scr.stores.browser_sessions.contracts import BrowserDenied
from .context import identifier
from .oauth_client import ProviderUnavailable, strict_json

class NativeBrowserHandoff:
    def __init__(self, client, *, accept_job):
        if not callable(accept_job):
            raise RuntimeError('native_acceptance_not_configured')
        self.client = client
        self.accept_job = accept_job
    async def _call(self, method, payload, *, write=False):
        settings = self.client.settings
        url = settings.provider_origin + '/api/method/raven_chat_bridge.api.' + method
        body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode()
        headers = sign_service_request(settings=self.client.auth,
            purpose=ServicePurpose.RESULT_WRITE if write else ServicePurpose.NATIVE_READ,
            site=settings.site, method='POST', transport_url=url, body=body,
            owner_user_id=payload['owner_user_id'], channel_id=payload['channel_id'])
        headers['Accept-Encoding'] = 'identity'
        try:
            async with asyncio.timeout(settings.request_timeout):
                async with self.client.client.stream('POST', url, headers=headers, content=body, follow_redirects=False) as response:
                    if response.status_code in (401, 403, 404):
                        raise BrowserDenied('native_handoff_denied')
                    if response.status_code != 200 or response.headers.get('content-encoding', 'identity') != 'identity':
                        raise ProviderUnavailable('native_handoff_unavailable')
                    raw = bytearray()
                    async for chunk in response.aiter_raw():
                        raw.extend(chunk)
                        if len(raw) > MAX_SIGNED_BODY_BYTES:
                            raise ProviderUnavailable('native_handoff_limit')
                    value = strict_json(raw)
        except (httpx.HTTPError, TimeoutError, ValueError):
            raise ProviderUnavailable('native_handoff_unavailable') from None
        if isinstance(value, dict) and set(value) == {'message'}:
            value = value['message']
        return value
    def _channel(self, channel, context):
        identifier(channel)
        if channel not in context.thread_channels:
            raise BrowserDenied('assistant_channel_denied')
    async def pending(self, identity, context, channel, cursor):
        self._channel(channel, context)
        if cursor is not None:
            identifier(cursor)
        payload = {'owner_user_id': identity.owner_user_id, 'channel_id': channel, 'cursor': cursor}
        value = await self._call('native_browser_pending_handoffs', payload)
        if (not isinstance(value, dict) or set(value) != {'schema_version', 'owner_user_id', 'channel_id', 'items', 'next_cursor'}
                or type(value['schema_version']) is not int or value['schema_version'] != 1
                or value['owner_user_id'] != identity.owner_user_id or value['channel_id'] != channel
                or type(value['items']) is not list or len(value['items']) > 32):
            raise BrowserDenied('native_pending_invalid')
        names = set()
        for item in value['items']:
            if type(item) is not dict or set(item) != {'question_message_id', 'source_revision'}:
                raise BrowserDenied('native_pending_invalid')
            name = identifier(item['question_message_id'])
            if name in names or type(item['source_revision']) is not int or item['source_revision'] < 0:
                raise BrowserDenied('native_pending_invalid')
            names.add(name)
        next_cursor = value['next_cursor']
        if next_cursor is not None and (len(value['items']) != 32 or identifier(next_cursor) != value['items'][-1]['question_message_id'] or next_cursor == cursor):
            raise BrowserDenied('native_pending_invalid')
        return {'items': value['items'], 'next_cursor': next_cursor}
    async def submit(self, identity, context, channel, message, revision, request):
        self._channel(channel, context)
        identifier(message)
        if type(revision) is not int or not 0 <= revision <= 2147483647:
            raise BrowserDenied('source_revision_invalid')
        bound = {'owner_user_id': identity.owner_user_id, 'channel_id': channel,
            'question_message_id': message, 'source_revision': revision}
        value = await self._call('native_browser_submit_envelope', bound)
        fields = {'schema_version', *bound, 'question', 'library_selection', 'selection_cleared', 'image_attachment_id'}
        if (not isinstance(value, dict) or set(value) != fields or type(value['schema_version']) is not int
                or value['schema_version'] != 1 or type(value['source_revision']) is not int or type(value['selection_cleared']) is not bool
                or (value['selection_cleared'] and value['library_selection'] is not None) or any(value.get(k) != v for k, v in bound.items())):
            raise BrowserDenied('native_envelope_invalid')
        payload = {k: v for k, v in value.items() if k not in {'schema_version', 'selection_cleared'}}
        options = {'selection_cleared': True} if value['selection_cleared'] else {}
        accepted = await self.accept_job(payload, request, **options)
        # Acceptance is already durable. Ack failure must not undo or re-submit
        # inference: a later pending recovery repeats the same deterministic job.
        receipt = await self._call('acknowledge_browser_acceptance', {**bound, 'job_id': str(accepted.job_id)}, write=True)
        if receipt != {'schema_version': 1, 'job_id': str(accepted.job_id)}:
            raise ProviderUnavailable('native_ack_invalid')
        return accepted.model_dump(mode='json')
