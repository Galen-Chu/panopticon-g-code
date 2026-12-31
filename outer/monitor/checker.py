"""
Outer Axis — G-Code Ecosystem Health Monitor · 生態系統健康監控

Monitors the health of the ecosystem repositories via the GitHub API:
repository metadata plus CI/CD (workflow run) health.
Part of the Panopticon G-Code dual-axis awareness system.
"""

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

try:
    import requests
except ImportError:
    requests = None

# Ecosystem repositories: the G-Code family (*-g-code) only — other
# projects are deliberately out of scope for monitoring and alerts.
# Override with a comma-separated PANOPTICON_REPOS environment variable.
G_CODE_REPOS = [
    "spiritual-g-code",
    "sync-g-code",
    "psychological-g-code",
    "physiological-g-code",
    "program-g-code",
    "skill-g-code",
    "spec-g-code",
    "sanctuary-g-code",
    "specimen-g-code",
    "panopticon-g-code",
]

GITHUB_USER = "Galen-Chu"
MONITOR_DIR = Path(__file__).parent.parent.parent / "data" / "monitor"

# CI health = "is any workflow broken *right now*": per workflow, only the
# latest decisive run on the default branch counts. A failure that was
# fixed by a later green run is history, not an anomaly — counting
# failures in a fixed-size window kept fixed (and idle) repos red for weeks.
CI_SCAN_RUNS = 50  # recent completed runs scanned to find each workflow's latest
CI_EVENTS = {"push", "schedule", "workflow_dispatch"}  # PR/dependabot runs excluded
CI_FAILED_CONCLUSIONS = {"failure", "timed_out", "startup_failure"}
CI_DECISIVE_CONCLUSIONS = CI_FAILED_CONCLUSIONS | {"success"}  # cancelled/skipped ignored

# Issues carrying a label with this prefix are Panopticon's own (alert
# tracking / self-watch) and must not count toward "too many open issues".
OWN_LABEL_PREFIX = "panopticon-"

# Rate limits / server errors worth retrying. GitHub's secondary rate
# limit answers 403 with a Retry-After header, which we honor.
RETRYABLE_CODES = {403, 429, 500, 502, 503, 504}
MAX_ATTEMPTS = 3
BASE_BACKOFF_SECONDS = 5

# Repos are checked in parallel; 5 workers × 4 calls each keeps us far
# below rate limits while keeping the run short.
MAX_PARALLEL_CHECKS = 5


def _api_headers() -> dict:
    """Auth headers when GITHUB_TOKEN is present (raises rate limit 60/h → 1000/h)."""
    token = os.environ.get("GITHUB_TOKEN", "")
    if token:
        return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    return {"Accept": "application/vnd.github+json"}


def _retry_delay(response, attempt: int) -> float:
    """Seconds to wait before the next attempt: Retry-After if GitHub sent
    one, otherwise linear backoff."""
    value = response.headers.get("Retry-After", "")
    try:
        return max(float(value), 1.0)
    except (TypeError, ValueError):
        return BASE_BACKOFF_SECONDS * attempt


def _api_get(url: str, params: dict = None):
    """GET a GitHub API URL with retry/backoff on rate limits and 5xx.

    Returns the last response even if it is still failing, so callers can
    degrade through their normal error handling instead of crashing the run.
    """
    response = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        response = requests.get(url, timeout=10, headers=_api_headers(), params=params)
        if response.status_code not in RETRYABLE_CODES or attempt == MAX_ATTEMPTS:
            return response
        delay = _retry_delay(response, attempt)
        print(
            f"  ⚠ HTTP {response.status_code} — retry {attempt}/{MAX_ATTEMPTS - 1} in {delay:.0f}s"
        )
        time.sleep(delay)
    return response


def _utcnow() -> datetime:
    return datetime.now(UTC)


