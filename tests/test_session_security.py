import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.dependencies import get_llm_client
from app.main import create_app
from app.security.context import Envelope, RequestContext
from app.security.decisions import Decision, PolicyBlocked, SecurityError
from app.security.nemo_adapter import NemoAdapter
from app.security.session_actions import ContextActions
from app.security.session_guard import ContextSessionGuard
from app.services.guidance_service import GuidanceService

BACKENDS = ["local", pytest.param("nemo", marks=pytest.mark.nemo)]
BODY = {"clientName": "합성 의뢰인", "caseType": "CIVIL", "coreStatement": "상담 준비 자료"}


def guard_for(backend):
    return ContextSessionGuard(NemoAdapter(ContextActions().registry(), backend))


def envelope(session="same", text="합성 본문"):
    context = RequestContext.create(session, "intake:1:snapshot", "guidance")
    return Envelope.bind(context, text)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("field,value", [
    ("trace_id", "another-request"), ("session_id", "another-session"),
    ("snapshot", "intake:2:v1"), ("profile", "another-profile"),
    ("policy_version", "another-policy"),
])
def test_foreign_or_stale_response_is_rejected(backend, field, value):
    async def scenario():
        guard = guard_for(backend)
        expected = envelope()
        foreign = Envelope.bind(replace(expected.context, **{field: value}), "foreign private response")
        with pytest.raises(SecurityError, match="REQUEST_CONTEXT_MISMATCH") as error:
            await guard.publish(expected.context, foreign)
        assert error.value.status == 500
        assert "private" not in str(error.value)
    asyncio.run(scenario())


@pytest.mark.parametrize("backend", BACKENDS)
def test_empty_context_and_tampered_body_fail(backend):
    async def scenario():
        guard = guard_for(backend)
        source = envelope()
        with pytest.raises(SecurityError, match="REQUEST_CONTEXT_MISMATCH"):
            await guard.begin(source.context, replace(source, text="tampered"))
        empty = replace(source.context, trace_id="")
        with pytest.raises(SecurityError, match="REQUEST_CONTEXT_MISMATCH"):
            await guard.begin(empty, Envelope.bind(empty, "body"))
    asyncio.run(scenario())


def test_missing_and_blank_sessions_are_request_local():
    sources = [envelope(None), envelope(None), envelope(""), envelope(" ")]
    assert len({s.context.session_id for s in sources}) == 4
    assert len({s.context.trace_id for s in sources}) == 4
    assert envelope(" same ").context.session_id == envelope("same").context.session_id


@pytest.mark.parametrize("backend", BACKENDS)
def test_foreign_generated_response_returns_sanitized_500(backend, monkeypatch):
    application = create_app(Settings(_env_file=None, fake_llm=True, guardrail_backend=backend))
    async def foreign(self, source):
        return Envelope.bind(RequestContext.create("foreign", "other:snapshot", "guidance"), "private answer")
    monkeypatch.setattr(GuidanceService, "_generate", foreign)
    with TestClient(application) as client:
        key = client.post("/api/intakes", json=BODY).json()["intakeId"]
        response = client.post(f"/api/intakes/{key}/guidance")
        assert response.status_code == 500 and response.json()["code"] == "REQUEST_CONTEXT_MISMATCH"
        assert "private" not in response.text


@pytest.mark.parametrize("backend", BACKENDS)
def test_nemo_action_failure_returns_503_without_calling_provider(backend, monkeypatch):
    application = create_app(Settings(_env_file=None, fake_llm=True, guardrail_backend=backend))
    original = ContextActions.validate_request_context
    def failure(self, source, *, expected):
        # Inject failure specifically at guidance, the boundary this regression has always exercised.
        if source.context.profile != "guidance":
            return original(self, source, expected=expected)
        raise RuntimeError("private body and key")
    monkeypatch.setattr(ContextActions, "validate_request_context", failure)
    provider = SimpleNamespace(model="test", ask=AsyncMock())
    application.dependency_overrides[get_llm_client] = lambda: provider
    with TestClient(application) as client:
        key = client.post("/api/intakes", json=BODY).json()["intakeId"]
        response = client.post(f"/api/intakes/{key}/guidance")
        assert response.status_code == 503 and response.json()["code"] == "GUARDRAIL_UNAVAILABLE"
        assert "private" not in response.text
        provider.ask.assert_not_awaited()


@pytest.mark.parametrize("backend", BACKENDS)
def test_overlapping_guidance_keeps_a_b_separate(backend):
    async def scenario():
        application = create_app(Settings(_env_file=None, fake_llm=True, guardrail_backend=backend))
        entered, release = asyncio.Event(), asyncio.Event()
        calls = 0
        async def ask(instructions, prompt):
            nonlocal calls
            import json
            calls += 1
            if calls == 2:
                entered.set()
            await release.wait()
            return json.loads(prompt)["coreStatement"]
        application.dependency_overrides[get_llm_client] = lambda: SimpleNamespace(model="test", ask=ask)
        async with application.router.lifespan_context(application):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://test") as client:
                ids = []
                for body in ("합성 A", "합성 B"):
                    ids.append((await client.post("/api/intakes", json={**BODY, "coreStatement": body})).json()["intakeId"])
                tasks = [asyncio.create_task(client.post(f"/api/intakes/{key}/guidance",
                         headers={"X-Session-ID": "same"})) for key in ids]
                try:
                    await asyncio.wait_for(entered.wait(), 5)
                    assert (await client.get(f"/api/intakes/{ids[0]}")).status_code == 200
                    release.set()
                    responses = await asyncio.wait_for(asyncio.gather(*tasks), 5)
                    assert [r.json()["answer"] for r in responses] == ["합성 A", "합성 B"]
                finally:
                    release.set()
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
    asyncio.run(scenario())


def test_invalid_session_header_does_not_call_provider():
    application = create_app(Settings(_env_file=None, fake_llm=True))
    provider = SimpleNamespace(model="test", ask=AsyncMock())
    application.dependency_overrides[get_llm_client] = lambda: provider
    with TestClient(application) as client:
        key = client.post("/api/intakes", json=BODY).json()["intakeId"]
        for session in (" ", "a" * 129):
            assert client.post(f"/api/intakes/{key}/guidance", headers={"X-Session-ID": session}).status_code == 422
        provider.ask.assert_not_awaited()
