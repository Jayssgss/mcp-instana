"""Observe a deployment: the action's driver (Stage 3).

One run, in order (architecture doc, section 7):
  1. validate inputs (missing input or empty credentials end the job, exit 2),
  2. wait ``--wait-seconds``,
  3. look the release up through the fixed-call client (``mcp_call``) and pin the window
     (2 h before to 30 min after the release start),
  4. run the agent (``agent_loop.run_agent``) with the change-timeline skill,
  5. parse the final JSON line, compute the verdict in code (``evaluate``),
  6. build the brief (``format_brief``), deliver it (``deliver_github``),
  7. write ``health-status``, ``reason``, ``brief-path`` to $GITHUB_OUTPUT.

Every operational failure becomes verdict ``unknown`` plus a reason code and still gets a
brief; the job passes. Only invalid input, or a ``--fail-on`` match, fails the job.

Settings (environment): INSTANA_API_TOKEN, INSTANA_BASE_URL, MCP_SERVER_URL, LLM_*,
GITHUB_* (for delivery). Quotes and whitespace around the Instana values are stripped,
because a secret pasted with the quotes from a .env file fails in a hard-to-see way.

CLI:
  python observe.py --service "Instana sample k8s demo" --release k8s-demo/release-now
      [--scope-type application] [--wait-seconds 0] [--fail-on never|degraded|critical]
      [--brief-path observe-brief.md] [--pr-number N] [--transcript run.json] [--agent loop|bob]

``--agent bob`` runs the temporary Bob Shell stand-in (D-17) for comparison; the default is
our own loop. Exit code: 0 done, 1 ``--fail-on`` matched, 2 invalid input.
"""

import argparse
import asyncio
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import deliver_github
import evaluate
import format_brief
import mcp_call as mc

PRE_WINDOW_MS = 2 * 60 * 60 * 1000
POST_WINDOW_MS = 30 * 60 * 1000
ENTITY_NOT_FOUND = "entity_not_found"
INVALID_RESPONSE = mc.INVALID_RESPONSE
COUNT_KEYS = ("releases", "change_events", "incidents", "k8s_events")
FAIL_ON_LEVELS = {"never": (), "critical": ("critical",), "degraded": ("degraded", "critical")}

PROMPT = (
    'Use the change-timeline skill for the {scope} "{name}". The change is the release "{release}", '
    "which started at {start_utc}. Use exactly this absolute window: from {from_utc} to {to_utc} "
    "(epoch ms {from_ms} to {to_ms}). Do not use a relative window and do not shift it. "
    "After the timeline, end your reply with exactly one line of JSON and nothing after it: "
    '{{"releases": N, "change_events": N, "incidents": N, "k8s_events": N}}, '
    "where N are the counts kept in the timeline."
)