def check_repo_health(repo_name: str) -> dict:
    """Check a single repository's health via the GitHub API."""
    if requests is None:
        return {"repo": repo_name, "status": "error", "message": "requests not installed"}

    url = f"https://api.github.com/repos/{GITHUB_USER}/{repo_name}"
    try:
        response = _api_get(url)
        if response.status_code == 200:
            data = response.json()
            return {
                "repo": repo_name,
                "status": "healthy",
                "stars": data.get("stargazers_count", 0),
                "open_issues": data.get("open_issues_count", 0),
                "last_push": data.get("pushed_at", ""),
                "default_branch": data.get("default_branch", "main"),
                "size_kb": data.get("size", 0),
            }
        elif response.status_code == 404:
            return {"repo": repo_name, "status": "not_found"}
        else:
            return {"repo": repo_name, "status": "error", "code": response.status_code}
    except requests.RequestException as e:
        return {"repo": repo_name, "status": "error", "message": str(e)}


def _active_workflow_ids(actions_url: str):
    """IDs of the repo's active workflows, or None when unknown.

    Runs of deleted/disabled workflows would otherwise keep a stale
    failure "latest" forever. Unknown → no filtering (degrade open).
    """
    try:
        response = _api_get(f"{actions_url}/workflows", params={"per_page": 100})
    except requests.RequestException:
        return None
    if response.status_code != 200:
        return None
    workflows = response.json().get("workflows", [])
    active = {w.get("id") for w in workflows if w.get("state") == "active"}
    return active or None


def check_workflow_health(repo_name: str, branch: str = "main") -> dict:
    """Check CI/CD health: is the latest run of any workflow failing?

    Only default-branch runs from push / schedule / workflow_dispatch
    count; per workflow, the newest success-or-failure run decides.
    """
    if requests is None:
        return {"repo": repo_name, "status": "unavailable", "message": "requests not installed"}

    actions_url = f"https://api.github.com/repos/{GITHUB_USER}/{repo_name}/actions"
    try:
        response = _api_get(
            f"{actions_url}/runs",
            params={"per_page": CI_SCAN_RUNS, "status": "completed", "branch": branch},
        )
        if response.status_code != 200:
            return {"repo": repo_name, "status": "unavailable", "code": response.status_code}
        runs = response.json().get("workflow_runs", [])
        active_ids = _active_workflow_ids(actions_url)

        latest = {}
        for run in sorted(runs, key=lambda r: r.get("created_at", ""), reverse=True):
            if run.get("event") not in CI_EVENTS:
                continue
            if run.get("conclusion") not in CI_DECISIVE_CONCLUSIONS:
                continue
            workflow_id = run.get("workflow_id")
            if active_ids is not None and workflow_id is not None and workflow_id not in active_ids:
                continue
            latest.setdefault(workflow_id or run.get("name", "?"), run)

        failing = [
            {
                "workflow": run.get("name", "?"),
                "conclusion": run.get("conclusion"),
                "created_at": run.get("created_at", ""),
                "url": run.get("html_url", ""),
            }
            for run in latest.values()
            if run.get("conclusion") in CI_FAILED_CONCLUSIONS
        ]
        return {
            "repo": repo_name,
            "status": "failing" if failing else "ok",
            "branch": branch,
            "checked_workflows": len(latest),
            "failing_workflows": failing,
        }
    except requests.RequestException as e:
        return {"repo": repo_name, "status": "unavailable", "message": str(e)}


def count_open_issues(repo_name: str):
    """Open issues that need a human: PRs and Panopticon's own issues excluded.

    The repo API's open_issues_count includes PRs (dependabot) and, for
    this repo, Panopticon's own alert issues — the alerter used to flag
    the noise it created itself. Returns None when the count is unknown.
    """
    if requests is None:
        return None
    url = f"https://api.github.com/repos/{GITHUB_USER}/{repo_name}/issues"
    try:
        response = _api_get(url, params={"state": "open", "per_page": 100})
    except requests.RequestException:
        return None
    if response.status_code != 200:
        return None
    return sum(
        1
        for issue in response.json()
        if "pull_request" not in issue
        and not any(
            label.get("name", "").startswith(OWN_LABEL_PREFIX) for label in issue.get("labels", [])
        )
    )


