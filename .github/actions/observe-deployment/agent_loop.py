"""Our own agent loop: an OpenAI-compatible model calls Instana MCP tools (D-18, final plan).

``run_agent()`` has the same shape as ``bob_agent.run_agent()`` so the rest of the
action does not care which agent is behind it. The loop sends the conversation to
the model (``llm_client.chat``), runs the tool calls it asks for through one open
``fastmcp.Client`` connection, feeds the results back, and stops on a final answer
or when a limit is hit.

What it adds on top of ``llm_client`` and ``fastmcp.Client``:
  * refuses to start without a prompt, the MCP URL, both Instana credentials and
    the ``LLM_*`` settings,
  * read-only by name: a tool runs only if the server marks it read-only, or if its
    ``operation`` argument starts with a read prefix (``manage_releases`` also has
    ``create_release`` and ``delete_release``, and its annotation says "not read-only"),
  * limits on tool calls, tokens (cumulative and per-request context) and wall-clock time,
  * every tool result goes through ``mcp_call.classify`` (``isError``, ``success: false``,
    ``error`` key); a failed result is shown to the model so it can recover, but an
    authentication failure ends the run,
  * reads the skill ``version`` and ``content_hash`` from the ``load_instana_skills``
    result (D-21); it does not require that a skill was loaded, the caller decides,
  * writes a transcript (mode 0600) for the run trace (D-20) when asked,
  * redacts the Instana token and the LLM key from everything it returns or writes,
  * maps every failure to a reason code (same codes as ``mcp_call.py``).

Settings (environment, never argv): INSTANA_API_TOKEN, INSTANA_BASE_URL,
MCP_SERVER_URL (default http://127.0.0.1:8080/mcp), LLM_BASE_URL, LLM_MODEL,
LLM_API_KEY, LLM_CA_BUNDLE (optional).

CLI:
  python agent_loop.py --prompt "Use the change-timeline skill ..." [--transcript run.json]

Prints one JSON object: {"ok": bool, "reason": str|None, "detail": str, "result": any}.
On success ``result`` is {"answer", "duration_ms", "cost", "tool_calls", "task_id",
"over_cost_cap", "tokens", "steps", "tool_errors", "skill", "transcript_path"}
(``cost`` and ``task_id`` are None; they keep the shape of ``bob_agent``).
Exit code: 0 when ok, 1 on an operational failure, 2 on invalid input.
"""

import argparse
import asyncio
import contextlib
import json
import os
import re
import sys
import time
from typing import Any, Dict, List, Optional

import llm_client as llm
import mcp_call as mc
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

INVALID_INPUT = mc.INVALID_INPUT
TIMEOUT = mc.TIMEOUT
AUTH_FAILED = mc.AUTH_FAILED
INVALID_RESPONSE = mc.INVALID_RESPONSE
LIMIT_REACHED = "limit_reached"

DEFAULT_URL = mc.DEFAULT_URL
SKILL_TOOL = "load_instana_skills"
# An ``operation`` that starts with one of these only reads. Anything else is blocked.
READ_PREFIXES = ("get", "list", "page", "search", "find", "query")

MAX_DESCRIPTION_CHARS = 600   # full tool descriptions are about 26,000 tokens for 12 tools
MAX_RESULT_CHARS = 20000      # per tool result sent back to the model
MAX_LLM_TIMEOUT = 120.0

SYSTEM_PROMPT = (
    "You investigate Instana data using only the tools provided, and you only read data. "
    "When the task names a skill, first call load_instana_skills with operation \"get\" and "
    "that skill name, then follow the skill exactly, including any get_reference calls it "
    "asks for. Call one tool at a time when a later call depends on an earlier result. "
    "When you have the evidence, reply with the final answer in the format the task asks for."
)


def _outcome(ok: bool, reason: Optional[str], detail: str = "", result: Any = None) -> Dict[str, Any]:
    return {"ok": ok, "reason": reason, "detail": detail, "result": result}


def _redact(text: str, secrets: List[str]) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[truncated {len(text) - limit} characters]"


def _first_paragraph(text: str, limit: int) -> str:
    para = (text or "").strip().split("\n\n")[0]
    return _clip(" ".join(para.split()), limit)


def _schema(tool: Any) -> Dict[str, Any]:
    # fastmcp 4.x renamed inputSchema to input_schema (the old name warns); 3.x has only the old one.
    schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None)
    return schema or {"type": "object", "properties": {}}


def _to_openai_tools(tools: List[Any]) -> List[Dict[str, Any]]:
    """MCP tool definitions to OpenAI function definitions, descriptions shortened."""
    return [{
        "type": "function",
        "function": {
            "name": t.name,
            "description": _first_paragraph(t.description or "", MAX_DESCRIPTION_CHARS),
            "parameters": _schema(t),
        },
    } for t in tools]


