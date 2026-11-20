import json
from types import SimpleNamespace

import httpx
import openai
import pytest
from fastapi.testclient import TestClient

from erp_module.api import app
from erp_module.tutor import client as llm
from erp_module.tutor import routes
from erp_module.tutor.context import build_context
from erp_module.tutor.tools import to_event

client = TestClient(app)


@pytest.fixture(autouse=True)
def no_keys(monkeypatch):
    for var in ("GROQ_API_KEY", "GEMINI_API_KEY", "TUTOR_TEXT_MODEL", "TUTOR_VISION_MODEL", "GROQ_BASE_URL", "GEMINI_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    routes._cache.clear()
    routes._calls.clear()


def _events(body: str) -> list[tuple[str, dict]]:
    out = []
    for block in body.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        out.append((lines["event"], json.loads(lines["data"])))
    return out


def _chunk(text=None, tool=None):
    tool_calls = None
    if tool:
        tool_calls = [SimpleNamespace(index=0, function=SimpleNamespace(name=tool[0], arguments=tool[1]))]
    return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=text, tool_calls=tool_calls))])


class FakeClient:
    def __init__(self, chunks=None, error=None, json_reply=None):
        self.calls = []

        def create(**kwargs):
            self.calls.append(kwargs)
            if error:
                raise error
            if kwargs.get("stream"):
                return iter(chunks or [])
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(json_reply)))])

        self.chat = SimpleNamespace(completions=SimpleNamespace(create=create))


def _session_with_results(params):
    sid = client.post("/api/data/sample").json()["session_id"]
    client.post(f"/api/sessions/{sid}/process", json=params)
    return sid


def test_gemini_answers_first_and_groq_is_the_backup(monkeypatch):
    assert llm.route() is None and llm.status()["enabled"] is False
    monkeypatch.setenv("GROQ_API_KEY", "g")
    assert [p.name for p in llm.providers()] == ["groq"]  # only one key: it answers everything
    assert llm.status() == {"enabled": True, "text_provider": "groq", "backup_provider": None, "vision_provider": None}
    monkeypatch.setenv("GEMINI_API_KEY", "m")
    assert [p.name for p in llm.providers()] == ["gemini", "groq"]
    assert llm.status() == {"enabled": True, "text_provider": "gemini", "backup_provider": "groq", "vision_provider": "gemini"}


def test_offline_without_keys():
    assert client.get("/api/tutor/status").json()["enabled"] is False
    res = client.post("/api/tutor/chat", json={"messages": [{"role": "user", "content": "hi"}]})
    events = _events(res.text)
    assert events[0][0] == "error" and events[0][1]["kind"] == "offline"
    assert client.post("/api/tutor/quiz", json={}).status_code == 503


def test_context_has_numbers_but_no_raw_data(sample, params):
    from erp_module.sessions import store

    sid = _session_with_results(params)
    text = build_context(store.get(sid), "erp")
    assert "Current step: 4 ERP" in text
    assert "rejection threshold 150.0 µV" in text
    assert "Condition 'error'" in text and "Difference wave error − correct" in text
    assert len(text) < 3000  # summaries only, never the trial arrays


def test_tool_calls_are_validated(params):
    ok = to_event("propose_params", json.dumps({"changes": {"l_freq": 2.0}, "title": "HP 2 Hz", "watch": "P300"}), params)
    assert ok[0] == "action" and ok[1]["changes"] == {"l_freq": 2.0}
    assert to_event("propose_params", json.dumps({"changes": {"l_freq": 50.0}}), params) is None  # above low-pass
    assert to_event("propose_params", json.dumps({"changes": {"rm_rf": 1}}), params) is None
    assert to_event("propose_params", "{not json", params) is None
    assert to_event("go_to_step", json.dumps({"step": "erp"}), params)[0] == "navigate"
    assert to_event("go_to_step", json.dumps({"step": "nowhere"}), params) is None