def get_repo_list() -> list:
    """Repository list, overridable via PANOPTICON_REPOS (comma-separated)."""
    override = os.environ.get("PANOPTICON_REPOS", "").strip()
    if override:
        return [r.strip() for r in override.split(",") if r.strip()]
    return list(G_CODE_REPOS)


def _check_repo_full(repo_name: str) -> dict:
    """Metadata + human issue count + CI health for one repo (the unit of
    parallel work). open_issues is None when it could not be counted."""
    result = check_repo_health(repo_name)
    if result["status"] == "healthy":
        result["open_issues"] = count_open_issues(repo_name)
        result["ci"] = check_workflow_health(repo_name, result.get("default_branch") or "main")
    return result


def check_all_repos() -> list:
    """Check all ecosystem repositories (metadata + CI/CD health).

    Repos run through a small thread pool — sequential API calls used to
    dominate the runtime. Output order still follows the repo list.
    """
    repos = get_repo_list()
    with ThreadPoolExecutor(max_workers=MAX_PARALLEL_CHECKS) as pool:
        results = list(pool.map(_check_repo_full, repos))

    for result in results:
        status_icon = {"healthy": "✓", "not_found": "?", "error": "✗"}.get(result["status"], " ")
        ci = result.get("ci", {})
        ci_icon = {"failing": "⚡", "ok": "·"}.get(ci.get("status", ""), " ")
        print(
            f"  [{status_icon}{ci_icon}] {result['repo']}: {result['status']}"
            + (
                f" (CI: {len(ci.get('failing_workflows', []))}/"
                f"{ci.get('checked_workflows', '?')} workflows failing)"
                if ci
                else ""
            )
        )
    return results


HEALTH_SCHEMA_VERSION = 2


def _is_repo_healthy(result: dict) -> bool:
    """A repo counts as healthy only when reachable AND its CI is not failing."""
    return result.get("status") == "healthy" and result.get("ci", {}).get("status") != "failing"


def save_report(results: list) -> Path:
    """Save the health report to the data directory."""
    MONITOR_DIR.mkdir(parents=True, exist_ok=True)
    now = _utcnow()
    filepath = MONITOR_DIR / f"health_{now.strftime('%Y%m%d_%H%M%S')}.json"

    healthy_count = sum(1 for r in results if _is_repo_healthy(r))
    report = {
        "schema_version": HEALTH_SCHEMA_VERSION,
        "timestamp": now.isoformat(),
        "total_repos": len(results),
        "healthy": healthy_count,
        "issues": len(results) - healthy_count,
        "repo_errors": sum(1 for r in results if r.get("status") != "healthy"),
        "ci_failing": sum(1 for r in results if r.get("ci", {}).get("status") == "failing"),
        "repos": results,
    }

    filepath.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return filepath


def main():
    """CLI entry point."""
    import argparse
    import sys

    # Windows consoles often default to a legacy codepage (e.g. cp950) that
    # can't encode the status icons — degrade to '?' instead of crashing.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")

    parser = argparse.ArgumentParser(description="Panopticon Outer Axis — Ecosystem Monitor")
    parser.add_argument("--all", action="store_true", help="Check all ecosystem repos")
    parser.add_argument("--repo", type=str, help="Check a specific repo")
    parser.add_argument("--save", action="store_true", help="Save report to data directory")
    args = parser.parse_args()

    print(f"\n{'=' * 50}")
    print("  Panopticon Ecosystem Monitor")
    print(f"  {_utcnow().strftime('%Y-%m-%d %H:%M UTC')}")
    print(f"{'=' * 50}\n")

    if args.repo:
        result = _check_repo_full(args.repo)
        results = [result]
        print(f"  {result}")
    else:
        results = check_all_repos()

    healthy = sum(1 for r in results if _is_repo_healthy(r))
    ci_failing = sum(1 for r in results if r.get("ci", {}).get("status") == "failing")
    print(
        f"\n  Ecosystem health: {healthy}/{len(results)} repos healthy"
        + (f", {ci_failing} with failing CI" if ci_failing else "")
    )

    if args.save:
        filepath = save_report(results)
        print(f"  Report saved: {filepath}")

    print(f"\n{'=' * 50}\n")


if __name__ == "__main__":
    main()