def _is_read_only(tool: Any, arguments: Dict[str, Any]) -> bool:
    ann = getattr(tool, "annotations", None)
    hint = getattr(ann, "read_only_hint", None)  # fastmcp 4.x name; the camelCase one warns there
    if hint is None:
        hint = getattr(ann, "readOnlyHint", None)  # fastmcp 3.x
    if hint is True:
        return True
    operation = arguments.get("operation")
    return isinstance(operation, str) and operation.startswith(READ_PREFIXES)


def _skill_info(arguments: Dict[str, Any], structured: Any) -> Optional[Dict[str, Any]]:
    """Name, version and content_hash from a successful ``load_instana_skills get``."""
    if arguments.get("operation") != "get" or not isinstance(structured, dict):
        return None
    results = structured.get("results", structured)
    content = results.get("content") if isinstance(results, dict) else None
    if not isinstance(content, str):
        return None
    head = content.split("\n---", 1)[0]

    def field(name: str) -> Optional[str]:
        m = re.search(rf"^{name}:\s*(\S.*)$", head, re.MULTILINE)
        return m.group(1).strip() if m else None

    return {"name": arguments.get("name"), "version": field("version"),
            "content_hash": field("content_hash")}


def _result_text(r: Any) -> Any:
    """(structured, text) of a CallToolResult."""
    structured = r.structured_content
    if structured is not None:
        return structured, json.dumps(structured, default=str)
    text = "\n".join(getattr(b, "text", "") for b in (r.content or []))
    return None, text


@contextlib.asynccontextmanager
async def _open_client(url: str, token: str, base_url: str, timeout: float):
    transport = StreamableHttpTransport(
        url, headers={"instana-api-token": token, "instana-base-url": base_url})
    async with Client(transport, timeout=timeout) as client:
        yield client


async def _run_tool(client: Any, by_name: Dict[str, Any], name: str,
                    arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Run one tool call. Returns {"text", "ok", "reason", "skill"} (never raises for tool errors)."""
    tool = by_name.get(name)
    if tool is None:
        return {"text": f"ERROR: unknown tool '{name}'. Available: {sorted(by_name)}",
                "ok": False, "reason": "blocked", "skill": None}
    if not _is_read_only(tool, arguments):
        return {"text": f"ERROR: blocked. Only read operations are allowed (operation must start "
                        f"with one of {list(READ_PREFIXES)}).",
                "ok": False, "reason": "blocked", "skill": None}
    r = await client.call_tool(name, arguments, raise_on_error=False)
    structured, text = _result_text(r)
    verdict = mc.classify(structured, bool(r.is_error))
    if not verdict["ok"]:
        return {"text": f"ERROR ({verdict['reason']}): {verdict['detail']}",
                "ok": False, "reason": verdict["reason"], "skill": None}
    skill = _skill_info(arguments, structured) if name == SKILL_TOOL else None
    return {"text": text, "ok": True, "reason": None, "skill": skill}


async def _loop(prompt: str, url: str, token: str, base_url: str, deadline: float,
                limits: Dict[str, Any], transcript: List[Dict[str, Any]],
                started: float) -> Dict[str, Any]:
    def now() -> float:
        return round(time.monotonic() - started, 2)

    async with _open_client(url, token, base_url, 60.0) as client:
        tools = await client.list_tools()
        by_name = {t.name: t for t in tools}
        specs = _to_openai_tools(tools)
        messages: List[Dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT},
                                          {"role": "user", "content": prompt}]
        transcript.append({"t": now(), "type": "start", "tools": sorted(by_name), "prompt": prompt})
        tokens = steps = tool_calls = tool_errors = 0
        skill: Optional[Dict[str, Any]] = None

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _outcome(False, TIMEOUT, "agent did not finish in time")
            reply = await asyncio.to_thread(
                llm.chat, messages, specs, max(1.0, min(MAX_LLM_TIMEOUT, remaining)))
            if not reply["ok"]:
                return reply
            msg = reply["result"]
            steps += 1
            usage = msg.get("usage") or {}
            tokens += usage.get("total_tokens") or (
                (usage.get("prompt_tokens") or 0) + (usage.get("completion_tokens") or 0))
            transcript.append({"t": now(), "type": "model", "content": msg["content"],
                               "tool_calls": [{k: v for k, v in c.items() if k != "extra_content"}
                                              for c in msg["tool_calls"]],
                               "usage": usage})
            if tokens > limits["max_total_tokens"] or (
                    usage.get("prompt_tokens") or 0) > limits["max_context_tokens"]:
                return _outcome(False, LIMIT_REACHED, f"token limit reached ({tokens} tokens used)")

            if not msg["tool_calls"]:
                answer = (msg["content"] or "").strip()
                if not answer:
                    return _outcome(False, INVALID_RESPONSE,
                                    "model returned neither tool calls nor an answer")
                return _outcome(True, None, "", {
                    "answer": answer, "duration_ms": int((time.monotonic() - started) * 1000),
                    "cost": None, "tool_calls": tool_calls, "task_id": None,
                    "over_cost_cap": False, "tokens": tokens, "steps": steps,
                    "tool_errors": tool_errors, "skill": skill})

            messages.append({"role": "assistant", "content": msg["content"], "tool_calls": [
                {"id": c["id"] or f"call_{i}", "type": "function",
                 "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])},
                 **({"extra_content": c["extra_content"]} if c.get("extra_content") else {})}
                for i, c in enumerate(msg["tool_calls"])]})

            for i, call in enumerate(msg["tool_calls"]):
                if tool_calls >= limits["max_tool_calls"]:
                    return _outcome(False, LIMIT_REACHED,
                                    f"tool call limit reached ({tool_calls} calls)")
                tool_calls += 1
                t0 = time.monotonic()
                out = await _run_tool(client, by_name, call["name"], call["arguments"])
                if out["reason"] == AUTH_FAILED:
                    transcript.append({"t": now(), "type": "tool", "name": call["name"],
                                       "arguments": call["arguments"], "ok": False,
                                       "result": out["text"]})
                    return _outcome(False, AUTH_FAILED, out["text"][:500])
                if not out["ok"]:
                    tool_errors += 1
                if out["skill"]:
                    skill = out["skill"]
                text = _clip(out["text"], MAX_RESULT_CHARS)
                transcript.append({"t": now(), "type": "tool", "name": call["name"],
                                   "arguments": call["arguments"], "ok": out["ok"],
                                   "reason": out["reason"], "seconds": round(time.monotonic() - t0, 2),
                                   "chars": len(out["text"]), "result": text})
                messages.append({"role": "tool", "tool_call_id": call["id"] or f"call_{i}",
                                 "content": text})


def _write_transcript(path: str, transcript: List[Dict[str, Any]], secrets: List[str]) -> None:
    """Transcripts hold tenant data: owner-only file, secrets removed."""
    body = _redact(json.dumps(transcript, default=str, indent=1), secrets)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(body)


def run_agent(prompt: str, *, timeout: float = 180.0, max_tool_calls: int = 15,
              max_total_tokens: int = 300_000, max_context_tokens: int = 100_000,
              transcript_path: Optional[str] = None, mcp_url: Optional[str] = None,
              token: Optional[str] = None, base_url: Optional[str] = None) -> Dict[str, Any]:
    """One agent task. Settings default to the environment variables listed above."""
    mcp_url = os.environ.get("MCP_SERVER_URL", DEFAULT_URL) if mcp_url is None else mcp_url
    token = os.environ.get("INSTANA_API_TOKEN", "") if token is None else token
    base_url = os.environ.get("INSTANA_BASE_URL", "") if base_url is None else base_url
    llm_key = os.environ.get("LLM_API_KEY", "")

    if not (prompt or "").strip():
        return _outcome(False, INVALID_INPUT, "missing: prompt")
    bad = mc._validate(mcp_url, token, base_url) or llm._validate(
        os.environ.get("LLM_BASE_URL", ""), os.environ.get("LLM_MODEL", ""), llm_key,
        os.environ.get("LLM_CA_BUNDLE", ""))
    if bad:
        return bad

    secrets = [token, llm_key]
    limits = {"max_tool_calls": max_tool_calls, "max_total_tokens": max_total_tokens,
              "max_context_tokens": max_context_tokens}
    transcript: List[Dict[str, Any]] = []
    started = time.monotonic()
    try:
        out = asyncio.run(asyncio.wait_for(
            _loop(prompt, mcp_url, token, base_url, started + timeout, limits, transcript, started),
            timeout + 5))
    except Exception as exc:  # - every failure must become a reason code
        out = mc._map_exception(exc)

    if out["ok"]:
        out["result"]["answer"] = _redact(out["result"]["answer"], secrets)
        out["result"]["transcript_path"] = transcript_path
    out["detail"] = _redact(out["detail"], secrets)[:500]
    transcript.append({"t": round(time.monotonic() - started, 2), "type": "end",
                       "ok": out["ok"], "reason": out["reason"], "detail": out["detail"]})
    if transcript_path:
        _write_transcript(transcript_path, transcript, secrets)
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--prompt", required=True)
    p.add_argument("--timeout", type=float, default=180.0)
    p.add_argument("--max-tool-calls", type=int, default=15)
    p.add_argument("--max-tokens", type=int, default=300_000)
    p.add_argument("--transcript", help="write the full run transcript (tenant data!) to this file")
    a = p.parse_args(argv)

    out = run_agent(a.prompt, timeout=a.timeout, max_tool_calls=a.max_tool_calls,
                    max_total_tokens=a.max_tokens, transcript_path=a.transcript)
    print(json.dumps(out, default=str))
    if out["ok"]:
        return 0
    return 2 if out["reason"] == INVALID_INPUT else 1


if __name__ == "__main__":
    sys.exit(main())
