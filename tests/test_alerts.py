"""Tests for the Outer Axis alert system."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from outer.alerts.alerter import AlertSystem


@pytest.fixture
def alerter(tmp_path, monkeypatch):
    from outer.alerts import alerter as alerter_module

    monkeypatch.setattr(alerter_module, "DATA_DIR", tmp_path)
    return AlertSystem()


def _report(**repo_fields):
    """A one-repo health report; defaults are fully healthy."""
    repo = {
        "repo": "test",
        "status": "healthy",
        "open_issues": 0,
        "last_push": datetime.now(UTC).isoformat(),
    }
    repo.update(repo_fields)
    return {"repos": [repo]}


class TestAlertSystem:
    def test_healthy_report_no_alerts(self, alerter):
        alerts = alerter.check_and_alert(_report())
        assert len(alerts) == 0

    def test_unhealthy_repo_triggers_alert(self, alerter):
        alerts = alerter.check_and_alert(_report(repo="broken-repo", status="error"))
        assert len(alerts) == 1
        assert alerts[0]["level"] == "warning"
        assert alerts[0]["type"] == "repo_unhealthy"
        assert "broken-repo" in alerts[0]["message_en"]

    def test_high_issues_triggers_alert(self, alerter):
        alerts = alerter.check_and_alert(_report(open_issues=15))
        assert len(alerts) == 1
        assert alerts[0]["type"] == "high_issues"
        assert "15" in alerts[0]["message_en"]

    def test_stale_repo_triggers_alert(self, alerter):
        stale_date = (datetime.now(UTC) - timedelta(days=45)).isoformat()
        alerts = alerter.check_and_alert(_report(last_push=stale_date))
        assert len(alerts) == 1
        assert alerts[0]["level"] == "info"
        assert alerts[0]["type"] == "stale"
        assert "45" in alerts[0]["message_en"]

    def test_alerts_are_bilingual(self, alerter):
        alerts = alerter.check_and_alert(_report(status="not_found"))
        assert len(alerts) > 0
        assert "message_en" in alerts[0]
        assert "message_zh" in alerts[0]
        assert len(alerts[0]["message_zh"]) > 5


class TestDetection:
    def test_unknown_issue_count_does_not_alert(self, alerter):
        assert alerter.check_and_alert(_report(open_issues=None)) == []

    def test_failing_ci_names_workflows(self, alerter):
        ci = {
            "status": "failing",
            "failing_workflows": [{"workflow": "Deploy", "url": "https://x/runs/1"}],
        }
        alerts = alerter.check_and_alert(_report(ci=ci))
        assert len(alerts) == 1
        assert "Deploy" in alerts[0]["message_en"]
        assert alerts[0]["detail"] == "[Deploy](https://x/runs/1)"

    def test_unknown_keys(self, alerter):
        report = {
            "repos": [
                {"repo": "down", "status": "error"},
                {"repo": "partial", "status": "healthy", "open_issues": None, "ci": {}},
                {"repo": "fine", "status": "healthy", "open_issues": 0, "ci": {"status": "ok"}},
            ]
        }
        assert alerter._unknown(report) == {
            "ci_failing:down",
            "high_issues:down",
            "stale:down",
            "ci_failing:partial",
            "high_issues:partial",
        }


class TestAnomalyState:
    """Debounced delta computation against the persistent anomaly state."""

    @staticmethod
    def _empty():
        return {"anomalies": {}, "recently_resolved": {}}

    def test_new_only_after_consecutive_sightings(self, alerter):
        state = self._empty()
        alerts = [
            alerter._create_alert("ci_failing", "warning", "repo-a", "e", "z"),
            alerter._create_alert("stale", "info", "repo-b", "e", "z"),
        ]
        first = alerter._apply_state(state, alerts)
        assert first["new"] == []  # seen once — pending confirmation
        assert set(state["anomalies"]) == {"ci_failing:repo-a", "stale:repo-b"}

        second = alerter._apply_state(state, alerts)
        assert second["new"] == ["ci_failing:repo-a", "stale:repo-b"]

        third = alerter._apply_state(state, alerts)
        assert third == {"new": [], "resolved": [], "changed": []}

    def test_unconfirmed_blip_dropped_silently(self, alerter):
        state = self._empty()
        blip = alerter._create_alert("repo_unhealthy", "warning", "repo-a", "e", "z")
        alerter._apply_state(state, [blip])

        deltas = alerter._apply_state(state, [])

        assert deltas["resolved"] == []
        assert state["anomalies"] == {}
        assert state["recently_resolved"] == {}

    def test_resolution_moves_to_recently_resolved(self, alerter):
        state = self._empty()
        ci = alerter._create_alert("ci_failing", "warning", "repo-a", "e", "z")
        stale = alerter._create_alert("stale", "info", "repo-b", "e", "z")
        alerter._apply_state(state, [ci, stale])
        alerter._apply_state(state, [ci, stale])  # both confirmed

        deltas = alerter._apply_state(state, [ci])  # repo-b recovered

        assert deltas["resolved"] == ["stale:repo-b"]
        assert list(state["anomalies"]) == ["ci_failing:repo-a"]
        resolved = state["recently_resolved"]["stale:repo-b"]
        assert resolved["repo"] == "repo-b"
        assert resolved["duration_days"] == 0  # same-day resolution

    def test_unknown_keys_carried_over(self, alerter):
        state = self._empty()
        ci = alerter._create_alert("ci_failing", "warning", "repo-a", "e", "z")
        alerter._apply_state(state, [ci])
        alerter._apply_state(state, [ci])

        # repo-a could not be checked today — not a recovery
        deltas = alerter._apply_state(state, [], unknown={"ci_failing:repo-a"})

        assert deltas["resolved"] == []
        assert state["anomalies"]["ci_failing:repo-a"]["seen_count"] == 2

    def test_detail_change_reported_as_changed(self, alerter):
        state = self._empty()
        a1 = alerter._create_alert("ci_failing", "warning", "r", "e", "z", detail="A")
        alerter._apply_state(state, [a1])
        alerter._apply_state(state, [a1])
        a2 = alerter._create_alert("ci_failing", "warning", "r", "e", "z", detail="B")
        assert alerter._apply_state(state, [a2])["changed"] == ["ci_failing:r"]

    def test_legacy_entries_count_as_confirmed(self, alerter):
        legacy = {"type": "ci_failing", "repo": "r", "level": "warning", "first_seen": ""}
        state = {"anomalies": {"ci_failing:r": legacy}, "recently_resolved": {}}
        assert alerter._apply_state(state, [])["resolved"] == ["ci_failing:r"]

    def test_state_roundtrip(self, alerter):
        state = self._empty()
        alert = alerter._create_alert("stale", "info", "repo-x", "e", "z")
        alerter._apply_state(state, [alert])
        alerter._save_state(state)

        loaded = alerter._load_state()
        assert "stale:repo-x" in loaded["anomalies"]
        assert loaded["anomalies"]["stale:repo-x"]["first_seen"]


class TestTrackingIssue:
    """The single labeled issue: create / update-on-change / close."""

    OPEN_ISSUE = {"number": 7, "title": "👁️ Panopticon Ecosystem Status"}

    @staticmethod
    def _resp(status_code=200, payload=None):
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = payload if payload is not None else []
        return resp

    @pytest.fixture
    def system(self, tmp_path, monkeypatch):
        from outer.alerts import alerter as module

        monkeypatch.setattr(module, "DATA_DIR", tmp_path)
        monkeypatch.setenv("PANOPTICON_ALERT_ISSUES", "1")
        monkeypatch.setenv("GITHUB_TOKEN", "t")
        return module.AlertSystem()

    @staticmethod
    def _seed(system, *alerts, sightings=2):
        state = system._load_state()
        for _ in range(sightings):
            system._apply_state(state, list(alerts))
        system._save_state(state)

    @staticmethod
    def _methods(mock_requests):
        return [c.args[0] for c in mock_requests.request.call_args_list]

    @patch("outer.alerts.alerter.requests")
    def test_first_sighting_writes_nothing(self, mock_requests, system):
        mock_requests.request.return_value = self._resp(200, [])

        alerts = system.check_and_alert(_report(status="error"))

        assert alerts
        assert self._methods(mock_requests) == ["GET"]  # pending confirmation

    @patch("outer.alerts.alerter.requests")
    def test_confirmed_warning_creates_issue(self, mock_requests, system, tmp_path):
        self._seed(
            system, system._create_alert("repo_unhealthy", "warning", "test", "e", "z"), sightings=1
        )
        mock_requests.request.side_effect = [
            self._resp(200, []),  # GET open labeled issues → none
            self._resp(422),  # POST label (already exists is fine)
            self._resp(201, {"number": 40, "html_url": "http://x/40"}),  # POST issue
        ]

        system.check_and_alert(_report(status="error"))

        state = json.loads((tmp_path / "state" / "alerts.json").read_text(encoding="utf-8"))
        assert state["anomalies"]["repo_unhealthy:test"]["seen_count"] == 2
        assert state["issue"] == {"number": 40}  # remembered for manual-close detection
        create_call = mock_requests.request.call_args_list[2]
        assert create_call.args[0] == "POST"
        assert create_call.kwargs["json"]["labels"] == ["panopticon-alert"]

    @patch("outer.alerts.alerter.requests")
    def test_info_alone_never_opens_issue(self, mock_requests, system):
        stale_push = (datetime.now(UTC) - timedelta(days=45)).isoformat()
        self._seed(system, system._create_alert("stale", "info", "test", "e", "z"))
        mock_requests.request.return_value = self._resp(200, [])

        system.check_and_alert(_report(last_push=stale_push))

        assert self._methods(mock_requests) == ["GET"]

    @patch("outer.alerts.alerter.requests")
    def test_unchanged_anomalies_are_silent(self, mock_requests, system):
        self._seed(system, system._create_alert("repo_unhealthy", "warning", "test", "e", "z"))
        mock_requests.request.return_value = self._resp(200, [self.OPEN_ISSUE])

        system.check_and_alert(_report(status="error"))

        assert self._methods(mock_requests) == ["GET"]  # no writes for an unchanged set

    @patch("outer.alerts.alerter.requests")
    def test_new_warning_edits_body_and_comments(self, mock_requests, system):
        old = system._create_alert("repo_unhealthy", "warning", "other", "e", "z")
        new = system._create_alert("high_issues", "warning", "test", "Too many", "太多")
        self._seed(system, old)
        self._seed(system, old, new, sightings=1)  # `new` now pending
        mock_requests.request.return_value = self._resp(200, [self.OPEN_ISSUE])
        report = {
            "repos": [
                {"repo": "other", "status": "error"},
                {"repo": "test", "status": "healthy", "open_issues": 15, "ci": {"status": "ok"}},
            ]
        }

        system.check_and_alert(report)

        assert self._methods(mock_requests) == ["GET", "PATCH", "POST"]
        comment = mock_requests.request.call_args_list[2].kwargs["json"]["body"]
        assert "High open issues" in comment

    @patch("outer.alerts.alerter.requests")
    def test_resolution_only_edits_body_silently(self, mock_requests, system):
        a = system._create_alert("repo_unhealthy", "warning", "a", "e", "z")
        b = system._create_alert("repo_unhealthy", "warning", "b", "e", "z")
        self._seed(system, a, b)
        mock_requests.request.return_value = self._resp(200, [self.OPEN_ISSUE])
        report = {
            "repos": [
                {"repo": "a", "status": "error"},
                {"repo": "b", "status": "healthy", "open_issues": 0, "ci": {"status": "ok"}},
            ]
        }

        system.check_and_alert(report)

        assert self._methods(mock_requests) == ["GET", "PATCH"]  # no comment → no ping
        assert "body" in mock_requests.request.call_args.kwargs["json"]

    @patch("outer.alerts.alerter.requests")
    def test_no_warnings_left_closes_issue(self, mock_requests, system, tmp_path):
        self._seed(system, system._create_alert("repo_unhealthy", "warning", "test", "e", "z"))
        mock_requests.request.side_effect = [
            self._resp(200, [self.OPEN_ISSUE]),  # GET open labeled issues
            self._resp(201),  # POST all-clear comment
            self._resp(200),  # PATCH close
        ]

        alerts = system.check_and_alert(_report())  # fully healthy now

        assert alerts == []
        close_call = mock_requests.request.call_args_list[2]
        assert close_call.args[0] == "PATCH"
        assert close_call.kwargs["json"] == {"state": "closed"}
        state = json.loads((tmp_path / "state" / "alerts.json").read_text(encoding="utf-8"))
        assert state["anomalies"] == {}


class TestManualClose:
    """Closing the tracking issue by hand acknowledges current warnings."""

    @staticmethod
    def _resp(status_code=200, payload=None):
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = payload if payload is not None else []
        return resp

    @pytest.fixture
    def system(self, tmp_path, monkeypatch):
        from outer.alerts import alerter as module

        monkeypatch.setattr(module, "DATA_DIR", tmp_path)
        monkeypatch.setenv("PANOPTICON_ALERT_ISSUES", "1")
        monkeypatch.setenv("GITHUB_TOKEN", "t")
        return module.AlertSystem()

    @staticmethod
    def _seed(system, alerts, sightings=2, issue=None):
        state = system._load_state()
        for _ in range(sightings):
            system._apply_state(state, list(alerts))
        if issue:
            state["issue"] = {"number": issue}
        system._save_state(state)

    @staticmethod
    def _methods(mock_requests):
        return [c.args[0] for c in mock_requests.request.call_args_list]

    @staticmethod
    def _two_repo_report(other_open_issues=0):
        return {
            "repos": [
                {"repo": "known", "status": "error"},
                {
                    "repo": "test",
                    "status": "healthy",
                    "open_issues": other_open_issues,
                    "ci": {"status": "ok"},
                },
            ]
        }

    @patch("outer.alerts.alerter.requests")
    def test_closed_manually_known_warnings_stay_silent(self, mock_requests, system):
        known = system._create_alert("repo_unhealthy", "warning", "known", "e", "z")
        self._seed(system, [known], issue=31)
        mock_requests.request.return_value = self._resp(200, [])  # #31 no longer open

        system.check_and_alert(self._two_repo_report())

        assert self._methods(mock_requests) == ["GET"]  # no new issue, no reopen
        assert system._load_state()["issue"] == {"number": 31}

    @patch("outer.alerts.alerter.requests")
    def test_closed_manually_reopens_same_issue_on_new_warning(self, mock_requests, system):
        known = system._create_alert("repo_unhealthy", "warning", "known", "e", "z")
        fresh = system._create_alert("high_issues", "warning", "test", "Too many", "太多")
        self._seed(system, [known], issue=31)
        self._seed(system, [known, fresh], sightings=1)  # `fresh` pending
        mock_requests.request.return_value = self._resp(200, [])

        system.check_and_alert(self._two_repo_report(other_open_issues=15))

        calls = mock_requests.request.call_args_list
        assert self._methods(mock_requests) == ["GET", "PATCH", "POST"]
        assert calls[1].args[1].endswith("/issues/31")
        assert calls[1].kwargs["json"]["state"] == "open"
        comment = calls[2].kwargs["json"]["body"]
        assert "Reopened" in comment and "High open issues: 15" in comment

    @patch("outer.alerts.alerter.requests")
    def test_all_clear_after_manual_close_forgets_issue(self, mock_requests, system):
        known = system._create_alert("repo_unhealthy", "warning", "test", "e", "z")
        self._seed(system, [known], issue=31)
        mock_requests.request.return_value = self._resp(200, [])

        system.check_and_alert(_report())  # everything healthy

        assert self._methods(mock_requests) == ["GET"]
        assert "issue" not in system._load_state()  # next warning → fresh issue

    @patch("outer.alerts.alerter.requests")
    def test_open_issue_is_adopted(self, mock_requests, system):
        known = system._create_alert("repo_unhealthy", "warning", "test", "e", "z")
        self._seed(system, [known])  # legacy state: no issue number yet
        mock_requests.request.return_value = self._resp(200, [{"number": 31}])

        system.check_and_alert(_report(status="error"))

        assert self._methods(mock_requests) == ["GET"]
        assert system._load_state()["issue"] == {"number": 31}

    @patch("outer.alerts.alerter.requests")
    def test_listing_failure_does_nothing(self, mock_requests, system):
        known = system._create_alert("repo_unhealthy", "warning", "test", "e", "z")
        self._seed(system, [known], issue=31)
        mock_requests.request.return_value = self._resp(502)

        system.check_and_alert(_report(status="error"))

        assert self._methods(mock_requests) == ["GET"]  # no duplicate, no false "manual close"


class TestWorkflowFailureReport:
    @staticmethod
    def _resp(status_code=200, payload=None):
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = payload if payload is not None else []
        return resp

    @patch("outer.alerts.alerter.requests")
    def test_failure_issue_deduped_per_day(self, mock_requests, monkeypatch):
        from outer.alerts import alerter as module

        monkeypatch.setenv("GITHUB_TOKEN", "t")
        monkeypatch.setenv("GITHUB_RUN_ID", "123")
        title = f"🚨 Panopticon daily cycle failed — {datetime.now(UTC).strftime('%Y-%m-%d')}"
        mock_requests.get.return_value = self._resp(200, [{"title": title}])

        module.report_workflow_failure()

        mock_requests.post.assert_not_called()

    @patch("outer.alerts.alerter.requests")
    def test_failure_issue_created_when_new(self, mock_requests, monkeypatch):
        from outer.alerts import alerter as module

        monkeypatch.setenv("GITHUB_TOKEN", "t")
        monkeypatch.setenv("GITHUB_RUN_ID", "123")
        mock_requests.get.return_value = self._resp(200, [])
        mock_requests.post.return_value = self._resp(201, {"html_url": "http://x/9"})

        module.report_workflow_failure()

        issue = mock_requests.post.call_args.kwargs["json"]
        assert "actions/runs/123" in issue["body"]
        assert issue["labels"] == ["panopticon-failure"]
