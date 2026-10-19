"""Explicit signed gateway retrieval; native gates still run in the caller.

The approved class comes from the operator's dataset configuration, never from
student input. Pin and response validation are identical to local retrieval.
"""
from __future__ import annotations

import secrets
from urllib.parse import urlsplit

from scr.shared.service_auth import ServiceAuthRequest, ServicePurpose, sign_http_request

from .local_retrieval import LocalRetrievalClient


class GatewayRetrievalClient(LocalRetrievalClient):
    def __init__(self, *, auth_settings, site, cloud_approval, **kwargs):
        if not isinstance(cloud_approval, dict) or not cloud_approval.get('data_class'):
            raise ValueError('cloud_approval_required')
        self._auth, self._site, self._approval = auth_settings, site, dict(cloud_approval)
        super().__init__(**kwargs)

    def _body(self, payload, priority):
        raw = super()._body({**payload, 'cloud_approval': self._approval}, priority)
        return raw

    def _headers(self, path, body, priority):
        # Sign the exact bytes, including classification, model pins and priority.
        url = urlsplit(self._url + path)
        facts = ServiceAuthRequest('POST', 'https', url.netloc, url.path, '', {}, body)
        signed = sign_http_request(facts, key=self._auth.signing_key(purpose=ServicePurpose.GATEWAY, site=self._site),
                                   owner_user_id=None, channel_id=None, nonce=secrets.token_urlsafe(24))
        return {**signed, 'content-type': 'application/json', 'x-rag-priority': priority, 'x-retrieval-priority': priority}