def _clean(value: Optional[str]) -> str:
    """Strip whitespace and one pair of surrounding quotes."""
    value = (value or "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    return value


def _utc(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def find_release(releases: List[Dict[str, Any]], name: str) -> Optional[Dict[str, Any]]:
    """The newest release whose name equals ``name`` (case-insensitive), or None. No guessing."""
    exact = [r for r in releases if str(r.get("name", "")).lower() == name.lower()
             and isinstance(r.get("start"), (int, float))]
    return max(exact, key=lambda r: r["start"]) if exact else None


def lookup_release(url: str, token: str, base_url: str, name: str,
                   lookback_days: Optional[int] = None) -> Dict[str, Any]:
    """Fixed call: ``manage_releases get_all_releases`` filtered by name. Returns the mc outcome
    with ``result`` = the release dict."""
    params: Dict[str, Any] = {"name_filter": name}
    if lookback_days:
        params["from_time"] = int(time.time() * 1000) - lookback_days * 86_400_000
    out = asyncio.run(mc.call_tool(url, token, base_url, "manage_releases",
                                   {"operation": "get_all_releases", "params": params}))
    if not out["ok"]:
        return out
    results = out["result"].get("results") if isinstance(out["result"], dict) else None
    releases = results.get("releases") if isinstance(results, dict) else None
    if not isinstance(releases, list):
        return mc._outcome(False, INVALID_RESPONSE, "release lookup returned no release list")
    release = find_release(releases, name)
    if release is None:
        return mc._outcome(False, ENTITY_NOT_FOUND, f"no release named {name!r} found")
    return mc._outcome(True, None, "", release)


def parse_counts(answer: str) -> Optional[Dict[str, int]]:
    """The last JSON object in the answer that carries the four counts, or None."""
    for line in reversed((answer or "").splitlines()):
        m = re.search(r"\{[^{}]*\"releases\"[^{}]*\}", line)
        if not m:
            continue
        try:
            data = json.loads(m.group(0))
            if all(k in data for k in COUNT_KEYS):
                return {k: int(data[k]) for k in COUNT_KEYS}
        except (ValueError, TypeError):
            return None
    return None


def run_agent(kind: str, prompt: str, transcript: Optional[str], timeout: float) -> Dict[str, Any]:
    if kind == "bob":
        import bob_agent
        return bob_agent.run_agent(prompt, timeout=timeout)
    import agent_loop
    return agent_loop.run_agent(prompt, timeout=timeout, transcript_path=transcript)


def observe(a: argparse.Namespace, token: str, base_url: str, url: str) -> Dict[str, Any]:
    """Steps 2-5. Returns the brief inputs plus ``verdict``, ``reason`` and ``explanation``."""
    ctx: Dict[str, Any] = {"counts": None, "window": {}, "skill": {}, "stats": {}}

    def unknown(reason: str, detail: str) -> Dict[str, Any]:
        short = " ".join(detail.split("<", 1)[0].split())[:200]  # drop HTML bodies, keep one line
        _, explanation = evaluate.evaluate_counts(None, f"{short} (reason: {reason})")
        return {**ctx, "verdict": evaluate.UNKNOWN, "reason": reason, "explanation": explanation}

    if a.wait_seconds > 0:
        time.sleep(a.wait_seconds)

    found = lookup_release(url, token, base_url, a.release, a.lookback_days)
    if not found["ok"]:
        return unknown(found["reason"], found["detail"])
    start = int(found["result"]["start"])
    from_ms, to_ms = start - PRE_WINDOW_MS, start + POST_WINDOW_MS
    ctx["window"] = {"start_utc": _utc(from_ms), "end_utc": _utc(to_ms),
                     "description": "2 hours before to 30 minutes after the release start"}

    prompt = PROMPT.format(scope=a.scope_type, name=a.service, release=a.release,
                           start_utc=_utc(start), from_utc=_utc(from_ms), to_utc=_utc(to_ms),
                           from_ms=from_ms, to_ms=to_ms)
    agent = run_agent(a.agent, prompt, a.transcript, a.agent_timeout)
    if not agent["ok"]:
        return unknown(agent["reason"] or INVALID_RESPONSE, agent["detail"])

    result = agent["result"]
    ctx["stats"] = {"duration_ms": result.get("duration_ms"), "tool_calls": result.get("tool_calls"),
                    "tokens": result.get("tokens")}
    ctx["skill"] = result.get("skill") or {}
    if a.agent == "loop" and not result.get("skill"):  # D-21
        return unknown(INVALID_RESPONSE, "the agent never loaded the skill")
    counts = parse_counts(result.get("answer", ""))
    if counts is None:
        return unknown(INVALID_RESPONSE, "the answer has no JSON line with the four counts")

    ctx["counts"] = counts
    verdict, explanation = evaluate.evaluate_counts(counts)
    # With valid counts, evaluate returns "unknown" only when no release was counted in the window.
    reason = ENTITY_NOT_FOUND if verdict == evaluate.UNKNOWN else None
    return {**ctx, "verdict": verdict, "reason": reason, "explanation": explanation}


def write_outputs(path: Optional[str], values: Dict[str, str]) -> None:
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        for key, value in values.items():
            fh.write(f"{key}={' '.join(str(value).split())}\n")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--service", default="")
    p.add_argument("--release", default="")
    p.add_argument("--scope-type", choices=("service", "application"), default="service")
    p.add_argument("--wait-seconds", type=float, default=0.0)
    p.add_argument("--lookback-days", type=int, help="only search releases newer than this")
    p.add_argument("--fail-on", choices=tuple(FAIL_ON_LEVELS), default="never")
    p.add_argument("--brief-path", default="observe-brief.md")
    p.add_argument("--pr-number", type=int)
    p.add_argument("--transcript")
    p.add_argument("--agent", choices=("loop", "bob"), default="loop")
    p.add_argument("--agent-timeout", type=float, default=180.0)
    a = p.parse_args(argv)

    a.service, a.release = a.service.strip(), a.release.strip()
    token = _clean(os.environ.get("INSTANA_API_TOKEN"))
    base_url = _clean(os.environ.get("INSTANA_BASE_URL"))
    url = _clean(os.environ.get("MCP_SERVER_URL")) or mc.DEFAULT_URL
    missing = [n for n, v in (("--service", a.service), ("--release", a.release),
                              ("INSTANA_API_TOKEN", token), ("INSTANA_BASE_URL", base_url)) if not v]
    if missing:
        print(f"::error::invalid_input: missing {', '.join(missing)}", file=sys.stderr)
        return 2
    os.environ["INSTANA_API_TOKEN"], os.environ["INSTANA_BASE_URL"] = token, base_url
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::add-mask::{token}")

    out = observe(a, token, base_url, url)
    verdict, reason = out["verdict"], out["reason"]
    markdown = format_brief.format_markdown(
        a.service, a.release, verdict, out["explanation"], counts=out["counts"],
        window_info=out["window"], skill_info=out["skill"], agent_stats=out["stats"])
    with open(a.brief_path, "w", encoding="utf-8") as fh:
        fh.write(markdown + "\n")
    delivery = deliver_github.deliver(markdown, pr_number=a.pr_number)

    write_outputs(os.environ.get("GITHUB_OUTPUT"), {
        "health-status": verdict, "reason": reason or "", "brief-path": a.brief_path})
    print(json.dumps({"health-status": verdict, "reason": reason, "explanation": out["explanation"],
                      "brief-path": a.brief_path, "delivery": delivery}))
    return 1 if verdict in FAIL_ON_LEVELS[a.fail_on] else 0


if __name__ == "__main__":
    sys.exit(main())
