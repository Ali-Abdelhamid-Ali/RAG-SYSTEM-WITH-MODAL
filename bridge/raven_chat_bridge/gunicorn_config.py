"""Opt-in managed ingress: GUNICORN_CMD_ARGS=--config python:raven_chat_bridge.gunicorn_config.

Only this hook is configured. The managed command retains its application,
worker class, bind, concurrency and timeout settings. A pre-existing Gunicorn
config/hook must be reviewed before choosing this config; configs do not merge.
"""


def post_worker_init(worker):
    """Install the limiter after app initialization and before serving requests.

    Exceptions intentionally propagate: Gunicorn must fail worker boot rather
    than serve the original unguarded application. Never mutate frappe.app.
    """
    from raven_chat_bridge.wsgi_s2s_guard import wrap_wsgi_app

    worker.wsgi = wrap_wsgi_app(worker.wsgi)