def test_chat_streams_text_and_action_cards(monkeypatch, sample, params):
    monkeypatch.setenv("GROQ_API_KEY", "g")
    fake = FakeClient(chunks=[
        _chunk("Look at "), _chunk("Pz."),
        _chunk(tool=("propose_params", json.dumps({"changes": {"h_freq": 15.0}, "title": "Low-pass 15 Hz", "watch": "smoother"}))),
    ])
    monkeypatch.setattr(llm, "make_client", lambda provider, **kw: fake)
    sid = _session_with_results(params)
    res = client.post("/api/tutor/chat", json={"session_id": sid, "step": "erp", "messages": [{"role": "user", "content": "why?"}]})
    events = _events(res.text)
    assert [e for e, _ in events] == ["delta", "delta", "action", "done"]
    assert events[2][1]["changes"] == {"h_freq": 15.0}
    sent = fake.calls[0]["messages"][-1]["content"]
    assert "[App state]" in sent and "Condition 'error'" in sent


def test_tutor_describes_the_settings_on_screen_not_the_last_request(monkeypatch, sample, params):
    # The browser reuses cached results after Undo, so the server's last /process call can be for other settings.
    monkeypatch.setenv("GROQ_API_KEY", "g")
    fake = FakeClient(chunks=[_chunk("ok")])
    monkeypatch.setattr(llm, "make_client", lambda provider, **kw: fake)
    sid = _session_with_results({**params, "reject_uv": 40})  # the undone experiment
    on_screen = {**params, "reject_uv": 150}
    res = client.post("/api/tutor/chat", json={
        "session_id": sid, "step": "erp", "params": on_screen,
        "messages": [{"role": "user", "content": "why?"}],
    })
    assert res.status_code == 200
    sent = fake.calls[0]["messages"][-1]["content"]
    assert "rejection threshold 150.0 µV" in sent and "40.0 µV" not in sent
    expected = client.post(f"/api/sessions/{sid}/process", json=on_screen).json()
    kept = expected["drop"]["kept"]
    assert f"{kept} kept" in sent


def test_quiz_and_grade_also_use_the_settings_on_screen(monkeypatch, sample, params):
    monkeypatch.setenv("GROQ_API_KEY", "g")
    fake = FakeClient(json_reply={"score": 2, "feedback": "good"})
    monkeypatch.setattr(llm, "make_client", lambda provider, **kw: fake)
    sid = _session_with_results({**params, "reject_uv": 40})
    res = client.post("/api/tutor/grade", json={
        "session_id": sid, "question": "q", "answer": "a", "params": {**params, "reject_uv": 150},
    })
    assert res.status_code == 200
    assert "rejection threshold 150.0 µV" in fake.calls[0]["messages"][-1]["content"]


def test_image_goes_to_gemini_and_is_dropped_for_groq(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "g")
    sent = []
    def fake(p, **kw):
        client_ = FakeClient(chunks=[_chunk("ok")])
        create = client_.chat.completions.create
        client_.chat.completions.create = lambda **k: sent.append((p.name, isinstance(k["messages"][-1]["content"], list))) or create(**k)
        return client_
    monkeypatch.setattr(llm, "make_client", fake)
    body = {"messages": [{"role": "user", "content": "explain"}], "plot": {"name": "erp", "png_base64": "aGk="}}
    client.post("/api/tutor/chat", json=body)
    monkeypatch.setenv("GEMINI_API_KEY", "m")
    routes._cache.clear()
    client.post("/api/tutor/chat", json=body)
    assert sent == [("groq", False), ("gemini", True)]  # Groq gets the text only; Gemini sees the image


def _rate_limited():
    return openai.RateLimitError("slow down", response=httpx.Response(429, request=httpx.Request("POST", "http://x")), body=None)


def test_a_busy_gemini_hands_the_question_to_groq(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "g")
    monkeypatch.setenv("GEMINI_API_KEY", "m")
    routes._cache.clear()
    fakes = {"gemini": FakeClient(error=_rate_limited()), "groq": FakeClient(chunks=[_chunk("from the backup")])}
    retries = {}
    def make(p, max_retries=3):
        retries[p.name] = max_retries
        return fakes[p.name]
    monkeypatch.setattr(llm, "make_client", make)
    events = _events(client.post("/api/tutor/chat", json={"messages": [{"role": "user", "content": "hi"}]}).text)
    assert events == [("delta", {"text": "from the backup"}), ("done", {"provider": "groq"})]
    assert retries == {"gemini": 1, "groq": 3}  # the first provider gives up quickly when a backup waits

    good = {"score": 2, "feedback": "Right."}
    fakes["groq"] = FakeClient(json_reply=good)
    assert client.post("/api/tutor/grade", json={"question": "q", "answer": "a"}).json() == good


