"""Bounded authenticated native SPA loader. No provisioning or inline code."""
from html.parser import HTMLParser
import re

import frappe

from . import config

ASSET = '/assets/raven_chat_bridge/js/assistant.js'
MAX_HTML_BYTES = 2 * 1024 * 1024
SCRIPT = ('<script defer src="' + ASSET + '" data-raven-assistant="a0"></script>')


class _Scripts(HTMLParser):
    def __init__(self, text, asset=ASSET):
        super().__init__(convert_charrefs=True)
        self.found = False
        self.asset = asset
        self.body_starts = 0
        self.body_end = None
        self.ambiguous = False
        self.line_offsets = [0] + [match.end() for match in re.finditer('\n', text)]

    def handle_starttag(self, tag, attrs):
        if tag.lower() == 'script' and any(key == 'src' and value == self.asset for key, value in attrs):
            self.found = True
        if tag.lower() == 'body':
            self.body_starts += 1
            if self.body_starts != 1 or self.body_end is not None:
                self.ambiguous = True

    def handle_endtag(self, tag):
        if tag.lower() == 'body':
            if self.body_starts != 1 or self.body_end is not None:
                self.ambiguous = True
                return
            line, column = self.getpos()
            self.body_end = self.line_offsets[line - 1] + column

    def handle_startendtag(self, tag, attrs):
        if tag.lower() == 'body':
            self.ambiguous = True
        else:
            self.handle_starttag(tag, attrs)


def after_request(response=None, request=None):
    """Change only buffered HTML GETs on the two native SPA route families."""
    if request is None or response is None or request.method != 'GET' or response.status_code != 200:
        return
    path = request.path
    if not isinstance(path, str) or not any(path == root or path.startswith(root + '/') for root in ('/raven', '/lms')):
        return
    user = getattr(frappe.session, 'user', None)
    if not isinstance(user, str) or not user or user == 'Guest' or not (config.profile() or config.full_auth_enabled()):
        return
    try:
        master = config.enabled('raven_chat_bridge_enabled')
        view = config.enabled('assistant_view_enabled')
        full = config.full_auth_enabled()
        active = master or view or full
    except frappe.ValidationError:
        return
    if not active or response.mimetype != 'text/html' or response.is_streamed or response.direct_passthrough:
        return
    if response.headers.get('Content-Encoding') or response.headers.get('Content-Disposition'):
        return
    if response.mimetype_params.get('charset', 'utf-8').lower() not in ('utf-8', 'utf8'):
        return
    chunks = response.response
    if not isinstance(chunks, (list, tuple)):
        return
    size = 0
    for chunk in chunks:
        if not isinstance(chunk, (str, bytes)):
            return
        size += len(chunk.encode('utf-8')) if isinstance(chunk, str) else len(chunk)
        if size > MAX_HTML_BYTES:
            return
    body = response.get_data()
    if len(body) > MAX_HTML_BYTES:
        return
    try:
        text = body.decode('utf-8')
        asset = '/assets/raven_chat_bridge/js/assistant_full_auth.js' if full else ASSET
        script = ('<script defer src="' + asset + '" data-raven-assistant="full-auth"></script>') if full else SCRIPT
        parser = _Scripts(text, asset)
        parser.feed(text)
        parser.close()
    except (UnicodeError, ValueError):
        return
    if parser.found:
        return
    if parser.ambiguous or parser.body_starts != 1 or parser.body_end is None:
        return
    position = parser.body_end
    response.set_data((text[:position] + script + text[position:]).encode('utf-8'))
    for key in ('ETag', 'Last-Modified', 'Content-MD5', 'Digest', 'Content-Digest'):
        response.headers.pop(key, None)
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['Pragma'] = 'no-cache'
    vary = [part.strip() for part in response.headers.get('Vary', '').split(',') if part.strip()]
    if '*' not in vary and not any(part.lower() == 'cookie' for part in vary):
        vary.append('Cookie')
    response.headers['Vary'] = ', '.join(vary)
