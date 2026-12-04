"""Unit tests for .github/actions/observe-deployment/deliver_github.py.

The GitHub API is replaced by an in-memory fake (``requests.get/post/patch``), so no network
and no token are used.
"""

import importlib.util
import json
import pathlib
import sys

import pytest
import requests

_DIR = (pathlib.Path(__file__).resolve().parents[2] / ".github" / "actions" / "observe-deployment")
sys.path.insert(0, str(_DIR))
_spec = importlib.util.spec_from_file_location("deliver_github", _DIR / "deliver_github.py")
dg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dg)

MARKER = dg.PR_COMMENT_MARKER
REPO = "owner/repo"
TOKEN = "ghp_SECRET_TOKEN_123"


class Resp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body if body is not None else {}

    def json(self):
        if self._body is ValueError:
            raise ValueError("no json")
        return self._body


class FakeGitHub:
    """Records calls and answers like the GitHub REST API."""

    def __init__(self):
        self.comments = []          # [{"id", "body"}]
        self.commit_prs = []        # PRs returned for GET /commits/{sha}/pulls
        self.list_status = 200
        self.write_status = None    # override the status of POST/PATCH
        self.raise_on = None        # exception raised by any call
        self.calls = []
        self.next_id = 100

    def _check(self, method, url, **kw):
        self.calls.append((method, url, kw))
        if self.raise_on:
            raise self.raise_on
        assert kw["headers"]["Authorization"] == f"Bearer {TOKEN}"

    def get(self, url, **kw):
        self._check("GET", url, **kw)
        if url.endswith("/pulls"):
            return Resp(200, self.commit_prs)
        if self.list_status != 200:
            return Resp(self.list_status, {"message": "Resource not accessible"})
        page, per = kw["params"]["page"], kw["params"]["per_page"]
        return Resp(200, self.comments[(page - 1) * per: page * per])

    def post(self, url, **kw):
        self._check("POST", url, **kw)
        status = self.write_status or 201
        if status == 201:
            self.next_id += 1
            self.comments.append({"id": self.next_id, "body": kw["json"]["body"]})
        return Resp(status, {"message": "Resource not accessible by integration"})

    def patch(self, url, **kw):
        self._check("PATCH", url, **kw)
        status = self.write_status or 200
        if status == 200:
            cid = int(url.rsplit("/", 1)[1])
            next(c for c in self.comments if c["id"] == cid)["body"] = kw["json"]["body"]
        return Resp(status, {"message": "nope"})

    def methods(self):
        return [c[0] for c in self.calls]


