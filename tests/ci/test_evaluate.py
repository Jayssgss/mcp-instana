"""Unit tests for .github/actions/observe-deployment/evaluate.py.

Pure function tests: no network, no files.
"""

import importlib.util
import json
import pathlib

import pytest

_DIR = (pathlib.Path(__file__).resolve().parents[2] / ".github" / "actions" / "observe-deployment")
_spec = importlib.util.spec_from_file_location("evaluate", _DIR / "evaluate.py")
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)


def _counts(**kw):
    base = {"releases": 2, "change_events": 0, "incidents": 0, "k8s_events": 0}
    base.update(kw)
    return base


def test_all_zero_is_healthy():
    verdict, why = ev.evaluate_counts(_counts())
    assert verdict == ev.HEALTHY and "2 release(s)" in why


def test_incident_is_critical():
    verdict, why = ev.evaluate_counts(_counts(incidents=1))
    assert verdict == ev.CRITICAL and "1 incident(s)" in why


@pytest.mark.parametrize("key,text", [("change_events", "3 change event(s)"),
                                      ("k8s_events", "3 Kubernetes event(s)")])
def test_events_are_degraded(key, text):
    verdict, why = ev.evaluate_counts(_counts(**{key: 3}))
    assert verdict == ev.DEGRADED and text in why


def test_both_event_kinds_are_listed():
    verdict, why = ev.evaluate_counts(_counts(change_events=1, k8s_events=2))
    assert verdict == ev.DEGRADED and "1 change event(s)" in why and "2 Kubernetes event(s)" in why


def test_incident_wins_over_events():
    assert ev.evaluate_counts(_counts(incidents=1, change_events=5, k8s_events=5))[0] == ev.CRITICAL


def test_zero_releases_is_unknown_even_with_incidents():
    verdict, why = ev.evaluate_counts(_counts(releases=0, incidents=4))
    assert verdict == ev.UNKNOWN and "not found" in why


def test_missing_releases_key_is_unknown():
    assert ev.evaluate_counts({"incidents": 0})[0] == ev.UNKNOWN


@pytest.mark.parametrize("counts", [None, {}, [], "text", 5])
def test_no_counts_or_wrong_type_is_unknown(counts):
    assert ev.evaluate_counts(counts)[0] == ev.UNKNOWN


@pytest.mark.parametrize("bad", ["many", None, [1], {"n": 1}])
def test_non_numeric_count_is_unknown(bad):
    verdict, why = ev.evaluate_counts(_counts(incidents=bad))
    assert verdict == ev.UNKNOWN and "not valid integers" in why


def test_error_detail_forces_unknown_even_with_zero_counts():
    """Regression (2026-12-01): a failed agent with zero counts was rated healthy."""
    verdict, why = ev.evaluate_counts(_counts(releases=0), error_detail="HTTP 503")
    assert verdict == ev.UNKNOWN and why == "HTTP 503"


def test_error_detail_wins_over_good_counts():
    assert ev.evaluate_counts(_counts(), error_detail="timeout") == (ev.UNKNOWN, "timeout")


def test_error_detail_with_no_counts():
    assert ev.evaluate_counts(None, error_detail="boom") == (ev.UNKNOWN, "boom")


def test_verdict_is_always_one_of_the_valid_values():
    for c in (_counts(), _counts(incidents=1), _counts(change_events=1), None, {"releases": "x"}):
        assert ev.evaluate_counts(c)[0] in ev.VALID_VERDICTS


# ---- CLI ---------------------------------------------------------------------------

def test_cli_prints_verdict_json(capsys):
    assert ev.main(["--counts", json.dumps(_counts(incidents=2))]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["verdict"] == "critical"


def test_cli_invalid_json_is_unknown_and_exit_1(capsys):
    assert ev.main(["--counts", "{not json"]) == 1
    assert json.loads(capsys.readouterr().out)["verdict"] == "unknown"


def test_cli_error_flag(capsys):
    assert ev.main(["--counts", json.dumps(_counts()), "--error", "agent failed"]) == 0
    assert json.loads(capsys.readouterr().out) == {"verdict": "unknown", "explanation": "agent failed"}
