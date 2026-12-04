"""
Outer Axis — Alert System · 異常警報系統

Detects anomalies in ecosystem health (repo status, open issues, stale
repos, failing CI) and delivers notifications via Slack, generic webhook,
or a GitHub issue (recommended — lands where you already read alerts).

Issue mode is stateful: a single persistent issue labeled
"panopticon-alert" tracks the current anomaly set. State persists in
data/state/alerts.json and is committed back by the daily workflow.

Noise control:
- Debounce — an anomaly must be seen in CONFIRM_AFTER consecutive checks
  before it counts; one-off blips (API hiccups) never reach the issue.
  A repo that could not be evaluated keeps its anomalies as-is: no data
  is not the same as recovered.
- Severity — only confirmed *warnings* open / keep open the issue and
  trigger comments; *info* anomalies (stale repo) are listed for context.
- Notifications — a comment (which notifies) is posted only for new
  warnings; resolutions and detail changes edit the body silently. The
  issue closes itself once no warning remains.
- Manual close — closing the issue by hand acknowledges the current
  warnings: the bot stays silent and reopens that same issue only when a
  new warning is confirmed.
"""

import json
import os
from datetime import UTC, datetime
from pathlib import Path

try:
    import requests
except ImportError:
    requests = None

DATA_DIR = Path(__file__).parent.parent.parent / "data"
ALERT_ISSUE_REPO = os.environ.get("PANOPTICON_REPO", "Galen-Chu/panopticon-g-code")
ALERT_LABEL = "panopticon-alert"
FAILURE_LABEL = "panopticon-failure"

# Consecutive daily checks an anomaly must persist before it is reported
CONFIRM_AFTER = 2
# Human-actionable open issues (PRs and Panopticon's own excluded) above this
HIGH_ISSUES_THRESHOLD = 10
STALE_AFTER_DAYS = 30
# Anomaly types that depend on data a failed repo check doesn't provide
_REPO_DATA_TYPES = ("ci_failing", "high_issues", "stale")

# Anomaly type → bilingual short label for the tracking issue body
TYPE_LABELS = {
    "repo_unhealthy": ("repo not healthy", "儲存庫狀態異常"),
    "ci_failing": ("failing CI", "CI 持續失敗"),
    "high_issues": ("high open issues", "未解決議題過多"),
    "stale": ("stale repo", "儲存庫休眠"),
}


def _utcnow() -> datetime:
    return datetime.now(UTC)