@pytest.fixture
def gh(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(dg.requests, "get", fake.get)
    monkeypatch.setattr(dg.requests, "post", fake.post)
    monkeypatch.setattr(dg.requests, "patch", fake.patch)
    for var in ("GITHUB_TOKEN", "GITHUB_REPOSITORY", "GITHUB_SHA", "GITHUB_EVENT_PATH",
                "GITHUB_STEP_SUMMARY", "GITHUB_API_URL"):
        monkeypatch.delenv(var, raising=False)
    return fake


def _body(text="brief"):
    return f"{MARKER}\n{text}"


# ---- job summary -------------------------------------------------------------------

def test_summary_is_appended(tmp_path, gh):
    path = tmp_path / "summary.md"
    path.write_text("existing\n")
    out = dg.deliver(_body(), summary_path=str(path))
    assert out["summary"] is True
    assert path.read_text().startswith("existing\n") and MARKER in path.read_text()


def test_summary_path_missing_or_unwritable_is_false(tmp_path, gh):
    assert dg.deliver(_body())["summary"] is False
    assert dg.deliver(_body(), summary_path=str(tmp_path / "no-dir" / "s.md"))["summary"] is False


def test_summary_is_written_even_when_the_comment_is_skipped(tmp_path, gh):
    path = tmp_path / "s.md"
    out = dg.deliver(_body(), summary_path=str(path))
    assert out["summary"] is True and out["comment"] == "skipped"
    assert "no GITHUB_TOKEN or GITHUB_REPOSITORY" in out["detail"]
    assert gh.calls == []


def test_no_token_or_no_repo_skips_without_calling_github(gh):
    assert dg.deliver(_body(), token="", repo=REPO)["comment"] == "skipped"
    assert dg.deliver(_body(), token=TOKEN, repo="")["comment"] == "skipped"
    assert gh.calls == []


# ---- finding the PR ----------------------------------------------------------------

def test_explicit_pr_number_wins(tmp_path, gh):
    event = tmp_path / "e.json"
    event.write_text(json.dumps({"pull_request": {"number": 7}}))
    assert dg.find_pr_number(REPO, TOKEN, "sha", str(event), 12) == 12
    assert gh.calls == []


def test_pr_number_from_event_payload(tmp_path, gh):
    event = tmp_path / "e.json"
    event.write_text(json.dumps({"pull_request": {"number": 7}}))
    assert dg.find_pr_number(REPO, TOKEN, "sha", str(event), None) == 7
    assert gh.calls == []


def test_unreadable_event_payload_falls_back_to_commit_lookup(tmp_path, gh):
    event = tmp_path / "e.json"
    event.write_text("{not json")
    gh.commit_prs = [{"number": 3}]
    assert dg.find_pr_number(REPO, TOKEN, "abc123", str(event), None) == 3


def test_pr_number_from_commit_after_merge(gh):
    gh.commit_prs = [{"number": 3}, {"number": 9}]
    assert dg.find_pr_number(REPO, TOKEN, "abc123", None, None) == 3
    assert gh.calls[0][1] == f"https://api.github.com/repos/{REPO}/commits/abc123/pulls"


def test_no_pr_anywhere_returns_none(gh):
    assert dg.find_pr_number(REPO, TOKEN, "abc123", None, None) is None
    assert dg.find_pr_number(REPO, TOKEN, None, None, None) is None


def test_deliver_without_a_pr_is_skipped_with_a_reason(gh):
    out = dg.deliver(_body(), token=TOKEN, repo=REPO, sha="abc123")
    assert out["comment"] == "skipped" and out["pr_number"] is None
    assert "no pull request found" in out["detail"]
    assert gh.methods() == ["GET"]


# ---- create or update the sticky comment -------------------------------------------

def test_creates_a_comment_when_none_has_the_marker(gh):
    gh.comments = [{"id": 1, "body": "unrelated"}]
    out = dg.deliver(_body("first"), token=TOKEN, repo=REPO, pr_number=5)
    assert out == {"summary": False, "comment": "created", "detail": "", "pr_number": 5}
    assert len(gh.comments) == 2 and "first" in gh.comments[-1]["body"]
    assert gh.methods() == ["GET", "POST"]


def test_second_run_updates_the_same_comment(gh):
    dg.deliver(_body("first"), token=TOKEN, repo=REPO, pr_number=5)
    out = dg.deliver(_body("second"), token=TOKEN, repo=REPO, pr_number=5)
    assert out["comment"] == "updated"
    assert len(gh.comments) == 1 and "second" in gh.comments[0]["body"]


def test_marker_is_found_on_a_later_page(gh):
    gh.comments = [{"id": i, "body": "noise"} for i in range(1, 101)]
    gh.comments.append({"id": 500, "body": _body("old")})
    out = dg.deliver(_body("new"), token=TOKEN, repo=REPO, pr_number=5)
    assert out["comment"] == "updated"
    assert gh.comments[-1]["body"].endswith("new") and len(gh.comments) == 101


def test_long_comment_is_cut_to_the_limit(gh):
    dg.deliver(_body("x" * 70000), token=TOKEN, repo=REPO, pr_number=5)
    assert len(gh.comments[0]["body"]) == dg.MAX_COMMENT_CHARS


def test_comment_with_no_marker_in_body_is_ignored(gh):
    gh.comments = [{"id": 1, "body": None}]
    assert dg.deliver(_body(), token=TOKEN, repo=REPO, pr_number=5)["comment"] == "created"


# ---- failures never raise ----------------------------------------------------------

def test_fork_pr_403_on_create_is_failed_with_a_clear_message(gh):
    gh.write_status = 403
    out = dg.deliver(_body(), token=TOKEN, repo=REPO, pr_number=5)
    assert out["comment"] == "failed"
    assert out["detail"] == "create comment: HTTP 403 Resource not accessible by integration"


def test_403_on_update_is_failed(gh):
    gh.comments = [{"id": 1, "body": _body("old")}]
    gh.write_status = 403
    out = dg.deliver(_body(), token=TOKEN, repo=REPO, pr_number=5)
    assert out["comment"] == "failed" and out["detail"].startswith("update comment: HTTP 403")


def test_list_comments_error_is_failed_and_nothing_is_written(gh):
    gh.list_status = 404
    out = dg.deliver(_body(), token=TOKEN, repo=REPO, pr_number=5)
    assert out["comment"] == "failed" and out["detail"].startswith("list comments: HTTP 404")
    assert gh.methods() == ["GET"]


def test_network_error_is_failed_not_raised(gh):
    gh.raise_on = requests.ConnectionError("dns down")
    out = dg.deliver(_body(), token=TOKEN, repo=REPO, pr_number=5)
    assert out["comment"] == "failed" and "ConnectionError" in out["detail"]


def test_token_never_appears_in_the_result(gh):
    gh.write_status = 403
    assert TOKEN not in json.dumps(dg.deliver(_body(), token=TOKEN, repo=REPO, pr_number=5))


def test_short_message_without_json_body():
    assert dg._short(Resp(502, ValueError)) == "HTTP 502"


# ---- environment and URL -----------------------------------------------------------

def test_settings_come_from_the_environment(monkeypatch, tmp_path, gh):
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GITHUB_SHA", "abc123")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "s.md"))
    gh.commit_prs = [{"number": 8}]
    out = dg.deliver(_body())
    assert out["comment"] == "created" and out["pr_number"] == 8 and out["summary"] is True


def test_api_url_can_be_overridden(monkeypatch, gh):
    monkeypatch.setenv("GITHUB_API_URL", "https://ghe.example/api/v3/")
    dg.deliver(_body(), token=TOKEN, repo=REPO, pr_number=5)
    assert gh.calls[0][1].startswith("https://ghe.example/api/v3/repos/")


# ---- CLI ---------------------------------------------------------------------------

def test_cli_missing_file_exits_2(capsys, gh):
    assert dg.main(["--markdown-file", "/no/such/file.md"]) == 2
    assert json.loads(capsys.readouterr().out)["comment"] == "skipped"


def test_cli_delivers_the_file(tmp_path, capsys, monkeypatch, gh):
    md = tmp_path / "brief.md"
    md.write_text(_body("from file"))
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    assert dg.main(["--markdown-file", str(md), "--pr-number", "12"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["comment"] == "created" and out["pr_number"] == 12
