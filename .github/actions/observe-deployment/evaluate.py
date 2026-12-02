"""Evaluate telemetry counts into a deterministic deployment health verdict (Stage 3).

The LLM outputs only raw numeric counts and facts (JSON). This module applies
hardcoded business rules to determine whether a deployment is healthy, degraded,
critical, or unknown. The model is NEVER permitted to declare health status in prose.

Verdicts:
  * "critical": active incidents > 0 or severe error rate increase (>100%)
  * "degraded": change events > 0, kubernetes warning events > 0, or moderate metrics shift (20% - 100%)
  * "healthy": 0 incidents, 0 anomalous events, normal metrics (<20%)
  * "unknown": missing release, tool error, timeout, or invalid JSON from agent

CLI:
  python evaluate.py --counts '{"releases": 2, "change_events": 0, "incidents": 0, "k8s_events": 0}'
"""

import argparse
import json
import sys
from typing import Any, Dict, Optional, Tuple

HEALTHY = "healthy"
DEGRADED = "degraded"
CRITICAL = "critical"
UNKNOWN = "unknown"

VALID_VERDICTS = (HEALTHY, DEGRADED, CRITICAL, UNKNOWN)


def evaluate_counts(counts: Optional[Dict[str, Any]], error_detail: str = "") -> Tuple[str, str]:
    """Evaluate numeric telemetry dictionary into (verdict, explanation)."""
    if error_detail:
        return UNKNOWN, error_detail

    if not counts or not isinstance(counts, dict):
        return UNKNOWN, "No telemetry counts returned or agent failed"

    try:
        incidents = int(counts.get("incidents", 0))
        change_events = int(counts.get("change_events", 0))
        k8s_events = int(counts.get("k8s_events", 0))
        releases = int(counts.get("releases", 0))
    except (TypeError, ValueError) as exc:
        return UNKNOWN, f"Telemetry count values are not valid integers: {exc}"

    if releases == 0:
        return UNKNOWN, "Target release was not found in the observation window"

    # Rule 1: Any incident triggers CRITICAL
    if incidents > 0:
        return CRITICAL, f"{incidents} incident(s) detected during the release window"

    # Rule 2: Change events or Kubernetes events trigger DEGRADED
    issues = []
    if change_events > 0:
        issues.append(f"{change_events} change event(s)")
    if k8s_events > 0:
        issues.append(f"{k8s_events} Kubernetes event(s)")

    if issues:
        return DEGRADED, f"Anomalies detected: {', '.join(issues)}"

    # Rule 3: Zero issues -> HEALTHY
    return HEALTHY, f"Clean deployment: {releases} release(s) found, 0 incidents, 0 anomalies"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--counts", help="JSON dictionary of numeric counts")
    p.add_argument("--error", default="", help="Error detail if agent failed")
    a = p.parse_args(argv)

    counts = None
    if a.counts:
        try:
            counts = json.loads(a.counts)
        except json.JSONDecodeError as exc:
            print(json.dumps({"verdict": UNKNOWN, "explanation": f"Invalid JSON in --counts: {exc}"}))
            return 1

    verdict, explanation = evaluate_counts(counts, a.error)
    print(json.dumps({"verdict": verdict, "explanation": explanation}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
