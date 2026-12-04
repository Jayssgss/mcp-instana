"""Unit tests for .github/actions/observe-deployment/agent_loop.py.

The model (``llm.chat``) and the MCP connection (``_open_client``) are replaced by
scripted fakes, so no network, server or real model is used. The product path never
uses a fake (D-13); these tests only check the loop logic.
"""

import contextlib
import importlib.util
import json
import os
import pathlib
import stat
import sys
import types

import pytest

_DIR = (pathlib.Path(__file__).resolve().parents[2] / ".github" / "actions" / "observe-deployment")
sys.path.insert(0, str(_DIR))
_spec = importlib.util.spec_from_file_location("agent_loop", _DIR / "agent_loop.py")
al = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(al)

TOKEN = "instana-token-SECRET-123456"
LLM_KEY = "llm-key-SECRET-abcdef"
BASE_URL = "https://tenant.example.instana.io"
URL = "http://127.0.0.1:9999/mcp"

SKILL_TEXT = ("---\nname: change-timeline\nversion: 1.1.0\ncontent_hash: sha256:abc123\n---\n"
              "# Change Timeline\nDo things.")


def _tool(name, read_only=None, description="First paragraph.\n\nSecond paragraph."):
    ann = types.SimpleNamespace(readOnlyHint=read_only) if read_only is not None else None
    return types.SimpleNamespace(name=name, description=description, annotations=ann,
                                 inputSchema={"type": "object", "properties": {}})


def _result(structured=None, is_error=False, text=""):
    content = [types.SimpleNamespace(text=text)] if text else []
    return types.SimpleNamespace(structured_content=structured, is_error=is_error, content=content)


class FakeClient:
    def __init__(self, tools, results):
        self._tools = tools
        self.results = results      # tool name -> CallToolResult or callable(arguments)
        self.calls = []

    async def list_tools(self):
        return self._tools

    async def call_tool(self, name, arguments, raise_on_error=False):
        self.calls.append((name, arguments))
        r = self.results[name]
        return r(arguments) if callable(r) else r


def _answer(content="final", usage=None):
    return {"ok": True, "reason": None, "detail": "", "result": {
        "content": content, "tool_calls": [], "finish_reason": "stop",
        "usage": usage or {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}}}


def _calls(*calls, usage=None):
    return {"ok": True, "reason": None, "detail": "", "result": {
        "content": None, "finish_reason": "tool_calls",
        "usage": usage or {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
        "tool_calls": [{"id": f"id{i}", "name": n, "arguments": a}
                       for i, (n, a) in enumerate(calls)]}}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example/v1")
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.setenv("LLM_API_KEY", LLM_KEY)
    monkeypatch.delenv("LLM_CA_BUNDLE", raising=False)


def _setup(monkeypatch, replies, client):
    """Script the model: each chat() call pops the next reply."""
    seen = []
    queue = list(replies)

    def chat(messages, tools=None, timeout=60.0, **kw):
        seen.append({"messages": json.loads(json.dumps(messages)), "tools": tools})
        return queue.pop(0)

    @contextlib.asynccontextmanager
    async def open_client(*a, **k):
        yield client

    monkeypatch.setattr(al.llm, "chat", chat)
    monkeypatch.setattr(al, "_open_client", open_client)
    return seen


def _run(**kw):
    kw.setdefault("mcp_url", URL)
    kw.setdefault("token", TOKEN)
    kw.setdefault("base_url", BASE_URL)
    return al.run_agent("question", **kw)


def _client(**results):
    tools = [_tool("load_instana_skills", read_only=True), _tool("manage_releases", read_only=False),
             _tool("manage_events", read_only=True)]
    return FakeClient(tools, results)


# ---- input validation -------------------------------------------------------------

@pytest.mark.parametrize("kw,missing", [
    ({"token": ""}, "Instana API token"),
    ({"base_url": " "}, "Instana base url"),
    ({"mcp_url": ""}, "MCP server url"),
])
def test_missing_credentials_refused(monkeypatch, kw, missing):
    seen = _setup(monkeypatch, [], _client())
    out = _run(**kw)
    assert out["reason"] == "invalid_input" and missing in out["detail"] and not seen


def test_empty_prompt_refused(monkeypatch):
    _setup(monkeypatch, [], _client())
    assert al.run_agent("  ", mcp_url=URL, token=TOKEN, base_url=BASE_URL)["reason"] == "invalid_input"


def test_missing_llm_settings_refused(monkeypatch):
    _setup(monkeypatch, [], _client())
    monkeypatch.delenv("LLM_API_KEY")
    out = _run()
    assert out["reason"] == "invalid_input" and "LLM_API_KEY" in out["detail"]


# ---- the loop -----------------------------------------------------------------------

def test_direct_answer_without_tools(monkeypatch):
    seen = _setup(monkeypatch, [_answer('{"releases": 2}')], _client())
    out = _run()
    assert out["ok"] and out["result"]["answer"] == '{"releases": 2}'
    assert out["result"]["tool_calls"] == 0 and out["result"]["steps"] == 1
    assert seen[0]["messages"][0]["role"] == "system"
    assert seen[0]["messages"][1] == {"role": "user", "content": "question"}


def test_tool_loop_returns_results_to_model(monkeypatch):
    client = _client(manage_events=_result({"results": {"success": True, "events": [1, 2]}}))
    seen = _setup(monkeypatch, [_calls(("manage_events", {"operation": "get_events"})),
                                _answer("done")], client)
    out = _run()
    assert out["ok"] and out["result"]["tool_calls"] == 1 and out["result"]["steps"] == 2
    assert client.calls == [("manage_events", {"operation": "get_events"})]
    second = seen[1]["messages"]
    assert second[-2]["role"] == "assistant" and second[-2]["tool_calls"][0]["id"] == "id0"
    assert second[-1]["role"] == "tool" and second[-1]["tool_call_id"] == "id0"
    assert '"events": [1, 2]' in second[-1]["content"]


def test_extra_content_is_sent_back_but_not_transcribed(monkeypatch, tmp_path):
    extra = {"google": {"thought_signature": "SIG-OPAQUE"}}
    first = _calls(("manage_events", {"operation": "get_events"}))
    first["result"]["tool_calls"][0]["extra_content"] = extra
    client = _client(manage_events=_result({"results": {"success": True}}))
    seen = _setup(monkeypatch, [first, _answer("done")], client)
    path = tmp_path / "t.jsonl"
    out = _run(transcript_path=str(path))
    assert out["ok"]
    assert seen[1]["messages"][-2]["tool_calls"][0]["extra_content"] == extra
    assert "SIG-OPAQUE" not in path.read_text()


def test_tools_are_converted_with_short_descriptions(monkeypatch):
    seen = _setup(monkeypatch, [_answer()], _client())
    _run()
    spec = {t["function"]["name"]: t["function"] for t in seen[0]["tools"]}
    assert set(spec) == {"load_instana_skills", "manage_releases", "manage_events"}
    assert spec["manage_events"]["description"] == "First paragraph."
    assert spec["manage_events"]["parameters"]["type"] == "object"


def test_long_description_is_clipped():
    long = "x" * 5000
    spec = al._to_openai_tools([_tool("t", description=long)])
    assert len(spec[0]["function"]["description"]) < al.MAX_DESCRIPTION_CHARS + 60


def test_skill_version_and_hash_are_recorded(monkeypatch):
    client = _client(load_instana_skills=_result({"results": {"skill": "change-timeline",
                                                              "content": SKILL_TEXT}}))
    _setup(monkeypatch, [_calls(("load_instana_skills", {"operation": "get", "name": "change-timeline"})),
                         _answer()], client)
    out = _run()
    assert out["result"]["skill"] == {"name": "change-timeline", "version": "1.1.0",
                                      "content_hash": "sha256:abc123"}


def test_no_skill_load_leaves_skill_none(monkeypatch):
    _setup(monkeypatch, [_answer()], _client())
    assert _run()["result"]["skill"] is None


def test_skill_list_does_not_count_as_load(monkeypatch):
    client = _client(load_instana_skills=_result({"results": {"skills": [{"id": "change-timeline"}]}}))
    _setup(monkeypatch, [_calls(("load_instana_skills", {"operation": "list"})), _answer()], client)
    assert _run()["result"]["skill"] is None


# ---- read-only enforcement ------------------------------------------------------

def test_write_operation_is_blocked_and_not_sent(monkeypatch):
    client = _client(manage_releases=_result({"results": {"success": True}}))
    seen = _setup(monkeypatch, [_calls(("manage_releases", {"operation": "delete_release",
                                                            "params": {"release_id": "x"}})),
                                _answer()], client)
    out = _run()
    assert client.calls == []
    assert out["ok"] and out["result"]["tool_errors"] == 1
    assert "blocked" in seen[1]["messages"][-1]["content"]


def test_read_operation_on_mixed_tool_is_allowed(monkeypatch):
    client = _client(manage_releases=_result({"results": {"success": True}}))
    _setup(monkeypatch, [_calls(("manage_releases", {"operation": "get_all_releases"})), _answer()], client)
    _run()
    assert len(client.calls) == 1


def test_unknown_tool_is_reported_to_model(monkeypatch):
    client = _client()
    seen = _setup(monkeypatch, [_calls(("nope", {})), _answer()], client)
    out = _run()
    assert client.calls == [] and out["ok"] and "unknown tool" in seen[1]["messages"][-1]["content"]


# ---- tool failures --------------------------------------------------------------

def test_failed_tool_result_is_shown_to_model_and_run_continues(monkeypatch):
    client = _client(manage_events=_result({"results": {"success": False, "error": "no such app"}}))
    seen = _setup(monkeypatch, [_calls(("manage_events", {"operation": "get_events"})), _answer()], client)
    out = _run()
    assert out["ok"] and out["result"]["tool_errors"] == 1
    assert "ERROR (tool_error): no such app" in seen[1]["messages"][-1]["content"]


def test_auth_failure_ends_the_run(monkeypatch):
    client = _client(manage_events=_result({"results": {"success": False, "error": "401 Unauthorized"}}))
    _setup(monkeypatch, [_calls(("manage_events", {"operation": "get_events"}))], client)
    out = _run()
    assert not out["ok"] and out["reason"] == "auth_failed"


def test_is_error_result_is_a_failure(monkeypatch):
    client = _client(manage_events=_result(None, is_error=True, text="boom"))
    seen = _setup(monkeypatch, [_calls(("manage_events", {"operation": "get_events"})), _answer()], client)
    out = _run()
    assert out["result"]["tool_errors"] == 1 and "ERROR" in seen[1]["messages"][-1]["content"]


# ---- limits ------------------------------------------------------------------------

def test_tool_call_limit(monkeypatch):
    client = _client(manage_events=_result({"results": {"success": True}}))
    _setup(monkeypatch, [_calls(("manage_events", {"operation": "get_events"}))] * 5, client)
    out = _run(max_tool_calls=2)
    assert not out["ok"] and out["reason"] == "limit_reached" and len(client.calls) == 2


def test_total_token_limit(monkeypatch):
    client = _client(manage_events=_result({"results": {"success": True}}))
    big = {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 400}
    _setup(monkeypatch, [_calls(("manage_events", {"operation": "get_events"}), usage=big)], client)
    out = _run(max_total_tokens=300)
    assert not out["ok"] and out["reason"] == "limit_reached" and client.calls == []


def test_context_token_limit(monkeypatch):
    big = {"prompt_tokens": 90_000, "completion_tokens": 1, "total_tokens": 90_001}
    _setup(monkeypatch, [_answer(usage=big)], _client())
    out = _run(max_context_tokens=50_000)
    assert not out["ok"] and out["reason"] == "limit_reached"


def test_timeout_when_deadline_passes(monkeypatch):
    _setup(monkeypatch, [_answer()], _client())
    out = _run(timeout=0)
    assert not out["ok"] and out["reason"] == "timeout"


def test_model_failure_is_passed_through(monkeypatch):
    fail = {"ok": False, "reason": "server_unreachable", "detail": "down", "result": None}
    _setup(monkeypatch, [fail], _client())
    out = _run()
    assert out["reason"] == "server_unreachable"


def test_empty_model_reply_is_invalid(monkeypatch):
    _setup(monkeypatch, [_answer(content="  ")], _client())
    assert _run()["reason"] == "invalid_response"


def test_mcp_connection_failure_maps_to_reason(monkeypatch):
    @contextlib.asynccontextmanager
    async def broken(*a, **k):
        raise ConnectionError("refused")
        yield  # pragma: no cover

    monkeypatch.setattr(al, "_open_client", broken)
    out = _run()
    assert not out["ok"] and out["reason"] == "server_unreachable"


# ---- secrets and transcript ---------------------------------------------------------

def test_secrets_are_redacted_everywhere(monkeypatch, tmp_path):
    client = _client(manage_events=_result({"results": {"success": True, "echo": TOKEN}}))
    _setup(monkeypatch, [_calls(("manage_events", {"operation": "get_events"})),
                         _answer(f"token is {TOKEN} and key {LLM_KEY}")], client)
    path = tmp_path / "t.json"
    out = _run(transcript_path=str(path))
    text = json.dumps(out) + path.read_text()
    assert TOKEN not in text and LLM_KEY not in text and "***" in text


def test_transcript_has_steps_and_owner_only_mode(monkeypatch, tmp_path):
    client = _client(manage_events=_result({"results": {"success": True, "n": 1}}))
    _setup(monkeypatch, [_calls(("manage_events", {"operation": "get_events"})), _answer("ok")], client)
    path = tmp_path / "t.json"
    out = _run(transcript_path=str(path))
    steps = json.loads(path.read_text())
    assert [s["type"] for s in steps] == ["start", "model", "tool", "model", "end"]
    tool = steps[2]
    assert tool["name"] == "manage_events" and tool["arguments"] == {"operation": "get_events"}
    assert tool["ok"] is True and tool["chars"] > 0
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert out["result"]["transcript_path"] == str(path)


def test_failed_run_still_writes_transcript(monkeypatch, tmp_path):
    fail = {"ok": False, "reason": "timeout", "detail": "slow", "result": None}
    _setup(monkeypatch, [fail], _client())
    path = tmp_path / "t.json"
    _run(transcript_path=str(path))
    steps = json.loads(path.read_text())
    assert steps[-1]["type"] == "end" and steps[-1]["reason"] == "timeout"


def test_long_tool_result_is_truncated_for_model(monkeypatch):
    client = _client(manage_events=_result({"results": {"success": True, "blob": "y" * 50_000}}))
    seen = _setup(monkeypatch, [_calls(("manage_events", {"operation": "get_events"})), _answer()], client)
    _run()
    content = seen[1]["messages"][-1]["content"]
    assert len(content) < al.MAX_RESULT_CHARS + 100 and "truncated" in content


def test_cli_invalid_input_exit_code(monkeypatch, capsys):
    monkeypatch.delenv("INSTANA_API_TOKEN", raising=False)
    monkeypatch.delenv("INSTANA_BASE_URL", raising=False)
    assert al.main(["--prompt", "hi"]) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "invalid_input"
