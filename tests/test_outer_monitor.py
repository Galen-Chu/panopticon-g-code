"""Tests for the Outer Axis ecosystem monitor."""

from unittest.mock import MagicMock, patch

from outer.monitor.checker import (
    G_CODE_REPOS,
    MAX_ATTEMPTS,
    check_all_repos,
    check_repo_health,
    check_workflow_health,
    count_open_issues,
)


class TestGCodeRepos:
    def test_all_repos_listed(self):
        assert len(G_CODE_REPOS) >= 8
        assert "panopticon-g-code" in G_CODE_REPOS
        assert "spiritual-g-code" in G_CODE_REPOS

    def test_only_g_code_family_monitored(self):
        assert all(r.endswith("-g-code") for r in G_CODE_REPOS)


class TestCheckRepoHealth:
    @patch("outer.monitor.checker.requests")
    def test_healthy_repo(self, mock_requests):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "stargazers_count": 1,
            "open_issues_count": 0,
            "pushed_at": "2026-08-17T00:00:00Z",
            "default_branch": "main",
            "size": 100,
        }
        mock_requests.get.return_value = mock_response

        result = check_repo_health("test-repo")
        assert result["status"] == "healthy"
        assert result["stars"] == 1

    @patch("outer.monitor.checker.requests")
    def test_not_found_repo(self, mock_requests):
        mock_response = MagicMock()
        mock_response.status_code = 404
        mock_requests.get.return_value = mock_response

        result = check_repo_health("nonexistent-repo")
        assert result["status"] == "not_found"


class TestRateLimitRetry:
    @patch("outer.monitor.checker.time")
    @patch("outer.monitor.checker.requests")
    def test_retries_on_429_then_succeeds(self, mock_requests, mock_time):
        limited = MagicMock()
        limited.status_code = 429
        limited.headers = {"Retry-After": "7"}
        ok = MagicMock()
        ok.status_code = 200
        ok.json.return_value = {
            "stargazers_count": 1,
            "open_issues_count": 0,
            "pushed_at": "2026-11-01T00:00:00Z",
            "default_branch": "main",
            "size": 100,
        }
        mock_requests.get.side_effect = [limited, ok]

        result = check_repo_health("test-repo")

        assert result["status"] == "healthy"
        assert mock_requests.get.call_count == 2
        mock_time.sleep.assert_called_once_with(7.0)  # honors Retry-After

    @patch("outer.monitor.checker.time")
    @patch("outer.monitor.checker.requests")
    def test_gives_up_after_max_attempts(self, mock_requests, mock_time):
        limited = MagicMock()
        limited.status_code = 429
        limited.headers = {}  # no Retry-After → linear backoff
        mock_requests.get.return_value = limited

        result = check_repo_health("test-repo")

        assert result["status"] == "error"
        assert result["code"] == 429
        assert mock_requests.get.call_count == MAX_ATTEMPTS

    @patch("outer.monitor.checker.requests")
    def test_404_is_not_retried(self, mock_requests):
        not_found = MagicMock()
        not_found.status_code = 404
        mock_requests.get.return_value = not_found

        result = check_repo_health("gone-repo")

        assert result["status"] == "not_found"
        assert mock_requests.get.call_count == 1


class TestParallelChecks:
    @patch("outer.monitor.checker.count_open_issues", return_value=0)
    @patch("outer.monitor.checker.check_workflow_health")
    @patch("outer.monitor.checker.check_repo_health")
    def test_all_repos_checked_in_list_order(self, mock_repo, mock_ci, _mock_issues, monkeypatch):
        monkeypatch.setenv("PANOPTICON_REPOS", "repo-a,repo-b,repo-c")
        mock_repo.side_effect = lambda name: {
            "repo": name,
            "status": "healthy",
            "open_issues": 0,
            "last_push": "",
        }
        mock_ci.return_value = {
            "repo": "?",
            "status": "ok",
            "checked_workflows": 1,
            "failing_workflows": [],
        }

        results = check_all_repos()

        assert [r["repo"] for r in results] == ["repo-a", "repo-b", "repo-c"]
        assert mock_repo.call_count == 3
        assert mock_ci.call_count == 3
        assert all(r["ci"]["status"] == "ok" for r in results)


