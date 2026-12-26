#!/usr/bin/env python3
"""Consolidate pending neurodesk/apps.json updates into a single queue PR.

Rules implemented:
- Generate webapps.json against the consolidated catalog on the same branch.
- Reuse the single queue PR for webapp-only changes and repeated release events.
- Process queue sources in created_at order. A source is either an open PR
  that touches neurodesk/apps.json or the PR-less bot branch that the
  neurocontainers release automation force-pushes (``--source-branch``).
- Compute each source's changed tools using merge-base(main, source_head).
- Apply those tool changes to a consolidated apps.json snapshot.
- Later sources overwrite earlier sources for the same tool.
- Rebuild outdated consolidated branches from current main while preserving
  queued tool changes, so they include the current checks and test entrypoint.
- With ``--merge-consolidated`` (scheduled/manual runs), squash-merge the
  consolidated PR directly via the REST API. Auto-merge cannot be used here:
  the repository disallows auto-merge.
- Before merging, run the unit tests against the consolidated branch and skip
  the merge when they fail. The bot PAT also triggers regular PR checks,
  which GitHub requires before allowing the REST merge.
- Merge only the tested commit. Wait for its required checks, and end the run
  with an error when the PR was not merged.
- Close source PRs (apps.json plus synced icons only) once their changes are
  in main — either merged in this run or already contained in the base.
"""

from __future__ import annotations

import argparse
import copy
import difflib
import json
import math
import os
import ssl
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

# Reuse the recipe icon sync so apps.json updates carry their icons inline.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sync_neurocontainer_icons import sync_icons  # noqa: E402
from sync_webapps import generate_webapps, select_available_webapps  # noqa: E402

