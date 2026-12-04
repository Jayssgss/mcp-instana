"""Unit tests for .github/actions/observe-deployment/observe.py.

The MCP call (``mc.call_tool``), the agent (``run_agent``) and GitHub delivery are replaced by
fakes, so no network, server, model or token is used. The product path never uses a fake
(D-13); these tests only check the driver logic.
"""

import argparse
import importlib.util
import json
import pathlib
import sys

import pytest

_DIR = (pathlib.Path(__file__).resolve().parents[2] / ".github" / "actions" / "observe-deployment")
sys.path.insert(0, str(_DIR))
_spec = importlib.util.spec_from_file_location("observe", _DIR / "observe.py")
ob = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ob)

TOKEN = "instana-token-SECRET-123456"
BASE_URL = "https://tenant.example.instana.io"
START_MS = 1_794_000_000_000
GOOD_JSON = '{"releases": 2, "change_events": 0, "incidents": 0, "k8s_events": 0}'
SKILL = {"name": "change-timeline", "version": "1.1.0", "content_hash": "sha256:abc"}


def _release(name="rel", start=START_MS, **kw):
    return {"id": "r1", "name": name, "start": start, **kw}


def _agent_ok(answer=None, skill=SKILL, **kw):
    result = {"answer": GOOD_JSON if answer is None else answer, "duration_ms": 14400,
              "tool_calls": 8, "tokens": 1000, "skill": skill}
    result.update(kw)
    return mc_outcome(True, None, "", result)


def mc_outcome(ok, reason, detail="", result=None):
    return {"ok": ok, "reason": reason, "detail": detail, "result": result}


def _args(**kw):
    base = {"service": "svc", "release": "rel", "scope_type": "service", "wait_seconds": 0.0,
            "lookback_days": None, "fail_on": "never", "brief_path": "brief.md",
            "pr_number": None, "transcript": None, "agent": "loop", "agent_timeout": 180.0}
    base.update(kw)
    return argparse.Namespace(**base)


# ---- small helpers -----------------------------------------------------------------

@pytest.mark.parametrize("raw,clean", [
    ('"abc"', "abc"), ("'abc'", "abc"), ('  "abc"  ', "abc"), ("abc", "abc"), ("  abc \n", "abc"),
    ('" abc "', "abc"), ('"abc', '"abc'), ('"', '"'), ("", ""), (None, "")])
def test_clean_strips_whitespace_and_one_pair_of_quotes(raw, clean):
    assert ob._clean(raw) == clean


def test_utc_format():
    assert ob._utc(0) == "1970-01-01 00:00 UTC"


def test_find_release_picks_the_newest_exact_match():
    rels = [_release(start=100), _release(start=300), _release(start=200),
            _release(name="other", start=900), _release(name="rel-2", start=999)]
    assert ob.find_release(rels, "rel")["start"] == 300


def test_find_release_is_case_insensitive_and_skips_bad_entries():
    rels = [{"name": "REL", "start": "soon"}, {"name": "Rel", "start": 5}, {"start": 7}]
    assert ob.find_release(rels, "rel")["start"] == 5


def test_find_release_none_when_missing():
    assert ob.find_release([], "rel") is None
    assert ob.find_release([_release(name="x")], "rel") is None


# ---- parse_counts ------------------------------------------------------------------

def test_parse_counts_reads_the_last_json_line():
    answer = "timeline...\n" + '{"releases": 1, "change_events": 9, "incidents": 9, "k8s_events": 9}' \
             + "\n" + GOOD_JSON
    assert ob.parse_counts(answer) == {"releases": 2, "change_events": 0, "incidents": 0,
                                       "k8s_events": 0}


def test_parse_counts_finds_json_inside_a_line():
    assert ob.parse_counts(f"Result: {GOOD_JSON} done")["releases"] == 2


@pytest.mark.parametrize("answer", [
    "", None, "no json here", '{"releases": 2}',
    '{"releases": 2, "change_events": "x", "incidents": 0, "k8s_events": 0}',
    '{"releases": 2, "change_events": null, "incidents": 0, "k8s_events": 0}'])
def test_parse_counts_none_when_unusable(answer):
    assert ob.parse_counts(answer) is None


# ---- lookup_release ----------------------------------------------------------------

