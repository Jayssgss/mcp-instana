"""Deliver the Markdown brief to GitHub (Stage 3): sticky PR comment and job summary.

``deliver()`` never raises. It always tries the job summary ($GITHUB_STEP_SUMMARY) and,
when it can find the merged PR, creates or updates ONE comment on it. The comment is
found again by the hidden marker ``format_brief.PR_COMMENT_MARKER``, so a re-run edits
the same comment instead of adding a new one. If the PR cannot be found or the token
may not comment (a fork PR, ``permissions`` without ``pull-requests: write``), the
summary alone is the result and the reason is returned in ``detail``.

PR lookup order: explicit ``pr_number``; the event payload (``pull_request.number``);
the PRs associated with the commit ``GITHUB_SHA`` (the case after a merge to main).

Settings (environment): GITHUB_TOKEN, GITHUB_REPOSITORY, GITHUB_SHA, GITHUB_EVENT_PATH,
GITHUB_STEP_SUMMARY, GITHUB_API_URL (default https://api.github.com).

CLI:
  python deliver_github.py --markdown-file brief.md [--pr-number 12]

Prints one JSON object: {"summary": bool, "comment": "created|updated|skipped|failed",
"detail": str, "pr_number": int|None}. Exit code 0 unless the input file is missing.
"""

import argparse
import json
import os
import sys
from typing import Any, Dict, Optional

import requests
from format_brief import PR_COMMENT_MARKER

MAX_PAGES = 10
MAX_COMMENT_CHARS = 65000  # GitHub's limit is 65,536


def _api() -> str:
    return os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")


def _headers(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"}


def _short(resp: requests.Response) -> str:
    try:
        msg = resp.json().get("message", "")
    except ValueError:
        msg = ""
    return f"HTTP {resp.status_code} {msg}".strip()[:200]


def find_pr_number(repo: str, token: str, sha: Optional[str], event_path: Optional[str],
                   explicit: Optional[int], timeout: float = 20.0) -> Optional[int]:
    """The PR to comment on, or None."""
    if explicit:
        return int(explicit)
    if event_path and os.path.isfile(event_path):
        try:
            with open(event_path, encoding="utf-8") as fh:
                payload = json.load(fh)
            number = (payload.get("pull_request") or {}).get("number")
            if number:
                return int(number)
        except (OSError, ValueError):
            pass
    if sha:
        resp = requests.get(f"{_api()}/repos/{repo}/commits/{sha}/pulls",
                            headers=_headers(token), timeout=timeout)
        if resp.status_code == 200 and isinstance(resp.json(), list) and resp.json():
            return int(resp.json()[0]["number"])
    return None


def upsert_comment(repo: str, pr_number: int, token: str, body: str,
                   timeout: float = 20.0) -> Dict[str, Any]:
    """Create the sticky comment, or update the one that carries the marker."""
    base = f"{_api()}/repos/{repo}/issues"
    existing = None
    for page in range(1, MAX_PAGES + 1):
        resp = requests.get(f"{base}/{pr_number}/comments", headers=_headers(token),
                            params={"per_page": 100, "page": page}, timeout=timeout)
        if resp.status_code != 200:
            return {"comment": "failed", "detail": f"list comments: {_short(resp)}"}
        items = resp.json()
        existing = next((c for c in items if PR_COMMENT_MARKER in (c.get("body") or "")), None)
        if existing or len(items) < 100:
            break

    if existing:
        resp = requests.patch(f"{base}/comments/{existing['id']}", headers=_headers(token),
                              json={"body": body}, timeout=timeout)
        ok, state, verb = resp.status_code == 200, "updated", "update"
    else:
        resp = requests.post(f"{base}/{pr_number}/comments", headers=_headers(token),
                             json={"body": body}, timeout=timeout)
        ok, state, verb = resp.status_code == 201, "created", "create"
    if not ok:
        return {"comment": "failed", "detail": f"{verb} comment: {_short(resp)}"}
    return {"comment": state, "detail": ""}


def write_summary(markdown: str, path: Optional[str]) -> bool:
    if not path:
        return False
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(markdown + "\n")
        return True
    except OSError:
        return False


def deliver(markdown: str, *, token: Optional[str] = None, repo: Optional[str] = None,
            pr_number: Optional[int] = None, sha: Optional[str] = None,
            event_path: Optional[str] = None, summary_path: Optional[str] = None,
            timeout: float = 20.0) -> Dict[str, Any]:
    """Write the job summary and update the PR comment. Settings default to the environment."""
    token = os.environ.get("GITHUB_TOKEN", "") if token is None else token
    repo = os.environ.get("GITHUB_REPOSITORY", "") if repo is None else repo
    sha = os.environ.get("GITHUB_SHA") if sha is None else sha
    event_path = os.environ.get("GITHUB_EVENT_PATH") if event_path is None else event_path
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY") if summary_path is None else summary_path

    out: Dict[str, Any] = {"summary": write_summary(markdown, summary_path),
                           "comment": "skipped", "detail": "", "pr_number": None}
    if not token or not repo:
        out["detail"] = "no GITHUB_TOKEN or GITHUB_REPOSITORY: PR comment skipped"
        return out
    try:
        number = find_pr_number(repo, token, sha, event_path, pr_number, timeout)
        if number is None:
            out["detail"] = "no pull request found for this run: PR comment skipped"
            return out
        out["pr_number"] = number
        out.update(upsert_comment(repo, number, token, markdown[:MAX_COMMENT_CHARS], timeout))
    except requests.RequestException as exc:
        out.update({"comment": "failed", "detail": f"{type(exc).__name__}: {exc}"[:200]})
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--markdown-file", required=True)
    p.add_argument("--pr-number", type=int)
    a = p.parse_args(argv)
    try:
        with open(a.markdown_file, encoding="utf-8") as fh:
            markdown = fh.read()
    except OSError as exc:
        print(json.dumps({"summary": False, "comment": "skipped", "detail": str(exc),
                          "pr_number": None}))
        return 2
    print(json.dumps(deliver(markdown, pr_number=a.pr_number)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
