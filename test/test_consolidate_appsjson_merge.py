from pathlib import Path
from urllib.error import HTTPError
import io
import subprocess

import pytest

from test.support.scripts import load_script

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "workflows" / "scripts"
SCRIPT = SCRIPTS / "consolidate_appsjson_queue.py"


consolidate_appsjson_queue = load_script("consolidate_appsjson_queue_merge", SCRIPT)
HEAD = "a" * 40


def _pr(files):
    return consolidate_appsjson_queue.PullRequest(
        number=740,
        created_at="2026-07-03T06:59:31Z",
        title="Update apps.json from neurocontainers releases",
        html_url="https://example.invalid/pr/740",
        files=files,
    )


def test_pr_with_apps_json_and_icons_is_consolidatable():
    # Generator PRs ship icon PNGs alongside apps.json; they must still be
    # closeable by the consolidation (this is what left the queue stuck).
    pr = _pr(["neurodesk/apps.json", "neurodesk/icons/spm12bi.png"])
    assert pr.consolidatable("neurodesk/apps.json", "neurodesk/icons/")


def test_pr_with_other_files_is_not_consolidatable():
    pr = _pr(["neurodesk/apps.json", "neurodesk/write_log.py"])
    assert not pr.consolidatable("neurodesk/apps.json", "neurodesk/icons/")


def test_parse_timestamp_orders_api_and_git_formats_consistently():
    parse = consolidate_appsjson_queue.parse_timestamp
    api_style = parse("2026-07-03T06:59:31Z")
    git_style = parse("2026-07-03T16:59:31+10:00")
    assert api_style == git_style


def _http_error(code, body=b"{}"):
    return HTTPError(
        url="https://example.invalid/merge",
        code=code,
        msg="error",
        hdrs=None,
        fp=io.BytesIO(body),
    )


class _GitHub:
    """Answer merge and check requests, and advance a clock instead of sleeping."""

    def __init__(self, monkeypatch, merge_results, states=()):
        self.merge_results = list(merge_results)
        self.states = list(states)
        self.merges = []
        self.now = 0.0
        monkeypatch.setattr(consolidate_appsjson_queue, "github_request", self.request)
        monkeypatch.setattr(
            consolidate_appsjson_queue.time, "monotonic", lambda: self.now
        )
        monkeypatch.setattr(consolidate_appsjson_queue.time, "sleep", self.sleep)

    def sleep(self, seconds):
        self.now += seconds

    @staticmethod
    def next(results):
        """Return the next result. The last one repeats."""
        result = results.pop(0) if len(results) > 1 else results[0]
        if isinstance(result, Exception):
            raise result
        return result

    def request(self, method, api_url, path, token, query=None, payload=None):
        if path == "/graphql":
            assert method == "POST"
            assert payload["variables"] == {
                "owner": "neurodesk",
                "name": "neurocommand",
                "number": 739,
            }
            return self.next(self.states)
        assert (method, path) == (
            "PUT",
            "/repos/neurodesk/neurocommand/pulls/739/merge",
        )
        self.merges.append(payload)
        return self.next(self.merge_results)

    def merge(self, **kwargs):
        return consolidate_appsjson_queue.merge_pull_request(
            api_url="https://api.example.invalid",
            repo="neurodesk/neurocommand",
            token="tok",
            pr_number=739,
            merge_method="squash",
            expected_head_sha=HEAD,
            **kwargs,
        )


def _state(*checks, head=HEAD):
    rollup = {"contexts": {"nodes": list(checks)}} if checks else None
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "headRefOid": head,
                    "commits": {"nodes": [{"commit": {"statusCheckRollup": rollup}}]},
                }
            }
        }
    }


def _check(result, name="quality required", required=True):
    return {"name": name, "result": result, "isRequired": required}


def _queued():
    return _http_error(
        405, b'{"message": "Required status check \\"quality required\\" is queued."}'
    )


def test_merge_waits_for_a_slow_required_check(monkeypatch):
    github = _GitHub(
        monkeypatch,
        [_queued() for _ in range(18)] + [{"merged": True}],
        [_state(), _state(_check(None))],
    )

    assert github.merge() == "merged"
    assert github.now == 180
    assert github.merges == [{"merge_method": "squash", "sha": HEAD}] * 19