def _patch_call_tool(monkeypatch, outcome):
    seen = {}

    async def call_tool(url, token, base_url, name, arguments, **kw):
        seen.update(url=url, token=token, base_url=base_url, name=name, arguments=arguments)
        return outcome

    monkeypatch.setattr(ob.mc, "call_tool", call_tool)
    return seen


def test_lookup_release_sends_a_fixed_read_only_call(monkeypatch):
    seen = _patch_call_tool(monkeypatch, mc_outcome(True, None, "", {
        "results": {"releases": [_release(start=5), _release(start=9)]}}))
    out = ob.lookup_release("http://x/mcp", TOKEN, BASE_URL, "rel")
    assert out["ok"] and out["result"]["start"] == 9
    assert seen["name"] == "manage_releases"
    assert seen["arguments"] == {"operation": "get_all_releases", "params": {"name_filter": "rel"}}


def test_lookup_release_lookback_adds_from_time(monkeypatch):
    seen = _patch_call_tool(monkeypatch, mc_outcome(True, None, "", {"results": {"releases": []}}))
    ob.lookup_release("u", TOKEN, BASE_URL, "rel", lookback_days=2)
    assert seen["arguments"]["params"]["from_time"] > 0


def test_lookup_release_passes_a_failed_call_through(monkeypatch):
    _patch_call_tool(monkeypatch, mc_outcome(False, "auth_failed", "bad token"))
    out = ob.lookup_release("u", TOKEN, BASE_URL, "rel")
    assert not out["ok"] and out["reason"] == "auth_failed"


def test_lookup_release_not_found(monkeypatch):
    _patch_call_tool(monkeypatch, mc_outcome(True, None, "", {"results": {"releases": [
        _release(name="other")]}}))
    out = ob.lookup_release("u", TOKEN, BASE_URL, "rel")
    assert not out["ok"] and out["reason"] == ob.ENTITY_NOT_FOUND and "'rel'" in out["detail"]


@pytest.mark.parametrize("result", [{}, {"results": None}, {"results": {"releases": "x"}}, "text"])
def test_lookup_release_unexpected_shape_is_invalid_response(monkeypatch, result):
    _patch_call_tool(monkeypatch, mc_outcome(True, None, "", result))
    assert ob.lookup_release("u", TOKEN, BASE_URL, "rel")["reason"] == ob.INVALID_RESPONSE


# ---- observe() ---------------------------------------------------------------------

@pytest.fixture
def world(monkeypatch):
    """Script the release lookup and the agent; record what they were given."""
    w = argparse.Namespace(release_outcome=mc_outcome(True, None, "", _release()),
                           agent_outcome=_agent_ok(), prompts=[], agent_kinds=[], slept=[])
    monkeypatch.setattr(ob, "lookup_release", lambda *a, **k: w.release_outcome)

    def run_agent(kind, prompt, transcript, timeout):
        w.prompts.append(prompt)
        w.agent_kinds.append(kind)
        return w.agent_outcome

    monkeypatch.setattr(ob, "run_agent", run_agent)
    monkeypatch.setattr(ob.time, "sleep", lambda s: w.slept.append(s))
    return w


def _observe(**kw):
    return ob.observe(_args(**kw), TOKEN, BASE_URL, "http://x/mcp")


def test_healthy_happy_path(world):
    out = _observe()
    assert out["verdict"] == "healthy" and out["reason"] is None
    assert out["counts"] == {"releases": 2, "change_events": 0, "incidents": 0, "k8s_events": 0}
    assert out["skill"] == SKILL
    assert out["stats"] == {"duration_ms": 14400, "tool_calls": 8, "tokens": 1000}


def test_window_is_pinned_around_the_release_start(world):
    out = _observe()
    assert out["window"]["start_utc"] == ob._utc(START_MS - ob.PRE_WINDOW_MS)
    assert out["window"]["end_utc"] == ob._utc(START_MS + ob.POST_WINDOW_MS)
    prompt = world.prompts[0]
    assert f"epoch ms {START_MS - ob.PRE_WINDOW_MS} to {START_MS + ob.POST_WINDOW_MS}" in prompt
    assert 'the service "svc"' in prompt and 'release "rel"' in prompt


def test_scope_type_goes_into_the_prompt(world):
    _observe(scope_type="application")
    assert 'the application "svc"' in world.prompts[0]


def test_degraded_and_critical_come_from_the_counts(world):
    world.agent_outcome = _agent_ok('{"releases": 2, "change_events": 3, "incidents": 0, "k8s_events": 0}')
    assert _observe()["verdict"] == "degraded"
    world.agent_outcome = _agent_ok('{"releases": 2, "change_events": 0, "incidents": 1, "k8s_events": 0}')
    assert _observe()["verdict"] == "critical"


def test_zero_releases_in_the_answer_is_unknown_entity_not_found(world):
    world.agent_outcome = _agent_ok('{"releases": 0, "change_events": 0, "incidents": 0, "k8s_events": 0}')
    out = _observe()
    assert out["verdict"] == "unknown" and out["reason"] == ob.ENTITY_NOT_FOUND


def test_release_not_found_stops_before_the_agent(world):
    world.release_outcome = mc_outcome(False, ob.ENTITY_NOT_FOUND, "no release named 'rel' found")
    out = _observe()
    assert out["verdict"] == "unknown" and out["reason"] == ob.ENTITY_NOT_FOUND
    assert world.prompts == [] and out["counts"] is None and out["window"] == {}


def test_agent_failure_is_unknown_with_its_reason(world):
    world.agent_outcome = mc_outcome(False, "timeout", "agent timed out")
    out = _observe()
    assert out["verdict"] == "unknown" and out["reason"] == "timeout"
    assert "agent timed out (reason: timeout)" in out["explanation"]
    assert out["window"]  # the window was known before the agent ran


def test_agent_failure_without_a_reason_is_invalid_response(world):
    world.agent_outcome = mc_outcome(False, None, "weird")
    assert _observe()["reason"] == ob.INVALID_RESPONSE


def test_unparseable_answer_is_invalid_response(world):
    world.agent_outcome = _agent_ok("I think it is fine.")
    out = _observe()
    assert out["verdict"] == "unknown" and out["reason"] == ob.INVALID_RESPONSE
    assert out["counts"] is None


def test_loop_agent_must_have_loaded_the_skill(world):
    world.agent_outcome = _agent_ok(skill=None)
    out = _observe()
    assert out["verdict"] == "unknown" and out["reason"] == ob.INVALID_RESPONSE
    assert "never loaded the skill" in out["explanation"]


def test_bob_agent_is_not_checked_for_the_skill(world):
    world.agent_outcome = _agent_ok(skill=None)
    out = _observe(agent="bob")
    assert out["verdict"] == "healthy" and world.agent_kinds == ["bob"]


def test_wait_seconds_sleeps_first(world):
    _observe(wait_seconds=30.0)
    assert world.slept == [30.0]
    world.slept.clear()
    _observe()
    assert world.slept == []


def test_error_text_is_one_line_without_html(world):
    world.agent_outcome = mc_outcome(False, "server_unreachable",
                                     "HTTP 502\n  Bad   gateway <html><body>secret page</body></html>")
    explanation = _observe()["explanation"]
    assert "<" not in explanation and "\n" not in explanation and "secret page" not in explanation
    assert "HTTP 502 Bad gateway (reason: server_unreachable)" in explanation


# ---- write_outputs -----------------------------------------------------------------

def test_write_outputs_appends_key_value_lines(tmp_path):
    path = tmp_path / "out"
    path.write_text("old=1\n")
    ob.write_outputs(str(path), {"health-status": "healthy", "reason": "a\nb  c", "brief-path": "x.md"})
    assert path.read_text() == "old=1\nhealth-status=healthy\nreason=a b c\nbrief-path=x.md\n"


def test_write_outputs_without_a_path_does_nothing():
    ob.write_outputs(None, {"a": "b"})
    ob.write_outputs("", {"a": "b"})


# ---- main() ------------------------------------------------------------------------