class AlertSystem:
    """Detects ecosystem anomalies and sends alerts."""

    def __init__(self):
        self.alerts_dir = DATA_DIR / "alerts"
        self.alerts_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = DATA_DIR / "state" / "alerts.json"

    # ── Detection ────────────────────────────────────────────────────

    def check_and_alert(self, health_report: dict) -> list:
        """Check a health report for anomalies and trigger alerts.

        In issue mode (CI), the anomaly set is folded into persistent
        state first; the tracking issue is then synced from that state.
        """
        alerts = self._detect(health_report)

        deltas = None
        if self._issue_mode():
            state = self._load_state()
            deltas = self._apply_state(state, alerts, self._unknown(health_report))
            self._save_state(state)

        if alerts:
            self._save_alerts(alerts)
        self._send_notifications(alerts, deltas)

        return alerts

    def _detect(self, health_report: dict) -> list:
        alerts = []
        for repo in health_report.get("repos", []):
            name = repo.get("repo", "unknown")

            # Alert on non-healthy repos
            if repo.get("status") != "healthy":
                alerts.append(
                    self._create_alert(
                        anomaly_type="repo_unhealthy",
                        level="warning",
                        repo=name,
                        message_en=f"Repository {name} status: {repo.get('status')}",
                        message_zh=f"儲存庫 {name} 狀態：{repo.get('status')}",
                    )
                )

            # Alert on workflows whose latest default-branch run failed
            ci = repo.get("ci", {})
            if ci.get("status") == "failing":
                failing = ci.get("failing_workflows", [])
                names = ", ".join(w.get("workflow", "?") for w in failing) or "?"
                alerts.append(
                    self._create_alert(
                        anomaly_type="ci_failing",
                        level="warning",
                        repo=name,
                        message_en=f"Failing CI in {name}: latest run failed — {names}",
                        message_zh=f"CI 失敗：{name} 最新一次執行失敗 — {names}",
                        detail=", ".join(
                            f"[{w.get('workflow', '?')}]({w['url']})"
                            if w.get("url")
                            else w.get("workflow", "?")
                            for w in failing
                        ),
                    )
                )

            # Alert on piled-up human issues (None = count unavailable)
            open_issues = repo.get("open_issues")
            if isinstance(open_issues, int) and open_issues > HIGH_ISSUES_THRESHOLD:
                alerts.append(
                    self._create_alert(
                        anomaly_type="high_issues",
                        level="warning",
                        repo=name,
                        message_en=f"High open issues: {open_issues} in {name}",
                        message_zh=f"未解決議題過多：{name} 有 {open_issues} 個",
                    )
                )

            # Alert on stale repos (no push in 30 days — GitHub disables
            # scheduled workflows at 60 days, this fires first as an early hint)
            last_push = repo.get("last_push", "")
            if last_push:
                push_date = self._parse_timestamp(last_push)
                if push_date:
                    days_since = (_utcnow() - push_date).days
                    if days_since > STALE_AFTER_DAYS:
                        alerts.append(
                            self._create_alert(
                                anomaly_type="stale",
                                level="info",
                                repo=name,
                                message_en=f"Stale repo: {name} — no push in {days_since} days",
                                message_zh=f"儲存庫休眠：{name} — {days_since} 天未推送",
                            )
                        )

        return alerts

    @staticmethod
    def _parse_timestamp(value: str):
        """Parse an ISO timestamp; naive values are treated as UTC."""
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed

    @staticmethod
    def _unknown(health_report: dict) -> set:
        """Anomaly keys that could not be evaluated in this report.

        Their recorded state is carried over untouched instead of being
        read as "resolved" — a failed API call is not a recovery.
        """
        unknown = set()
        for repo in health_report.get("repos", []):
            name = repo.get("repo", "unknown")
            if repo.get("status") != "healthy":
                unknown.update(f"{t}:{name}" for t in _REPO_DATA_TYPES)
                continue
            if repo.get("ci", {}).get("status") not in ("ok", "failing"):
                unknown.add(f"ci_failing:{name}")
            if not isinstance(repo.get("open_issues"), int):
                unknown.add(f"high_issues:{name}")
        return unknown

    def _create_alert(
        self,
        anomaly_type: str,
        level: str,
        repo: str,
        message_en: str,
        message_zh: str,
        detail: str = "",
    ) -> dict:
        return {
            "timestamp": _utcnow().isoformat(),
            "type": anomaly_type,
            "level": level,
            "repo": repo,
            "message_en": message_en,
            "message_zh": message_zh,
            "detail": detail,
        }

    # ── Persistent anomaly state ─────────────────────────────────────

    def _issue_mode(self) -> bool:
        return os.environ.get("PANOPTICON_ALERT_ISSUES", "") == "1"

    def _load_state(self) -> dict:
        try:
            state = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"anomalies": {}, "recently_resolved": {}}
        state.setdefault("anomalies", {})
        state.setdefault("recently_resolved", {})
        return state

    def _save_state(self, state: dict) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        state["updated"] = _utcnow().isoformat()
        self.state_file.write_text(
            json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    @staticmethod
    def _key(alert: dict) -> str:
        return f"{alert['type']}:{alert['repo']}"

    @staticmethod
    def _is_confirmed(entry: dict) -> bool:
        # entries written before debouncing existed carry no seen_count
        return entry.get("seen_count", CONFIRM_AFTER) >= CONFIRM_AFTER

    @classmethod
    def _confirmed(cls, state: dict, level: str = None) -> dict:
        return {
            key: entry
            for key, entry in state.get("anomalies", {}).items()
            if cls._is_confirmed(entry) and (level is None or entry.get("level") == level)
        }

    def _apply_state(self, state: dict, alerts: list, unknown: set = frozenset()) -> dict:
        """Fold the current anomaly set into persistent state.

        Returns {"new", "resolved", "changed"} lists of anomaly keys:
        new = just confirmed (seen CONFIRM_AFTER checks in a row),
        resolved = a confirmed anomaly went away, changed = a confirmed
        anomaly's detail changed (e.g. a different workflow is failing).
        Unconfirmed anomalies that vanish are dropped silently; keys in
        `unknown` are carried over untouched. Resolved entries move into
        recently_resolved (10 newest kept) for issue-body context.
        """
        now = _utcnow().isoformat()
        recorded = state["anomalies"]
        resolved_log = state["recently_resolved"]

        current = {self._key(a): a for a in alerts}
        new, changed, resolved = [], [], []

        for key, alert in current.items():
            entry = recorded.setdefault(
                key,
                {
                    "type": alert["type"],
                    "repo": alert["repo"],
                    "first_seen": now,
                    "seen_count": 0,
                },
            )
            before = entry.get("seen_count", CONFIRM_AFTER)
            old_detail = entry.get("detail", "")
            entry.update(
                level=alert["level"],
                last_seen=now,
                seen_count=before + 1,
                message_en=alert["message_en"],
                message_zh=alert["message_zh"],
                detail=alert.get("detail", ""),
            )
            if before < CONFIRM_AFTER <= before + 1:
                new.append(key)
            elif before >= CONFIRM_AFTER and entry["detail"] != old_detail:
                changed.append(key)

        for key in [k for k in recorded if k not in current and k not in unknown]:
            entry = recorded.pop(key)
            if not self._is_confirmed(entry):
                continue  # a blip that never reached the issue
            resolved.append(key)
            first = self._parse_timestamp(entry.get("first_seen", "")) or _utcnow()
            resolved_log[key] = {
                "repo": entry.get("repo", "?"),
                "message_en": entry.get("message_en", ""),
                "resolved_at": now,
                "duration_days": max((_utcnow() - first).days, 0),
            }

        if len(resolved_log) > 10:
            newest = sorted(
                resolved_log.items(), key=lambda kv: kv[1]["resolved_at"], reverse=True
            )[:10]
            state["recently_resolved"] = dict(newest)

        return {"new": sorted(new), "resolved": sorted(resolved), "changed": sorted(changed)}

    # ── Delivery ─────────────────────────────────────────────────────

    def _save_alerts(self, alerts: list):
        """Save alerts to the data directory."""
        filepath = self.alerts_dir / f"alerts_{_utcnow().strftime('%Y%m%d_%H%M%S')}.json"
        filepath.write_text(
            json.dumps({"alerts": alerts, "count": len(alerts)}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    def _send_notifications(self, alerts: list, deltas: dict = None):
        """Send notifications via configured channels."""
        # Slack webhook
        slack_webhook = os.environ.get("SLACK_WEBHOOK", "")
        if slack_webhook and requests and alerts:
            self._send_slack(slack_webhook, alerts)

        # Generic webhook
        webhook_url = os.environ.get("ALERT_WEBHOOK_URL", "")
        if webhook_url and requests and alerts:
            self._send_webhook(webhook_url, alerts)

        # GitHub tracking issue (recommended default in CI — see daily.yml)
        if self._issue_mode() and requests:
            self._sync_github_issue(deltas)

    def _send_slack(self, webhook_url: str, alerts: list):
        """Send alerts to Slack."""
        try:
            text_lines = [f"👁️ Panopticon Alert ({len(alerts)} issues)"]
            for alert in alerts[:5]:
                icon = "⚠️" if alert["level"] == "warning" else "ℹ️"
                text_lines.append(f"{icon} {alert['message_en']}")

            requests.post(webhook_url, json={"text": "\n".join(text_lines)}, timeout=10)
        except Exception as e:
            print(f"  ⚠ Slack notification failed: {e}")

    def _send_webhook(self, url: str, alerts: list):
        """Send alerts to a generic webhook."""
        try:
            requests.post(url, json={"alerts": alerts, "source": "panopticon"}, timeout=10)
        except Exception as e:
            print(f"  ⚠ Webhook notification failed: {e}")

    # ── GitHub tracking issue ────────────────────────────────────────

    def _gh(self, method: str, path: str, **kwargs):
        token = os.environ.get("GITHUB_TOKEN", "")
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        return requests.request(
            method, f"https://api.github.com{path}", headers=headers, timeout=10, **kwargs
        )

    def _sync_github_issue(self, deltas: dict):
        """Keep the single "panopticon-alert" tracking issue in sync.

        Open while at least one confirmed warning exists; created when the
        first one appears, closed with an all-clear comment when none is
        left. Body edits (silent) on any confirmed change; a comment
        (notifies) only for newly confirmed warnings. No change → no writes.

        Manual close = acknowledgement: state["issue"] remembers the
        tracking issue the bot maintains. If it is no longer open but the
        bot never closed it, a human did — the current warnings count as
        acknowledged and the bot stays silent, reopening that same issue
        only when a *new* warning is confirmed. The bot forgets the issue
        when it closes it itself (all clear), so the next cycle starts a
        fresh one.
        """
        token = os.environ.get("GITHUB_TOKEN", "")
        if not token:
            print("  ⚠ PANOPTICON_ALERT_ISSUES=1 but GITHUB_TOKEN not set — skipping")
            return
        deltas = deltas or {"new": [], "resolved": [], "changed": []}
        state = self._load_state()
        warnings = self._confirmed(state, level="warning")
        new_warnings = [k for k in deltas["new"] if k in warnings]
        tracked = state.get("issue")  # {"number": N} while the bot owns an issue
        try:
            resp = self._gh(
                "GET",
                f"/repos/{ALERT_ISSUE_REPO}/issues",
                params={"state": "open", "labels": ALERT_LABEL, "per_page": 5},
            )
            if resp.status_code != 200:
                # unknown ≠ "no open issue": acting now could duplicate or
                # misread a manual close — try again tomorrow
                print(f"  ⚠ Could not list tracking issues: HTTP {resp.status_code} — skipping")
                return
            issue = next((i for i in resp.json() if "pull_request" not in i), None)

            if not warnings:
                if issue:
                    number = issue["number"]
                    self._gh(
                        "POST",
                        f"/repos/{ALERT_ISSUE_REPO}/issues/{number}/comments",
                        json={
                            "body": "✅ All clear — no warning remains. 所有警告已恢復，自動關閉。"
                        },
                    )
                    self._gh(
                        "PATCH",
                        f"/repos/{ALERT_ISSUE_REPO}/issues/{number}",
                        json={"state": "closed"},
                    )
                    print(f"  ✓ All clear — tracking issue #{number} closed")
                if tracked:  # cycle over (bot-closed or acknowledged) — start fresh
                    self._remember_issue(state, None)
                return

            body = self._render_issue_body(state)

            if issue:
                number = issue["number"]
                if not tracked or tracked.get("number") != number:
                    self._remember_issue(state, number)
                if deltas["new"] or deltas["resolved"] or deltas["changed"]:
                    self._gh(
                        "PATCH", f"/repos/{ALERT_ISSUE_REPO}/issues/{number}", json={"body": body}
                    )
                    print(f"  ✓ Tracking issue #{number} body updated")
                if new_warnings:
                    self._comment_new_warnings(number, new_warnings, state)
                # else: nothing new worth a notification — stay silent
                return

            if tracked:
                # our issue is closed and we didn't close it → a human did
                number = tracked["number"]
                if not new_warnings:
                    print(f"  · Tracking issue #{number} closed manually — warnings acknowledged")
                    return
                self._gh(
                    "PATCH",
                    f"/repos/{ALERT_ISSUE_REPO}/issues/{number}",
                    json={"state": "open", "body": body},
                )
                self._comment_new_warnings(
                    number,
                    new_warnings,
                    state,
                    preface="🔁 Reopened — new warning(s) since this issue was closed manually. "
                    "手動關閉後出現新警告，重新開啟。",
                )
                print(f"  ✓ Tracking issue #{number} reopened")
                return

            # 422 = label already exists, which is fine
            self._gh(
                "POST",
                f"/repos/{ALERT_ISSUE_REPO}/labels",
                json={"name": ALERT_LABEL, "color": "5e0f73"},
            )
            resp = self._gh(
                "POST",
                f"/repos/{ALERT_ISSUE_REPO}/issues",
                json={
                    "title": "👁️ Panopticon Ecosystem Status",
                    "body": body,
                    "labels": [ALERT_LABEL],
                },
            )
            if resp.status_code == 201:
                created = resp.json()
                self._remember_issue(state, created.get("number"))
                print(f"  ✓ Tracking issue created: {created.get('html_url', '')}")
            else:
                print(f"  ⚠ Issue creation failed: HTTP {resp.status_code}")
        except requests.RequestException as e:
            print(f"  ⚠ GitHub issue notification failed: {e}")

    def _remember_issue(self, state: dict, number) -> None:
        """Persist which issue the bot maintains (None = none right now)."""
        if number is None:
            state.pop("issue", None)
        else:
            state["issue"] = {"number": number}
        self._save_state(state)

    def _comment_new_warnings(self, number: int, keys: list, state: dict, preface: str = ""):
        body = self._render_new_warnings_comment(keys, state)
        self._gh(
            "POST",
            f"/repos/{ALERT_ISSUE_REPO}/issues/{number}/comments",
            json={"body": f"{preface}\n\n{body}" if preface else body},
        )
        print(f"  ✓ Tracking issue #{number}: {len(keys)} new warning(s)")

    @staticmethod
    def _duration_days(entry: dict) -> int:
        first = AlertSystem._parse_timestamp(entry.get("first_seen", ""))
        return max((_utcnow() - first).days, 0) if first else 0

    @classmethod
    def _render_issue_body(cls, state: dict) -> str:
        lines = [
            "Warnings currently under watch — this issue updates on change and "
            "closes itself when no warning remains.",
            "目前監控中的警告——狀態變化時自動更新，全部恢復時自動關閉。",
            "",
            "| | Repo | Anomaly · 異常 | Detail · 細節 | Since | Days · 天 |",
            "|---|---|---|---|---|---|",
        ]
        for _key, a in sorted(cls._confirmed(state, level="warning").items()):
            lines.append(
                f"| ⚠️ | `{a.get('repo', '?')}` | {cls._type_label(a)} "
                f"| {a.get('detail') or '—'} "
                f"| {a.get('first_seen', '')[:10]} | {cls._duration_days(a)} |"
            )

        info = {k: a for k, a in cls._confirmed(state).items() if a.get("level") != "warning"}
        if info:
            lines += ["", "**ℹ️ For context — never notifies · 僅供參考，不發通知**", ""]
            for _key, a in sorted(info.items()):
                lines.append(
                    f"- `{a.get('repo', '?')}` — {cls._type_label(a)} ({cls._duration_days(a)}d)"
                )

        resolved = state.get("recently_resolved", {})
        if resolved:
            lines += ["", "**Recently resolved · 近期已恢復**", ""]
            for key, r in sorted(
                resolved.items(), key=lambda kv: kv[1]["resolved_at"], reverse=True
            ):
                lines.append(
                    f"- ✅ `{r.get('repo', '?')}` — {key} ({r.get('duration_days', '?')}d)"
                )

        lines += ["", "---", "_Auto-maintained by the Panopticon daily cycle._"]
        return "\n".join(lines)

    @staticmethod
    def _type_label(entry: dict) -> str:
        t = entry.get("type", "?")
        en, zh = TYPE_LABELS.get(t, (t, t))
        return f"{en} · {zh}"

    @staticmethod
    def _render_new_warnings_comment(keys: list, state: dict) -> str:
        anomalies = state.get("anomalies", {})
        lines = ["**⚠️ New warnings · 新警告**"]
        for k in keys:
            a = anomalies.get(k, {})
            lines.append(f"- {a.get('message_en', k)}")
            if a.get("message_zh"):
                lines.append(f"  {a['message_zh']}")
        return "\n".join(lines)


def report_workflow_failure() -> None:
    """Open an issue when the daily workflow itself fails (deduped per day).

    The watchtower needs its own watchtower — a failed daily cycle would
    otherwise only go red in the Actions tab, where nobody looks.
    """
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token or not requests:
        print("  ⚠ GITHUB_TOKEN not set or requests unavailable — cannot report failure")
        return
    base = (
        f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}"
        f"/{os.environ.get('GITHUB_REPOSITORY', '')}"
    )
    run_url = f"{base}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}"
    title = f"🚨 Panopticon daily cycle failed — {_utcnow().strftime('%Y-%m-%d')}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    try:
        resp = requests.get(
            f"https://api.github.com/repos/{ALERT_ISSUE_REPO}/issues",
            headers=headers,
            params={"state": "open", "per_page": 50},
            timeout=10,
        )
        if resp.status_code == 200 and any(i.get("title") == title for i in resp.json()):
            print("  · Failure issue for today already open — skip")
            return
        # labeled so the high-open-issues check can exclude it (422 = exists)
        requests.post(
            f"https://api.github.com/repos/{ALERT_ISSUE_REPO}/labels",
            headers=headers,
            timeout=10,
            json={"name": FAILURE_LABEL, "color": "b60205"},
        )
        body = (
            "The daily cycle workflow failed and needs attention.\n"
            "每日循環工作流程失敗，需要處理。\n\n"
            f"Run: {run_url}\n"
        )
        resp = requests.post(
            f"https://api.github.com/repos/{ALERT_ISSUE_REPO}/issues",
            headers=headers,
            timeout=10,
            json={"title": title, "body": body, "labels": [FAILURE_LABEL]},
        )
        if resp.status_code == 201:
            print(f"  ✓ Failure issue created: {resp.json().get('html_url', '')}")
        else:
            print(f"  ⚠ Failure issue creation failed: HTTP {resp.status_code}")
    except requests.RequestException as e:
        print(f"  ⚠ Failure report failed: {e}")


def main():
    import argparse
    import sys

    # Degrade unencodable glyphs on legacy-codepage Windows consoles
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")

    parser = argparse.ArgumentParser(description="Panopticon Alert System")
    parser.add_argument(
        "--check", action="store_true", help="Check latest health report for anomalies"
    )
    parser.add_argument(
        "--report-failure",
        action="store_true",
        help="Open an issue because the daily cycle itself failed",
    )
    args = parser.parse_args()

    if args.report_failure:
        report_workflow_failure()
        return

    if args.check:
        monitor_dir = DATA_DIR / "monitor"
        reports = (
            sorted(monitor_dir.glob("health_*.json"), reverse=True) if monitor_dir.exists() else []
        )
        if not reports:
            print("No health reports found. Run outer.monitor first.")
            return

        report = json.loads(reports[0].read_text(encoding="utf-8"))
        alerter = AlertSystem()
        alerts = alerter.check_and_alert(report)

        if alerts:
            print(f"  {len(alerts)} alert(s) generated:")
            for a in alerts:
                print(f"    [{a['level']}] {a['repo']}: {a['message_en']}")
        else:
            print("  ✓ No anomalies detected. Ecosystem is healthy.")


if __name__ == "__main__":
    main()
