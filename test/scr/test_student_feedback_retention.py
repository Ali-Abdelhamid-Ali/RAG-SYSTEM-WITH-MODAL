"""The product's feedback request does not extend trace retention."""
import json
from uuid import UUID, uuid4

import pytest
from langsmith import Client as ActualClient
from langsmith.schemas import LangSmithInfo
from requests import Response

from test.scr.test_student_feedback_langsmith import Client, OWNER, SETTINGS, event, exporter


@pytest.mark.parametrize("state,rating", [("set", "like"), ("cleared", None)])
def test_product_feedback_serializes_no_retention_extension(monkeypatch, state, rating):
    item = event()
    item.update(event_state=state, rating=rating, revision=3, supersedes=str(uuid4()))
    fixture = Client(item)
    posts = []
    monkeypatch.setattr(ActualClient, "info", property(lambda _: LangSmithInfo(version="0.0.0", batch_ingest_config={})))

    def request(self, method, path, **kwargs):
        assert method == "POST" and path == "/feedback"
        payload = json.loads(kwargs["request_kwargs"]["data"])
        posts.append(payload)
        fixture.feedback = dict(id=UUID(item["id"]), run_id=fixture.root["id"],
                                key=payload["key"], value=payload["value"], score=None)
        response = Response()
        response.status_code = 200
        response._content = b"{}"
        return response

    monkeypatch.setattr(ActualClient, "request_with_retries", request)
    monkeypatch.setattr(ActualClient, "read_project", lambda self, **kw: fixture.read_project(**kw))
    monkeypatch.setattr(ActualClient, "read_run", lambda self, *args, **kw: fixture.read_run(*args, **kw))
    monkeypatch.setattr(ActualClient, "read_feedback", lambda self, ident: fixture.read_feedback(ident))
    client = ActualClient(api_url="https://example.invalid", api_key="synthetic-only", auto_batch_tracing=False)
    try:
        subject = exporter(client)
        subject.deliver_student_feedback(item, SETTINGS, owner_user_id=OWNER)
        subject.deliver_student_feedback(item, SETTINGS, owner_user_id=OWNER)
    finally:
        client.close()

    assert len(posts) == 1
    assert posts[0]["extend_trace_retention"] is False
    assert "score" not in posts[0]
    assert posts[0]["value"] == dict(revision=3, state=state, rating=rating, supersedes=item["supersedes"])