@pytest.fixture
def cli(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for var in ("INSTANA_API_TOKEN", "INSTANA_BASE_URL", "MCP_SERVER_URL", "GITHUB_ACTIONS",
                "GITHUB_OUTPUT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("INSTANA_API_TOKEN", TOKEN)
    monkeypatch.setenv("INSTANA_BASE_URL", BASE_URL)
    state = argparse.Namespace(observed=None, delivered=[], out={
        "verdict": "healthy", "reason": None, "explanation": "Clean deployment",
        "counts": {"releases": 2, "change_events": 0, "incidents": 0, "k8s_events": 0},
        "window": {"start_utc": "a", "end_utc": "b"}, "skill": SKILL, "stats": {}})

    def observe(a, token, base_url, url):
        state.observed = (a, token, base_url, url)
        return state.out

    monkeypatch.setattr(ob, "observe", observe)
    monkeypatch.setattr(ob.deliver_github, "deliver",
                        lambda md, **kw: state.delivered.append((md, kw)) or {"comment": "skipped"})
    return state


@pytest.mark.parametrize("argv,missing", [
    ([], "--service, --release"), (["--service", "s"], "--release"),
    (["--release", "r"], "--service"), (["--service", "  ", "--release", "r"], "--service")])
def test_missing_arguments_exit_2(cli, capsys, argv, missing):
    assert ob.main(argv) == 2
    assert f"invalid_input: missing {missing}" in capsys.readouterr().err
    assert cli.observed is None


@pytest.mark.parametrize("var", ["INSTANA_API_TOKEN", "INSTANA_BASE_URL"])
def test_missing_credentials_exit_2(cli, monkeypatch, capsys, var):
    monkeypatch.setenv(var, '  ""  ')
    assert ob.main(["--service", "s", "--release", "r"]) == 2
    assert var in capsys.readouterr().err
    assert cli.observed is None


def test_main_cleans_credentials_and_writes_everything(cli, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("INSTANA_API_TOKEN", f'"{TOKEN}"')
    monkeypatch.setenv("INSTANA_BASE_URL", f"'{BASE_URL}'")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "gh_out"))
    rc = ob.main(["--service", " svc ", "--release", "rel", "--brief-path", "my.md",
                  "--pr-number", "12"])
    assert rc == 0
    a, token, base_url, url = cli.observed
    assert (a.service, token, base_url, url) == ("svc", TOKEN, BASE_URL, ob.mc.DEFAULT_URL)
    assert ob.os.environ["INSTANA_API_TOKEN"] == TOKEN
    brief = (tmp_path / "my.md").read_text()
    assert brief.startswith(ob.format_brief.PR_COMMENT_MARKER) and "`HEALTHY`" in brief
    assert cli.delivered[0][0] + "\n" == brief and cli.delivered[0][1] == {"pr_number": 12}
    assert (tmp_path / "gh_out").read_text() == (
        "health-status=healthy\nreason=\nbrief-path=my.md\n")
    printed = json.loads(capsys.readouterr().out)
    assert printed["health-status"] == "healthy" and printed["delivery"] == {"comment": "skipped"}


def test_mcp_server_url_comes_from_the_environment(cli, monkeypatch):
    monkeypatch.setenv("MCP_SERVER_URL", ' "https://mcp.example/mcp" ')
    ob.main(["--service", "s", "--release", "r"])
    assert cli.observed[3] == "https://mcp.example/mcp"


def test_token_is_masked_on_github_actions_only(cli, monkeypatch, capsys):
    ob.main(["--service", "s", "--release", "r"])
    assert "::add-mask::" not in capsys.readouterr().out
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    ob.main(["--service", "s", "--release", "r"])
    assert f"::add-mask::{TOKEN}" in capsys.readouterr().out


@pytest.mark.parametrize("fail_on,verdict,rc", [
    ("never", "critical", 0), ("never", "unknown", 0),
    ("critical", "critical", 1), ("critical", "degraded", 0), ("critical", "healthy", 0),
    ("degraded", "degraded", 1), ("degraded", "critical", 1), ("degraded", "healthy", 0),
    ("degraded", "unknown", 0), ("critical", "unknown", 0)])
def test_fail_on_decides_the_exit_code(cli, fail_on, verdict, rc):
    cli.out["verdict"] = verdict
    assert ob.main(["--service", "s", "--release", "r", "--fail-on", fail_on]) == rc


def test_unknown_still_writes_a_brief_and_outputs(cli, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "gh_out"))
    cli.out.update(verdict="unknown", reason="timeout", explanation="agent timed out (reason: timeout)",
                   counts=None)
    assert ob.main(["--service", "s", "--release", "r"]) == 0
    assert "`UNKNOWN`" in (tmp_path / "observe-brief.md").read_text()
    assert "reason=timeout" in (tmp_path / "gh_out").read_text()


def test_secrets_never_reach_the_brief_or_the_output(cli, tmp_path, capsys):
    ob.main(["--service", "s", "--release", "r"])
    text = (tmp_path / "observe-brief.md").read_text() + capsys.readouterr().out
    assert TOKEN not in text and BASE_URL not in text