def test_rate_limit_becomes_busy_event(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "g")
    err = openai.RateLimitError("slow down", response=httpx.Response(429, request=httpx.Request("POST", "http://x")), body=None)
    monkeypatch.setattr(llm, "make_client", lambda p, **kw: FakeClient(error=err))
    res = client.post("/api/tutor/chat", json={"messages": [{"role": "user", "content": "hi"}]})
    assert _events(res.text)[0] == ("error", {"kind": "busy", "message": routes._busy_message()["message"]})


def test_quiz_output_is_validated(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "g")
    good = {"questions": [{"question": "Q?", "options": ["a", "b", "c", "d"], "answer_index": 2, "explanation": "because"}]}
    monkeypatch.setattr(llm, "make_client", lambda p, **kw: FakeClient(json_reply=good))
    assert client.post("/api/tutor/quiz", json={"n": 1}).json() == good
    bad = {"questions": [{"question": "Q?", "options": ["a", "b"], "answer_index": 7, "explanation": ""}]}
    monkeypatch.setattr(llm, "make_client", lambda p, **kw: FakeClient(json_reply=bad))
    assert client.post("/api/tutor/quiz", json={"n": 1}).status_code == 502


def test_a_suggestion_written_as_json_still_becomes_a_card(monkeypatch, sample, params):
    """Some models write the suggestion into their reply instead of calling the tool."""
    monkeypatch.setenv("GROQ_API_KEY", "g")
    written = json.dumps({"changes": {"reject_uv": 200}, "title": "Raise the threshold", "watch": "kept epochs"})
    fake = FakeClient(chunks=[_chunk("Try a higher threshold.\n\n```json\n"), _chunk(written), _chunk("\n```")])
    monkeypatch.setattr(llm, "make_client", lambda provider, **kw: fake)
    sid = _session_with_results(params)
    res = client.post("/api/tutor/chat", json={"session_id": sid, "step": "epoching", "messages": [{"role": "user", "content": "threshold?"}]})
    actions = [data for event, data in _events(res.text) if event == "action"]
    assert actions == [{"changes": {"reject_uv": 200}, "title": "Raise the threshold", "watch": "kept epochs"}]


def test_a_written_suggestion_with_invalid_settings_is_ignored(params):
    from erp_module.tutor.tools import proposal_in_text

    assert proposal_in_text("No JSON here.") is None
    assert proposal_in_text('Set {"changes": {"l_freq": 50}} please') == '{"changes": {"l_freq": 50}}'
    assert to_event("propose_params", proposal_in_text('{"changes": {"l_freq": 50}}'), params) is None


def test_a_reply_that_is_only_a_card_gets_a_line_of_text(monkeypatch, sample, params):
    monkeypatch.setenv("GROQ_API_KEY", "g")
    fake = FakeClient(chunks=[_chunk(tool=("propose_params", json.dumps({"changes": {"reject_uv": 200}, "title": "Raise it", "watch": "kept"})))])
    monkeypatch.setattr(llm, "make_client", lambda provider, **kw: fake)
    sid = _session_with_results(params)
    events = _events(client.post("/api/tutor/chat", json={"session_id": sid, "messages": [{"role": "user", "content": "?"}]}).text)
    kinds = [event for event, _ in events]
    assert kinds == ["delta", "action", "done"]
    assert events[0][1]["text"].startswith("Here is an experiment to try")


def test_filter_suggestions_use_plain_names_and_map_back(params):
    from erp_module.tutor.tools import TOOLS

    schema = TOOLS[0]["function"]["parameters"]["properties"]["changes"]["properties"]
    assert "high_pass_hz" in schema and "low_pass_hz" in schema and "h_freq" not in schema
    event = to_event("propose_params", json.dumps({"changes": {"high_pass_hz": 1.0}, "title": "HP 1 Hz", "watch": "P3"}), params)
    assert event[1]["changes"] == {"l_freq": 1.0}
    event = to_event("propose_params", json.dumps({"changes": {"low_pass_hz": 0}, "title": "Low-pass off", "watch": "noise"}), params)
    assert event[1]["changes"] == {"h_freq": 0}
