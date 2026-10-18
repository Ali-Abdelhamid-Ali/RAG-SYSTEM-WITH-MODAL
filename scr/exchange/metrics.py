"""HTTP timing and status only; no URL, request body or identity labels."""
from scr.observability import SafeStageTimer


class SafeRequestMetricsMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        timer = SafeStageTimer.begin('http_request')
        status = 500
        async def measured_send(message):
            nonlocal status
            if message['type'] == 'http.response.start':
                status = message['status']
            await send(message)
        try:
            await self.app(scope, receive, measured_send)
        finally:
            timer.end(http_status=status)