def test_merge_gives_up_within_the_time_limit(monkeypatch):
    github = _GitHub(monkeypatch, [_queued()], [_state(_check(None))])

    status = github.merge()

    assert status.startswith("failed (gave up after 480s: HTTP 405")
    assert github.now == 480


@pytest.mark.parametrize(
    "state,reason",
    [
        (_state(_check("FAILURE")), "required check failed: quality required"),
        (_state(_check("CANCELLED")), "required check failed: quality required"),
        (
            _state({"name": "legacy", "state": "ERROR", "isRequired": True}),
            "required check failed: legacy",
        ),
        (
            _state(_check(None), head="b" * 40),
            f"head changed from {HEAD} to {'b' * 40}",
        ),
    ],
)
def test_merge_stops_at_once_when_waiting_cannot_help(monkeypatch, state, reason):
    github = _GitHub(monkeypatch, [_queued()], [state])

    assert github.merge() == f"failed ({reason})"
    assert github.now == 0
    assert len(github.merges) == 1


def test_merge_stops_at_once_when_github_reports_another_head(monkeypatch):
    # The check query must not matter: here it still names the tested head.
    github = _GitHub(
        monkeypatch,
        [_http_error(409, b'{"message": "Head branch was modified"}')],
        [_state(_check(None))],
    )

    assert github.merge().startswith(f"failed (head is not {HEAD}: HTTP 409")
    assert github.now == 0
    assert len(github.merges) == 1


@pytest.mark.parametrize(
    "state",
    [
        _state(_check("FAILURE", name="optional", required=False), _check(None)),
        _state({"name": "legacy", "state": "PENDING", "isRequired": True}),
        {"errors": [{"message": "Resource not accessible"}], "data": None},
        _http_error(502),
        ConnectionResetError("reset"),
    ],
)
def test_merge_keeps_trying_without_a_known_blocker(monkeypatch, state):
    github = _GitHub(monkeypatch, [_queued(), {"merged": True}], [state])

    assert github.merge() == "merged"
    assert github.now == 10


def test_merge_pull_request_does_not_retry_permission_errors(monkeypatch):
    calls = []

    def fake_request(method, api_url, path, token, query=None, payload=None):
        calls.append(path)
        raise _http_error(403, b'{"message": "forbidden"}')

    monkeypatch.setattr(consolidate_appsjson_queue, "github_request", fake_request)

    status = consolidate_appsjson_queue.merge_pull_request(
        api_url="https://api.example.invalid",
        repo="neurodesk/neurocommand",
        token="tok",
        pr_number=739,
        merge_method="squash",
        expected_head_sha=HEAD,
    )

    assert status.startswith("failed (HTTP 403")
    assert len(calls) == 1


def _git(repo, *args):
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def _commit_test_file(repo, branch, assertion):
    (repo / "test_sample.py").write_text(
        f"def test_sample():\n    assert {assertion}\n"
    )
    _git(repo, "add", "test_sample.py")
    _git(repo, "commit", "-m", branch)
    _git(repo, "branch", branch)


def test_run_unit_tests_on_ref_reports_failures_only(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "maintenance").mkdir()
    (repo / "maintenance" / "check.py").write_text(
        (ROOT / "maintenance" / "check.py").read_text()
    )
    _git(repo, "add", "maintenance/check.py")
    _commit_test_file(repo, "passing", "1 == 1")
    _commit_test_file(repo, "failing", "1 == 2")
    monkeypatch.chdir(repo)

    assert consolidate_appsjson_queue.run_unit_tests_on_ref("passing") is None

    failure = consolidate_appsjson_queue.run_unit_tests_on_ref("failing")
    assert "test_sample.py:2: AssertionError" in failure
    assert "1 failed" in failure

    worktrees = subprocess.run(
        ["git", "worktree", "list"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert len(worktrees.splitlines()) == 1


def test_merge_response_that_declines_merge_does_not_report_landed_changes(monkeypatch):
    monkeypatch.setattr(
        consolidate_appsjson_queue,
        "github_request",
        lambda *args, **kwargs: {
            "merged": False,
            "message": "Required checks are pending",
        },
    )
    status = consolidate_appsjson_queue.merge_pull_request(
        "https://example.invalid", "owner/repo", "token", 1, "squash", HEAD
    )
    assert status == "failed (Required checks are pending)"