DIFF_COMMENT_MARKER = "<!-- appsjson-consolidation-diff -->"
UNIT_TEST_COMMENT_MARKER = "<!-- appsjson-consolidation-unit-tests -->"
UNIT_TEST_COMMAND = [sys.executable, "maintenance/check.py", "tests"]
MAX_UNIT_TEST_OUTPUT_LINES = 80
MAX_PR_BODY_DIFF_CHARS = 15_000
MAX_PR_COMMENT_DIFF_CHARS = 55_000
GITHUB_REQUEST_TIMEOUT_SECONDS = 30.0
GITHUB_REQUEST_MAX_ATTEMPTS = 4
GITHUB_REQUEST_RETRY_DELAY_SECONDS = 1.0
GITHUB_REQUEST_MAX_RETRY_DELAY_SECONDS = 60.0
RETRYABLE_HTTP_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
RETRYABLE_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PATCH", "DELETE"})
# The required check needs about two minutes after the queue pushes its branch.
# Stay well below the 20-minute timeout of the job.
MERGE_MAX_WAIT_SECONDS = 480.0
MERGE_RETRY_DELAY_SECONDS = 10.0
FAILED_CHECK_RESULTS = frozenset(
    {
        "ACTION_REQUIRED",
        "CANCELLED",
        "ERROR",
        "FAILURE",
        "STALE",
        "STARTUP_FAILURE",
        "TIMED_OUT",
    }
)
MERGE_BLOCKER_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      headRefOid
      commits(last: 1) {
        nodes {
          commit {
            statusCheckRollup {
              contexts(first: 100) {
                nodes {
                  ... on CheckRun {
                    name
                    result: conclusion
                    isRequired(pullRequestNumber: $number)
                  }
                  ... on StatusContext {
                    name: context
                    state
                    isRequired(pullRequestNumber: $number)
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""
TRANSIENT_REQUEST_ERRORS = (URLError, HTTPException, TimeoutError, ConnectionError)


@dataclass
class PullRequest:
    number: int
    created_at: str
    title: str
    html_url: str
    files: List[str]

    def consolidatable(self, target_file: str, icons_prefix: str) -> bool:
        """True when the PR only touches apps.json and its synced icons.

        Generator PRs ship icon PNGs alongside apps.json, and the consolidated
        branch re-syncs those icons itself, so such PRs are fully represented
        by the consolidation and safe to close.
        """
        return all(
            path == target_file or path.startswith(icons_prefix) for path in self.files
        )


@dataclass
class QueueSource:
    """One ordered input to the queue: an open PR or the bot source branch."""

    created_at: str
    ref: str
    label: str
    title: str
    pr: Optional[PullRequest] = None


@dataclass(frozen=True)
class SourceSnapshot:
    source: QueueSource
    before: Dict[str, Any]
    after: Dict[str, Any]


@dataclass(frozen=True)
class ConsolidationPlan:
    sources: tuple[QueueSource, ...]
    payload: Dict[str, Any]
    winners: Dict[str, str]
    source_prs: tuple[PullRequest, ...]
    active: bool
    should_have_pr: bool
    needs_branch_push: bool
    webapps: Optional[Dict[str, Any]] = None

    def sources_landed(self, merge_status: Optional[str]) -> bool:
        return (self.active and not self.should_have_pr) or merge_status == "merged"


def build_consolidation_plan(
    base_payload: Dict[str, Any],
    existing_payload: Dict[str, Any],
    snapshots: Iterable[SourceSnapshot],
    has_existing_pr: bool,
    existing_has_non_target_files: bool,
    target_file: str,
    icons_prefix: str,
    existing_branch_outdated: bool = False,
    base_webapps: Optional[Dict[str, Any]] = None,
    existing_webapps: Optional[Dict[str, Any]] = None,
    generated_webapps: Optional[Dict[str, Any]] = None,
) -> ConsolidationPlan:
    """Apply merge-base tool changes in queue order without doing any I/O."""
    ordered = sorted(
        snapshots,
        key=lambda snapshot: (
            parse_timestamp(snapshot.source.created_at),
            snapshot.source.label,
        ),
    )
    active = has_existing_pr or bool(ordered)
    payload = copy.deepcopy(existing_payload if active else base_payload)
    winners: Dict[str, str] = {}
    changed_by_source: Dict[str, List[str]] = {}
    for snapshot in ordered:
        source = snapshot.source
        changed = changed_tools(snapshot.before, snapshot.after)
        changed_by_source[source.label] = changed
        for tool in changed:
            if tool in snapshot.after:
                payload[tool] = copy.deepcopy(snapshot.after[tool])
            else:
                payload.pop(tool, None)
            winners[tool] = source.label

    source_prs = tuple(
        snapshot.source.pr
        for snapshot in ordered
        if snapshot.source.pr is not None
        and changed_by_source[snapshot.source.label]
        and snapshot.source.pr.consolidatable(target_file, icons_prefix)
    )
    webapps = None
    if generated_webapps is not None:
        webapps = select_available_webapps(generated_webapps, base_webapps, payload)
    webapps_changed = webapps is not None and webapps != base_webapps
    active = active or webapps_changed
    should_have_pr = active and (payload != base_payload or webapps_changed)
    needs_branch_push = should_have_pr and (
        not has_existing_pr
        or payload != existing_payload
        or existing_has_non_target_files
        or existing_branch_outdated
        or (webapps is not None and webapps != existing_webapps)
    )
    return ConsolidationPlan(
        sources=tuple(snapshot.source for snapshot in ordered),
        payload=payload,
        winners=winners,
        source_prs=source_prs,
        active=active,
        should_have_pr=should_have_pr,
        needs_branch_push=needs_branch_push,
        webapps=webapps,
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True, help="owner/repo")
    parser.add_argument(
        "--api-url", default=os.environ.get("GITHUB_API_URL", "https://api.github.com")
    )
    parser.add_argument("--base-ref", default="main")
    parser.add_argument("--target-file", default="neurodesk/apps.json")
    parser.add_argument(
        "--webapps-file",
        help="Generate this webapp catalog alongside apps.json on the same branch.",
    )
    parser.add_argument("--consolidated-branch", default="bot/appsjson-consolidated")
    parser.add_argument(
        "--source-branch",
        default="update-apps-json",
        help=(
            "PR-less branch that the neurocontainers release automation "
            "force-pushes; consumed as a queue source when it exists."
        ),
    )
    parser.add_argument(
        "--merge-consolidated",
        action="store_true",
        help="Squash-merge the consolidated PR via the REST API at the end of the run.",
    )
    parser.add_argument(
        "--merge-method",
        choices=["merge", "squash", "rebase"],
        default="squash",
    )
    parser.add_argument(
        "--neurocontainers-path",
        type=Path,
        default=Path("neurocontainers"),
        help="Path to a checkout of NeuroDesk/neurocontainers used for icon sync.",
    )
    parser.add_argument(
        "--icons-dir",
        type=Path,
        default=Path("neurodesk/icons"),
        help="Directory where decoded PNG icons are stored.",
    )
    parser.add_argument(
        "--skip-icon-sync",
        action="store_true",
        help="Do not sync recipe icons into the consolidated branch.",
    )
    return parser.parse_args()


def run_git(args: List[str], check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(["git", *args], text=True, capture_output=True)
    if check and result.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed with code {result.returncode}:\n"
            f"stdout:\n{result.stdout}\n"
            f"stderr:\n{result.stderr}"
        )
    return result


def branch_needs_refresh(base_ref: str, branch_ref: str) -> bool:
    result = run_git(["merge-base", "--is-ancestor", base_ref, branch_ref], check=False)
    if result.returncode not in (0, 1):
        raise RuntimeError(
            f"Cannot compare {base_ref} with {branch_ref}: {result.stderr.strip()}"
        )
    return result.returncode == 1


def require_token() -> str:
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        raise RuntimeError("GITHUB_TOKEN is required")
    return token


def _parse_retry_after(value: str) -> Optional[float]:
    stripped = value.strip()
    try:
        seconds = float(stripped)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(stripped)
        except (TypeError, ValueError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _retry_delay_seconds(
    exc: HTTPError, attempt: int, base_delay: float
) -> Optional[float]:
    """Return how long to sleep before retrying, or None to abort retries."""
    backoff = min(
        base_delay * (2 ** (attempt - 1)), GITHUB_REQUEST_MAX_RETRY_DELAY_SECONDS
    )
    retry_after = exc.headers.get("Retry-After") if exc.headers else None
    if retry_after is not None:
        parsed = _parse_retry_after(retry_after)
        if parsed is not None:
            if parsed > GITHUB_REQUEST_MAX_RETRY_DELAY_SECONDS:
                return None
            return max(parsed, backoff)
    return backoff


def github_request(
    method: str,
    api_url: str,
    path: str,
    token: str,
    query: Optional[Dict[str, Any]] = None,
    payload: Optional[Dict[str, Any]] = None,
    *,
    attempts: int = GITHUB_REQUEST_MAX_ATTEMPTS,
    retry_delay_seconds: float = GITHUB_REQUEST_RETRY_DELAY_SECONDS,
    timeout_seconds: float = GITHUB_REQUEST_TIMEOUT_SECONDS,
) -> Any:
    url = f"{api_url.rstrip('/')}{path}"
    if query:
        url = f"{url}?{urlencode(query, doseq=True)}"

    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")

    upper_method = method.upper()
    max_attempts = max(1, attempts) if upper_method in RETRYABLE_HTTP_METHODS else 1

    for attempt in range(1, max_attempts + 1):
        req = Request(
            url,
            method=upper_method,
            data=data,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urlopen(req, timeout=timeout_seconds) as resp:
                body = resp.read().decode("utf-8")
                if not body:
                    return None
                return json.loads(body)
        except HTTPError as exc:
            if attempt == max_attempts or exc.code not in RETRYABLE_HTTP_STATUS_CODES:
                raise
            delay = _retry_delay_seconds(exc, attempt, retry_delay_seconds)
            if delay is None:
                raise
            exc.close()
            print(
                f"WARNING: GitHub API {upper_method} {path} failed with HTTP "
                f"{exc.code} (attempt {attempt}/{max_attempts}); retrying in "
                f"{delay:.1f}s",
                file=sys.stderr,
            )
            time.sleep(delay)
        except TRANSIENT_REQUEST_ERRORS as exc:
            if attempt == max_attempts or (
                isinstance(exc, URLError)
                and isinstance(exc.reason, ssl.SSLCertVerificationError)
            ):
                raise
            delay = min(
                retry_delay_seconds * (2 ** (attempt - 1)),
                GITHUB_REQUEST_MAX_RETRY_DELAY_SECONDS,
            )
            print(
                f"WARNING: GitHub API {upper_method} {path} failed with {exc} "
                f"(attempt {attempt}/{max_attempts}); retrying in {delay:.1f}s",
                file=sys.stderr,
            )
            time.sleep(delay)


def github_paginated_get(
    api_url: str,
    path: str,
    token: str,
    query: Optional[Dict[str, Any]] = None,
) -> List[Any]:
    items: List[Any] = []
    page = 1
    while True:
        page_query = dict(query or {})
        page_query.update({"per_page": 100, "page": page})
        chunk = github_request("GET", api_url, path, token, query=page_query)
        if not chunk:
            break
        items.extend(chunk)
        if len(chunk) < 100:
            break
        page += 1
    return items


def list_open_pull_requests(
    api_url: str, repo: str, token: str
) -> List[Dict[str, Any]]:
    prs = github_paginated_get(
        api_url,
        f"/repos/{repo}/pulls",
        token,
        query={"state": "open", "sort": "created", "direction": "asc"},
    )
    prs.sort(key=lambda pr: (pr["created_at"], pr["number"]))
    return prs


def list_pull_request_files(
    api_url: str, repo: str, pr_number: int, token: str
) -> List[str]:
    files = github_paginated_get(
        api_url,
        f"/repos/{repo}/pulls/{pr_number}/files",
        token,
    )
    return [item["filename"] for item in files]


def find_open_head_pr(
    api_url: str,
    repo: str,
    owner: str,
    head_branch: str,
    base_ref: str,
    token: str,
) -> Optional[Dict[str, Any]]:
    prs = github_request(
        "GET",
        api_url,
        f"/repos/{repo}/pulls",
        token,
        query={
            "state": "open",
            "head": f"{owner}:{head_branch}",
            "base": base_ref,
            "per_page": 1,
        },
    )
    if prs:
        return prs[0]
    return None


def read_json_from_git(ref: str, path: str) -> Dict[str, Any]:
    result = run_git(["show", f"{ref}:{path}"], check=False)
    if result.returncode != 0:
        return {}
    payload = result.stdout.strip()
    if not payload:
        return {}
    parsed = json.loads(payload)
    if not isinstance(parsed, dict):
        raise RuntimeError(f"Expected top-level JSON object in {path} at {ref}")
    return parsed


def parse_timestamp(value: str) -> datetime:
    """Normalise GitHub API and ``git log %cI`` timestamps for ordering."""
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def changed_tools(before: Dict[str, Any], after: Dict[str, Any]) -> List[str]:
    keys = set(before.keys()) | set(after.keys())
    changed = [tool for tool in keys if before.get(tool) != after.get(tool)]
    changed.sort()
    return changed


def rebase_tool_delta(
    base: Dict[str, Any], before: Dict[str, Any], after: Dict[str, Any]
) -> Dict[str, Any]:
    """Carry queued tool edits and deletions onto the current base catalog."""
    payload = copy.deepcopy(base)
    for tool in changed_tools(before, after):
        if tool in after:
            payload[tool] = copy.deepcopy(after[tool])
        else:
            payload.pop(tool, None)
    return payload


def sort_top_level_keys(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Return ``payload`` with only its top-level (tool) keys sorted.

    The neurocontainers release generator emits tools in alphabetical order but
    preserves each tool's field order (e.g. ``version``/``exec``/``apptainer_args``
    and ``apps``/``categories``). Sorting recursively (``sort_keys=True``) would
    reorder those nested fields and reintroduce churn against the generator's
    output, so we canonicalise only the top level. New tools added during
    consolidation land as appended keys; sorting here puts them in their
    alphabetical place so this repo's apps.json stays byte-compatible with the
    generator and generator PRs show real changes only.
    """
    return {key: payload[key] for key in sorted(payload)}


def write_json(path: str, payload: Dict[str, Any], indent: int = 4) -> None:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    # No trailing newline: the neurocontainers generator emits the file with a
    # bare ``json.dump(..., indent=4)`` and gates its PRs on ``git diff --quiet``,
    # so matching it byte-for-byte (top-level sorted, no final newline) is what
    # keeps generator PRs free of reorder/newline-only churn.
    out.write_text(
        json.dumps(sort_top_level_keys(payload), indent=indent), encoding="utf-8"
    )


def render_appsjson_diff(
    target_file: str,
    base_payload: Dict[str, Any],
    consolidated_payload: Dict[str, Any],
    indent: int = 4,
) -> str:
    # Match write_json's canonical form (top-level keys sorted, no trailing
    # newline) so the diff shown in the PR body reflects what is actually
    # committed to the consolidated branch.
    base_text = json.dumps(sort_top_level_keys(base_payload), indent=indent)
    consolidated_text = json.dumps(
        sort_top_level_keys(consolidated_payload), indent=indent
    )
    diff_lines = difflib.unified_diff(
        base_text.splitlines(),
        consolidated_text.splitlines(),
        fromfile=f"a/{target_file}",
        tofile=f"b/{target_file}",
        lineterm="",
    )
    return "\n".join(diff_lines)


def truncate_diff(diff_text: str, max_chars: int) -> tuple[str, bool]:
    if len(diff_text) <= max_chars:
        return diff_text, False

    if max_chars < 100:
        return diff_text[:max_chars], True

    clipped = diff_text[: max_chars - 40]
    if "\n" in clipped:
        clipped = clipped.rsplit("\n", 1)[0]
    return f"{clipped}\n... (diff truncated)", True


def build_consolidation_pr_body(
    base_ref: str,
    target_file: str,
    sources: Sequence[QueueSource],
    applied_tools: Dict[str, str],
    closed_prs: Sequence[PullRequest],
    should_have_consolidated_pr: bool,
    appsjson_diff: str,
    webapps_diff: str = "",
) -> str:
    lines: List[str] = []
    lines.append("# apps.json Queue Consolidation")
    lines.append("")
    lines.append(f"Base branch: `{base_ref}`")
    lines.append(f"Target file: `{target_file}`")
    lines.append("")

    lines.append("## Source Processing Order")
    if sources:
        for source in sources:
            lines.append(f"- {source.label} ({source.created_at}): {source.title}")
    else:
        lines.append("- No pending sources currently modify `neurodesk/apps.json`.")

    lines.append("")
    lines.append("## Final Tool Winners")
    if applied_tools:
        for tool in sorted(applied_tools.keys()):
            lines.append(f"- `{tool}` -> {applied_tools[tool]}")
    else:
        lines.append("- No tool-level changes were applied.")

    lines.append("")
    lines.append("## Source PRs Closed By Consolidation")
    if closed_prs:
        for pr in closed_prs:
            lines.append(f"- #{pr.number}: {pr.title}")
    else:
        lines.append("- None")

    lines.append("")
    lines.append("## Consolidated PR State")
    if should_have_consolidated_pr:
        lines.append(
            "- A consolidated PR is required because queue output differs from `main`."
        )
    else:
        lines.append("- No consolidated PR is required (queue output matches `main`).")

    lines.append("")
    lines.append("## Proposed `apps.json` Changes")
    if appsjson_diff:
        diff_for_body, is_truncated = truncate_diff(
            appsjson_diff, MAX_PR_BODY_DIFF_CHARS
        )
        lines.append("```diff")
        lines.append(diff_for_body)
        lines.append("```")
        if is_truncated:
            lines.append("")
            lines.append(
                "_Diff truncated in PR body due to size. Full latest diff is posted in a PR comment._"
            )
    else:
        lines.append("- No net changes.")

    if webapps_diff:
        lines.extend(
            [
                "",
                "## Proposed webapp changes",
                "Webapp versions are selected against the catalog in this PR.",
                "```diff",
                truncate_diff(webapps_diff, MAX_PR_BODY_DIFF_CHARS)[0],
                "```",
            ]
        )
    return "\n".join(lines) + "\n"


def stage_and_push_branch(
    base_ref: str,
    head_branch: str,
    files: Iterable[str],
    commit_message: str,
) -> bool:
    run_git(["config", "user.name", "github-actions[bot]"])
    run_git(
        [
            "config",
            "user.email",
            "41898282+github-actions[bot]@users.noreply.github.com",
        ]
    )

    run_git(["checkout", "-B", head_branch, f"refs/remotes/origin/{base_ref}"])
    run_git(["add", *files])

    diff_check = run_git(["diff", "--cached", "--quiet"], check=False)
    if diff_check.returncode == 0:
        return False

    run_git(["commit", "-m", commit_message])
    run_git(["push", "--force", "origin", f"HEAD:{head_branch}"])
    return True


def sync_consolidated_icons(
    neurocontainers_path: Path,
    icons_dir: Path,
    apps_json_path: str,
) -> List[str]:
    """Decode any missing recipe icons for the consolidated apps.json.

    Returns the repository-relative paths of newly written icon files so they
    can be staged alongside apps.json on the consolidated branch. A failure
    here (e.g. a malformed upstream icon) is logged but never blocks apps.json
    consolidation; the icon-coverage test will surface a still-missing icon on
    the consolidated PR.
    """
    recipes_path = neurocontainers_path / "recipes"
    if not recipes_path.is_dir():
        print(
            f"WARNING: {recipes_path} not found; skipping inline icon sync",
            file=sys.stderr,
        )
        return []

    try:
        result = sync_icons(
            neurocontainers_path=neurocontainers_path,
            icons_dir=icons_dir,
            apps_json_path=Path(apps_json_path),
        )
    except Exception as exc:  # noqa: BLE001 - a bad recipe icon must not block apps.json
        print(f"WARNING: inline icon sync failed: {exc}", file=sys.stderr)
        return []

    for written in result.written_icons:
        print(f"Synced icon: {written}")
    for build_file in result.unsupported_icons:
        print(f"WARNING: unsupported icon data URI in {build_file}", file=sys.stderr)
    return [str(path) for path in result.written_icons]


def upsert_consolidated_pr(
    api_url: str,
    repo: str,
    owner: str,
    token: str,
    base_ref: str,
    head_branch: str,
    should_exist: bool,
    title: str,
    body: str,
) -> Optional[int]:
    existing = find_open_head_pr(api_url, repo, owner, head_branch, base_ref, token)

    if not should_exist:
        if existing:
            github_request(
                "PATCH",
                api_url,
                f"/repos/{repo}/pulls/{existing['number']}",
                token,
                payload={"state": "closed"},
            )
        return None

    if existing:
        github_request(
            "PATCH",
            api_url,
            f"/repos/{repo}/pulls/{existing['number']}",
            token,
            payload={"title": title, "body": body},
        )
        return int(existing["number"])

    created = github_request(
        "POST",
        api_url,
        f"/repos/{repo}/pulls",
        token,
        payload={
            "title": title,
            "head": head_branch,
            "base": base_ref,
            "body": body,
            "maintainer_can_modify": True,
        },
    )
    return int(created["number"])


def post_consolidated_diff_comment(
    api_url: str,
    repo: str,
    token: str,
    consolidated_pr_number: int,
    target_file: str,
    appsjson_diff: str,
) -> str:
    diff_for_comment, is_truncated = truncate_diff(
        appsjson_diff, MAX_PR_COMMENT_DIFF_CHARS
    )
    lines: List[str] = []
    lines.append(DIFF_COMMENT_MARKER)
    lines.append("### Proposed `apps.json` changes")
    lines.append("")
    lines.append(f"Latest queue consolidation diff for `{target_file}`:")
    lines.append("")
    if diff_for_comment:
        lines.append("```diff")
        lines.append(diff_for_comment)
        lines.append("```")
        if is_truncated:
            lines.append("")
            lines.append("_Diff truncated due to GitHub comment size limits._")
    else:
        lines.append("- No net changes.")

    return upsert_marker_comment(
        api_url=api_url,
        repo=repo,
        token=token,
        pr_number=consolidated_pr_number,
        marker=DIFF_COMMENT_MARKER,
        comment_body="\n".join(lines),
    )


def upsert_marker_comment(
    api_url: str,
    repo: str,
    token: str,
    pr_number: int,
    marker: str,
    comment_body: str,
) -> str:
    """Create or update the single PR comment identified by ``marker``."""
    existing_comments = github_paginated_get(
        api_url,
        f"/repos/{repo}/issues/{pr_number}/comments",
        token,
    )
    for comment in reversed(existing_comments):
        body = comment.get("body") or ""
        if marker in body:
            if body == comment_body:
                return "unchanged"
            comment_id = comment.get("id")
            if comment_id is not None:
                github_request(
                    "PATCH",
                    api_url,
                    f"/repos/{repo}/issues/comments/{comment_id}",
                    token,
                    payload={"body": comment_body},
                )
                return "updated"
            break

    github_request(
        "POST",
        api_url,
        f"/repos/{repo}/issues/{pr_number}/comments",
        token,
        payload={"body": comment_body},
    )
    return "created"


def run_unit_tests_on_ref(ref: str) -> Optional[str]:
    """Run the unit tests on a detached worktree of ``ref``.

    Returns None when they pass, otherwise the tail of the pytest output.
    """
    with tempfile.TemporaryDirectory(prefix="appsjson-unit-tests-") as tmp:
        worktree = Path(tmp) / "worktree"
        run_git(["worktree", "add", "--detach", str(worktree), ref])
        try:
            result = subprocess.run(
                UNIT_TEST_COMMAND,
                cwd=worktree,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
        finally:
            run_git(["worktree", "remove", "--force", str(worktree)])

    print(result.stdout)
    if result.returncode == 0:
        return None
    return "\n".join(result.stdout.splitlines()[-MAX_UNIT_TEST_OUTPUT_LINES:])


def unit_test_failure_comment(ref: str, output: str) -> str:
    return "\n".join(
        [
            UNIT_TEST_COMMENT_MARKER,
            "### Merge blocked: unit tests failed",
            "",
            f"The queue did not merge this PR because `pytest` failed on `{ref}`. "
            "The next scheduled run retries the merge.",
            "",
            "```",
            output,
            "```",
        ]
    )


def close_consolidated_source_prs(
    api_url: str,
    repo: str,
    token: str,
    source_prs: Sequence[PullRequest],
) -> None:
    if not source_prs:
        return

    for pr in source_prs:
        github_request(
            "PATCH",
            api_url,
            f"/repos/{repo}/pulls/{pr.number}",
            token,
            payload={"state": "closed"},
        )


def find_merge_blocker(
    api_url: str, repo: str, token: str, pr_number: int, expected_head_sha: str
) -> Optional[str]:
    """Return why waiting cannot help this merge, or None to keep trying."""
    owner, name = repo.split("/", 1)
    try:
        response = github_request(
            "POST",
            api_url,
            "/graphql",
            token,
            payload={
                "query": MERGE_BLOCKER_QUERY,
                "variables": {"owner": owner, "name": name, "number": pr_number},
            },
        )
        pull = response["data"]["repository"]["pullRequest"]
        head_sha = pull["headRefOid"]
        rollup = pull["commits"]["nodes"][0]["commit"]["statusCheckRollup"] or {}
        checks = (rollup.get("contexts") or {}).get("nodes") or []
        failed = sorted(
            check["name"]
            for check in checks
            if check["isRequired"]
            and (check.get("result") or check.get("state")) in FAILED_CHECK_RESULTS
        )
    except (
        HTTPError,
        *TRANSIENT_REQUEST_ERRORS,
        KeyError,
        IndexError,
        TypeError,
        ValueError,
    ) as exc:
        print(f"WARNING: Cannot read the required checks: {exc!r}", file=sys.stderr)
        return None
    if head_sha != expected_head_sha:
        return f"head changed from {expected_head_sha} to {head_sha}"
    if failed:
        return f"required check failed: {', '.join(failed)}"
    return None


def merge_pull_request(
    api_url: str,
    repo: str,
    token: str,
    pr_number: int,
    merge_method: str,
    expected_head_sha: str,
    max_wait_seconds: float = MERGE_MAX_WAIT_SECONDS,
    retry_delay_seconds: float = MERGE_RETRY_DELAY_SECONDS,
) -> str:
    """Merge the tested commit of a PR via REST, waiting for its required checks.

    The consolidated branch is force-pushed moments before this call, so GitHub
    answers 405 while a required check runs or mergeability is not computed yet.
    Start no retry after ``max_wait_seconds``, and stop at once when a required check
    failed or the head is no longer ``expected_head_sha``. Failures are reported
    as a status string rather than raised, so consolidation output is preserved.
    """
    deadline = time.monotonic() + max_wait_seconds
    while True:
        try:
            result = github_request(
                "PUT",
                api_url,
                f"/repos/{repo}/pulls/{pr_number}/merge",
                token,
                payload={"merge_method": merge_method, "sha": expected_head_sha},
            )
            if not result.get("merged"):
                return f"failed ({result.get('message', 'merge was declined')})"
            return "merged"
        except HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8")
            except Exception:  # noqa: BLE001 - diagnostics only
                pass
            last_error = f"HTTP {exc.code} {detail}".strip()
            if exc.code == 409:
                # GitHub compared the head with the ``sha`` of this request.
                last_error = f"head is not {expected_head_sha}: {last_error}"
            if exc.code != 405:
                break
            blocker = find_merge_blocker(
                api_url, repo, token, pr_number, expected_head_sha
            )
            if blocker is not None:
                return f"failed ({blocker})"
            if time.monotonic() + retry_delay_seconds > deadline:
                last_error = f"gave up after {max_wait_seconds:.0f}s: {last_error}"
                break
            print(f"Waiting to merge PR #{pr_number}: {last_error}", flush=True)
            time.sleep(retry_delay_seconds)
        except TRANSIENT_REQUEST_ERRORS as exc:
            last_error = str(exc) or exc.__class__.__name__
            # The merge may have completed before the connection dropped;
            # confirm the PR's state so source PRs are closed if it landed.
            try:
                pr_state = github_request(
                    "GET",
                    api_url,
                    f"/repos/{repo}/pulls/{pr_number}",
                    token,
                )
            except (HTTPError, *TRANSIENT_REQUEST_ERRORS):
                pr_state = None
            if isinstance(pr_state, dict) and pr_state.get("merged"):
                return "merged"
            break
    return f"failed ({last_error})"


def main() -> int:
    args = parse_args()
    token = require_token()
    # Merging with the default GITHUB_TOKEN would not trigger the push
    # workflows on main (update-neurocontainers etc.), so merges use a PAT
    # supplied via MERGE_TOKEN when available.
    merge_token = os.environ.get("MERGE_TOKEN") or token

    owner = args.repo.split("/", 1)[0]
    icons_prefix = f"{args.icons_dir.as_posix()}/"

    run_git(
        [
            "fetch",
            "--no-tags",
            "origin",
            f"+refs/heads/{args.base_ref}:refs/remotes/origin/{args.base_ref}",
        ]
    )

    open_prs_raw = list_open_pull_requests(args.api_url, args.repo, token)

    relevant_prs: List[PullRequest] = []
    source_branch_covered_by_pr = False
    for pr in open_prs_raw:
        head_repo = (pr.get("head") or {}).get("repo") or {}
        head_ref = (pr.get("head") or {}).get("ref")
        if (
            head_repo.get("full_name", "").lower() == args.repo.lower()
            and head_ref == args.consolidated_branch
        ):
            continue

        files = list_pull_request_files(
            args.api_url, args.repo, int(pr["number"]), token
        )
        if args.target_file not in files:
            continue
        if (
            head_repo.get("full_name", "").lower() == args.repo.lower()
            and head_ref == args.source_branch
        ):
            source_branch_covered_by_pr = True
        relevant_prs.append(
            PullRequest(
                number=int(pr["number"]),
                created_at=pr["created_at"],
                title=pr["title"],
                html_url=pr["html_url"],
                files=files,
            )
        )

    relevant_prs.sort(key=lambda pr: (pr.created_at, pr.number))

    sources: List[QueueSource] = [
        QueueSource(
            created_at=pr.created_at,
            ref=f"refs/remotes/origin/pr/{pr.number}",
            label=f"#{pr.number}",
            title=pr.title,
            pr=pr,
        )
        for pr in relevant_prs
    ]

    # The neurocontainers release automation force-pushes a PR-less branch;
    # consume it as a queue source unless an open PR already tracks it.
    if args.source_branch and not source_branch_covered_by_pr:
        source_branch_ref = f"refs/remotes/origin/{args.source_branch}"
        fetched = run_git(
            [
                "fetch",
                "--no-tags",
                "origin",
                f"+refs/heads/{args.source_branch}:{source_branch_ref}",
            ],
            check=False,
        )
        if fetched.returncode == 0:
            commit_date = run_git(
                ["log", "-1", "--format=%cI", source_branch_ref]
            ).stdout.strip()
            sources.append(
                QueueSource(
                    created_at=commit_date,
                    ref=source_branch_ref,
                    label=f"branch `{args.source_branch}`",
                    title="neurocontainers release automation branch",
                )
            )

    sources.sort(key=lambda source: (parse_timestamp(source.created_at), source.label))

    base_ref = f"refs/remotes/origin/{args.base_ref}"
    base_payload = read_json_from_git(base_ref, args.target_file)
    base_webapps = (
        read_json_from_git(base_ref, args.webapps_file) if args.webapps_file else None
    )
    existing_webapps = base_webapps
    existing_consolidated_pr = find_open_head_pr(
        args.api_url,
        args.repo,
        owner,
        args.consolidated_branch,
        args.base_ref,
        token,
    )

    existing_consolidated_payload: Dict[str, Any] = copy.deepcopy(base_payload)
    existing_consolidated_has_non_target_files = False
    existing_branch_outdated = False
    if existing_consolidated_pr is not None:
        existing_pr_files = list_pull_request_files(
            args.api_url,
            args.repo,
            int(existing_consolidated_pr["number"]),
            token,
        )
        # Icons synced alongside apps.json are expected on the consolidated
        # branch and must not be treated as stray files that force a re-push.
        existing_consolidated_has_non_target_files = any(
            file_path not in {args.target_file, args.webapps_file}
            and not file_path.startswith(icons_prefix)
            for file_path in existing_pr_files
        )

        consolidated_ref = f"refs/remotes/origin/{args.consolidated_branch}"
        fetch_consolidated = run_git(
            [
                "fetch",
                "--no-tags",
                "origin",
                f"+refs/heads/{args.consolidated_branch}:{consolidated_ref}",
            ],
            check=False,
        )
        if fetch_consolidated.returncode == 0:
            if args.webapps_file:
                existing_webapps = read_json_from_git(
                    consolidated_ref, args.webapps_file
                )
            existing_branch_outdated = branch_needs_refresh(base_ref, consolidated_ref)
            existing_consolidated_payload = read_json_from_git(
                consolidated_ref, args.target_file
            )
            if existing_branch_outdated:
                merge_base = run_git(
                    ["merge-base", base_ref, consolidated_ref]
                ).stdout.strip()
                existing_consolidated_payload = rebase_tool_delta(
                    base_payload,
                    read_json_from_git(merge_base, args.target_file),
                    existing_consolidated_payload,
                )

    snapshots: List[SourceSnapshot] = []
    for source in sources:
        if source.pr is not None:
            run_git(
                [
                    "fetch",
                    "--no-tags",
                    "origin",
                    f"+refs/pull/{source.pr.number}/head:{source.ref}",
                ]
            )
        merge_base = run_git(["merge-base", base_ref, source.ref]).stdout.strip()
        snapshots.append(
            SourceSnapshot(
                source=source,
                before=read_json_from_git(merge_base, args.target_file),
                after=read_json_from_git(source.ref, args.target_file),
            )
        )

    plan = build_consolidation_plan(
        base_payload=base_payload,
        existing_payload=existing_consolidated_payload,
        snapshots=snapshots,
        has_existing_pr=existing_consolidated_pr is not None,
        existing_has_non_target_files=existing_consolidated_has_non_target_files,
        target_file=args.target_file,
        icons_prefix=icons_prefix,
        existing_branch_outdated=existing_branch_outdated,
        base_webapps=base_webapps,
        existing_webapps=existing_webapps,
        generated_webapps=(
            generate_webapps(args.neurocontainers_path) if args.webapps_file else None
        ),
    )
    write_json(args.target_file, plan.payload)
    webapps_diff = ""
    if plan.webapps is not None:
        write_json(args.webapps_file, plan.webapps, indent=2)
        webapps_diff = render_appsjson_diff(
            args.webapps_file, base_webapps, plan.webapps, indent=2
        )

    appsjson_diff = render_appsjson_diff(
        args.target_file,
        base_payload,
        plan.payload,
    )
    pr_body = build_consolidation_pr_body(
        args.base_ref,
        args.target_file,
        plan.sources,
        plan.winners,
        plan.source_prs,
        plan.should_have_pr,
        appsjson_diff,
        webapps_diff,
    )

    synced_icon_files: List[str] = []
    if plan.needs_branch_push:
        if not args.skip_icon_sync:
            synced_icon_files = sync_consolidated_icons(
                neurocontainers_path=args.neurocontainers_path,
                icons_dir=args.icons_dir,
                apps_json_path=args.target_file,
            )
        stage_and_push_branch(
            base_ref=args.base_ref,
            head_branch=args.consolidated_branch,
            files=[
                args.target_file,
                *([args.webapps_file] if args.webapps_file else []),
                *synced_icon_files,
            ],
            commit_message="Consolidate pending neurodesk/apps.json updates",
        )

    consolidated_pr_title = "Consolidate pending app and webapp updates"
    consolidated_pr_number = upsert_consolidated_pr(
        api_url=args.api_url,
        repo=args.repo,
        owner=owner,
        token=token,
        base_ref=args.base_ref,
        head_branch=args.consolidated_branch,
        should_exist=plan.should_have_pr,
        title=consolidated_pr_title,
        body=pr_body,
    )

    diff_comment_status = "n/a"
    if consolidated_pr_number is not None:
        diff_comment_status = post_consolidated_diff_comment(
            api_url=args.api_url,
            repo=args.repo,
            token=token,
            consolidated_pr_number=consolidated_pr_number,
            target_file=args.target_file,
            appsjson_diff=appsjson_diff,
        )

    merge_status: Optional[str] = None
    unit_test_failure: Optional[str] = None
    if args.merge_consolidated and consolidated_pr_number is not None:
        consolidated_ref = f"refs/remotes/origin/{args.consolidated_branch}"
        run_git(
            [
                "fetch",
                "--no-tags",
                "origin",
                f"+refs/heads/{args.consolidated_branch}:{consolidated_ref}",
            ]
        )
        consolidated_sha = run_git(["rev-parse", consolidated_ref]).stdout.strip()
        unit_test_failure = run_unit_tests_on_ref(consolidated_ref)

    if unit_test_failure is not None:
        merge_status = "blocked (unit tests failed)"
        upsert_marker_comment(
            api_url=args.api_url,
            repo=args.repo,
            token=token,
            pr_number=consolidated_pr_number,
            marker=UNIT_TEST_COMMENT_MARKER,
            comment_body=unit_test_failure_comment(
                args.consolidated_branch, unit_test_failure
            ),
        )
        print(
            f"ERROR: Unit tests failed on {args.consolidated_branch}; "
            f"not merging consolidated PR #{consolidated_pr_number}",
            file=sys.stderr,
        )
    elif args.merge_consolidated and consolidated_pr_number is not None:
        merge_status = merge_pull_request(
            api_url=args.api_url,
            repo=args.repo,
            token=merge_token,
            pr_number=consolidated_pr_number,
            merge_method=args.merge_method,
            expected_head_sha=consolidated_sha,
        )

    # Only close source PRs once their changes have actually landed on main:
    # either the consolidated PR merged in this run, or the queue output
    # already matches main. Otherwise leave them open for the next
    # scheduled merge run.
    sources_landed = plan.sources_landed(merge_status)
    if sources_landed:
        close_consolidated_source_prs(
            api_url=args.api_url,
            repo=args.repo,
            token=token,
            source_prs=plan.source_prs,
        )

    print("Consolidation summary:")
    print(f"- Queue sources: {[source.label for source in plan.sources]}")
    print(f"- Consolidated tools: {len(plan.winners)}")
    print(
        "- Source PRs closed: "
        f"{[pr.number for pr in plan.source_prs] if sources_landed else '[] (pending merge)'}"
    )
    print(f"- Consolidated PR number: {consolidated_pr_number}")
    print(f"- Consolidated branch pushed: {'yes' if plan.needs_branch_push else 'no'}")
    print(f"- Icons synced inline: {len(synced_icon_files)}")
    print(
        "- Existing consolidated PR had non-target files: "
        f"{'yes' if existing_consolidated_has_non_target_files else 'no'}"
    )
    print(f"- Consolidated PR diff comment: {diff_comment_status}")
    if args.merge_consolidated:
        print(f"- Consolidated PR merge: {merge_status or 'n/a'}")

    if merge_status not in (None, "merged"):
        message = " ".join(
            f"PR #{consolidated_pr_number} was not merged: {merge_status}".split()
        )
        # A workflow command ends at the line end and decodes "%" sequences.
        print(f"::error::{message.replace('%', '%25')}")
        return 1
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise
