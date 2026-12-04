"""Unit tests for .github/actions/observe-deployment/format_brief.py.

Pure function tests: no network, no files.
"""

import importlib.util
import json
import pathlib

import pytest

_DIR = (pathlib.Path(__file__).resolve().parents[2] / ".github" / "actions" / "observe-deployment")
_spec = importlib.util.spec_from_file_location("format_brief", _DIR / "format_brief.py")
fb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fb)

COUNTS = {"releases": 2, "change_events": 3, "incidents": 1, "k8s_events": 4}


def _md(**kw):
    args = {"service_name": "svc", "release_name": "rel-1", "verdict": "healthy",
            "explanation": "all good"}
    args.update(kw)
    return fb.format_markdown(**args)


def test_starts_with_sticky_marker():
    assert _md().splitlines()[0] == fb.PR_COMMENT_MARKER


def test_marker_appears_once():
    assert _md().count(fb.PR_COMMENT_MARKER) == 1


def test_banner_service_release_and_assessment():
    md = _md(verdict="critical", explanation="1 incident(s) detected")
    assert "`CRITICAL`" in md and "[CRITICAL]" in md
    assert "**Service:** `svc` | **Release:** `rel-1`" in md
    assert "**Assessment:** 1 incident(s) detected" in md


@pytest.mark.parametrize("verdict", ["healthy", "degraded", "critical", "unknown"])
def test_each_verdict_has_its_icon(verdict):
    assert fb.VERDICT_ICONS[verdict] in _md(verdict=verdict)


def test_verdict_is_case_insensitive_and_unknown_value_falls_back():
    assert "[DEGRADED]" in _md(verdict="DEGRADED")
    assert "[UNKNOWN]" in _md(verdict="weird")


def test_counts_table_shows_numbers():
    md = _md(counts=COUNTS)
    assert "| **Active Incidents** | `1` |" in md
    assert "| **Change Events** | `3` |" in md
    assert "| **Kubernetes Events** | `4` |" in md
    assert "| **Associated Releases** | `2` |" in md


def test_missing_counts_show_a_dash():
    md = _md(counts=None)
    assert md.count("| `-` |") == 4
    md = _md(counts={"releases": 2})
    assert "| **Associated Releases** | `2` |" in md and "| **Active Incidents** | `-` |" in md


def test_window_section_only_when_given():
    assert "Observation Window" not in _md()
    md = _md(window_info={"start_utc": "2026-11-09 10:09 UTC", "end_utc": "2026-11-09 12:39 UTC"})
    assert "### Observation Window" in md
    assert "**From:** `2026-11-09 10:09 UTC`" in md and "**To:** `2026-11-09 12:39 UTC`" in md
    assert "2-hour pre-release to 30-min post-release" in md


def test_window_description_can_be_overridden():
    md = _md(window_info={"start_utc": "a", "end_utc": "b", "description": "custom scope"})
    assert "**Configured Scope:** custom scope" in md


def test_provenance_details():
    md = _md(skill_info={"name": "change-timeline", "version": "1.1.0",
                         "content_hash": "sha256:5c5dce2610123456789"},
             agent_stats={"duration_ms": 14400, "tool_calls": 8, "tokens": 69930})
    assert "`change-timeline` (v`1.1.0`, hash: `sha256:5c5dce261...`)" in md
    assert "**Agent Duration:** 14.4s" in md
    assert "**Tool Calls:** 8" in md and "**Total Tokens:** 69930" in md


def test_provenance_defaults_when_nothing_is_known():
    md = _md()
    assert "`change-timeline` (v`unknown`, hash: `...`)" in md
    assert "**Agent Duration:** -" in md and "**Tool Calls:** -" in md and "**Total Tokens:** -" in md


def test_details_block_is_closed():
    md = _md()
    assert md.count("<details>") == md.count("</details>") == 1


def test_no_non_ascii_characters():
    md = _md(counts=COUNTS, window_info={"start_utc": "a", "end_utc": "b"},
             skill_info={"version": "1"}, agent_stats={"duration_ms": 1000})
    assert md.isascii()


# ---- CLI ---------------------------------------------------------------------------

def test_cli_prints_markdown(capsys):
    argv = ["--service", "svc", "--release", "r", "--verdict", "degraded", "--explanation", "why",
            "--counts", json.dumps(COUNTS), "--stats", json.dumps({"duration_ms": 2000})]
    assert fb.main(argv) == 0
    out = capsys.readouterr().out
    assert out.startswith(fb.PR_COMMENT_MARKER) and "`DEGRADED`" in out and "2.0s" in out