def _resp(status_code=200, payload=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload if payload is not None else {}
    return resp


def _run(workflow_id, conclusion, day, event="push", name=None):
    return {
        "workflow_id": workflow_id,
        "name": name or f"wf-{workflow_id}",
        "status": "completed",
        "conclusion": conclusion,
        "event": event,
        "created_at": f"2026-11-{day:02d}T00:00:00Z",
        "html_url": f"https://github.com/x/actions/runs/{workflow_id}{day}",
    }


def _workflows(*ids, disabled=()):
    workflows = [{"id": i, "state": "active"} for i in ids]
    workflows += [{"id": i, "state": "disabled_manually"} for i in disabled]
    return _resp(200, {"workflows": workflows})


class TestWorkflowHealth:
    """CI is failing only when a workflow's latest decisive run failed."""

    @patch("outer.monitor.checker.requests")
    def test_failure_fixed_by_later_success_is_ok(self, mock_requests):
        runs = [_run(1, "success", 20), _run(1, "failure", 19), _run(1, "failure", 18)]
        mock_requests.get.side_effect = [_resp(200, {"workflow_runs": runs}), _workflows(1)]
        result = check_workflow_health("test-repo")
        assert result["status"] == "ok"
        assert result["checked_workflows"] == 1
        assert result["failing_workflows"] == []

    @patch("outer.monitor.checker.requests")
    def test_latest_failure_per_workflow_detected(self, mock_requests):
        runs = [
            _run(1, "success", 20),
            _run(2, "failure", 19, name="Deploy"),
            _run(2, "success", 18),
        ]
        mock_requests.get.side_effect = [_resp(200, {"workflow_runs": runs}), _workflows(1, 2)]
        result = check_workflow_health("test-repo")
        assert result["status"] == "failing"
        assert result["checked_workflows"] == 2
        assert [w["workflow"] for w in result["failing_workflows"]] == ["Deploy"]
        assert result["failing_workflows"][0]["url"].startswith("https://")

    @patch("outer.monitor.checker.requests")
    def test_cancelled_and_pr_runs_do_not_decide(self, mock_requests):
        runs = [
            _run(1, "cancelled", 21),  # not decisive → look further back
            _run(1, "failure", 20, event="pull_request"),  # PR runs excluded
            _run(1, "failure", 19),  # the real latest decisive run
        ]
        mock_requests.get.side_effect = [_resp(200, {"workflow_runs": runs}), _workflows(1)]
        result = check_workflow_health("test-repo")
        assert result["status"] == "failing"
        assert result["failing_workflows"][0]["created_at"].startswith("2026-11-19")

    @patch("outer.monitor.checker.requests")
    def test_disabled_workflow_ignored(self, mock_requests):
        runs = [_run(1, "success", 20), _run(9, "failure", 19)]
        mock_requests.get.side_effect = [
            _resp(200, {"workflow_runs": runs}),
            _workflows(1, disabled=(9,)),
        ]
        assert check_workflow_health("test-repo")["status"] == "ok"

    @patch("outer.monitor.checker.requests")
    def test_queries_default_branch_only(self, mock_requests):
        mock_requests.get.side_effect = [_resp(200, {"workflow_runs": []}), _workflows(1)]
        check_workflow_health("test-repo", branch="trunk")
        params = mock_requests.get.call_args_list[0].kwargs["params"]
        assert params["branch"] == "trunk"
        assert params["status"] == "completed"

    @patch("outer.monitor.checker.requests")
    def test_unknown_workflow_list_degrades_open(self, mock_requests):
        runs = [_run(1, "failure", 20)]
        mock_requests.get.side_effect = [_resp(200, {"workflow_runs": runs}), _resp(404)]
        assert check_workflow_health("test-repo")["status"] == "failing"

    @patch("outer.monitor.checker.requests")
    def test_api_error_is_unavailable(self, mock_requests):
        mock_requests.get.return_value = _resp(400)  # non-retryable
        result = check_workflow_health("test-repo")
        assert result["status"] == "unavailable"
        assert result["code"] == 400


class TestCountOpenIssues:
    @patch("outer.monitor.checker.requests")
    def test_excludes_prs_and_own_issues(self, mock_requests):
        mock_requests.get.return_value = _resp(
            200,
            [
                {"number": 1, "labels": []},
                {"number": 2, "labels": [{"name": "bug"}]},
                {"number": 3, "labels": [], "pull_request": {}},
                {"number": 4, "labels": [{"name": "panopticon-alert"}]},
                {"number": 5, "labels": [{"name": "panopticon-failure"}]},
            ],
        )
        assert count_open_issues("test-repo") == 2

    @patch("outer.monitor.checker.requests")
    def test_unknown_on_api_error(self, mock_requests):
        mock_requests.get.return_value = _resp(404)
        assert count_open_issues("test-repo") is None


class TestSaveReportSemantics:
    def test_ci_failing_reduces_healthy_and_increments_issues(self, tmp_path, monkeypatch):
        import json

        from outer.monitor import checker

        monkeypatch.setattr(checker, "MONITOR_DIR", tmp_path)
        results = [
            {"repo": "ok-g-code", "status": "healthy", "ci": {"status": "ok"}},
            {"repo": "ci-red-g-code", "status": "healthy", "ci": {"status": "failing"}},
            {"repo": "err-g-code", "status": "error", "code": 500},
            {"repo": "unavail-g-code", "status": "healthy", "ci": {"status": "unavailable"}},
        ]
        path = checker.save_report(results)
        data = json.loads(path.read_text(encoding="utf-8"))

        assert data["schema_version"] == 2
        assert data["total_repos"] == 4
        assert data["healthy"] == 2  # ok-g-code + unavail-g-code (degrade open)
        assert data["issues"] == 2  # ci-red-g-code + err-g-code
        assert data["healthy"] + data["issues"] == data["total_repos"]
        assert data["repo_errors"] == 1
        assert data["ci_failing"] == 1
