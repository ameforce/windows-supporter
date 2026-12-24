"""Run the shipped probe in Chrome against the observed, sanitized overview DOM."""

from pathlib import Path
import tempfile
import unittest

from playwright.sync_api import sync_playwright

from src.apps.codex_usage_monitor import (
    CodexUsageMonitor, USAGE_PAGE_PROBE_SCRIPT, extract_usage_metrics_from_semantic_blocks,
    extract_usage_reset_info_from_semantic_blocks,
)


FIXTURE = Path(__file__).parents[1] / "e2e/fixtures/codex-usage-overview.html"


def _limit_card(label, remaining, reset, *, meter_label=None):
    # The overview nests the title separately from its countdown and meter.
    countdown = f'<span title="{reset}">초기화됩니다</span>' if reset else ""
    return f"""
        <div><div><div><div>{label}</div></div></div>
            <div><div><div>{countdown}<span>{remaining}% 남음</span></div>
            <div><progress max="100" value="{remaining}" aria-label="{meter_label or label}"></progress></div>
            </div></div>
        </div>"""


FIVE_HOUR = _limit_card("5시간 단위 한도", 100, "2026년 12월 24일 목요일 오후 3시 47분 45초 GMT+9")
WEEKLY = _limit_card("주간 사용 한도", 0, "2026년 12월 28일 월요일 오후 1시 29분 30초 GMT+9")


class UsageOverviewProbeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(channel="chrome", headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def _probe(self, html, url="https://chatgpt.com/settings/usage?tab=overview", session=None):
        # UTC makes an accidental dependency on the machine's Korean timezone visible.
        with self.browser.new_context(timezone_id="UTC") as context:
            def route_request(route):
                if route.request.url.endswith("/api/auth/session") and session is not None:
                    route.fulfill(json=session)
                else:
                    route.fulfill(status=404, body="{}")
            context.route("**/*", route_request)
            page = context.new_page()
            page.goto(url)
            page.set_content(html)
            return page.evaluate(USAGE_PAGE_PROBE_SCRIPT)

    def test_legacy_credit_dialog_excludes_background_and_hidden_history(self):
        html = FIXTURE.with_name("codex-usage-credits-dialog.html").read_text(encoding="utf-8")
        session = {"user": {"id": "user-current", "name": "Current user"}, "account": {"id": "account-current", "planType": "free"}}
        probe = self._probe(html, "https://chatgpt.com/?tab=overview#settings/Usage", session)
        self.assertIs(probe.get("creditsOnly"), True)
        self.assertEqual(probe["accountId"], "account-current")
        self.assertEqual(extract_usage_metrics_from_semantic_blocks(probe["metricBlocks"]), {"remaining_credit": "1234"})
        self.assertNotIn("99%", probe["mainText"])
        self.assertNotIn("55%", probe["mainText"])

    def test_legacy_credit_view_with_no_session_cannot_supply_identity(self):
        html = FIXTURE.with_name("codex-usage-credits-dialog.html").read_text(encoding="utf-8")
        # A dangling account object without an authenticated user is not identity proof.
        probe = self._probe(html, "https://chatgpt.com/#settings/Usage", {"account": {"id": "account-current"}})
        self.assertIs(probe.get("creditsOnly"), True)
        self.assertEqual(probe.get("accountId"), "")

    def test_legacy_credit_view_rejects_inactive_loading_and_other_panels(self):
        html = FIXTURE.with_name("codex-usage-credits-dialog.html").read_text(encoding="utf-8")
        for modified in (
            html.replace('data-state="active"', 'data-state="inactive" hidden'),
            html.replace('data-state="active"', 'data-state="active" aria-busy="true"'),
            html.replace('<h3>사용량</h3>', '<h3>사용량</h3><div role="progressbar"></div>'),
            html.replace('<h3>사용량</h3>', '<h3>사용량</h3><div aria-busy="true"></div>'),
            html.replace('id="settings-content-Usage"', 'id="settings-content-Billing"'),
        ):
            probe = self._probe(modified, "https://chatgpt.com/#settings/Usage")
            self.assertFalse(probe.get("creditsOnly", False))
            self.assertFalse(any(block["metric_key"] != "remaining_credit" for block in probe["metricBlocks"]))

    def test_legacy_zero_credit_balance_is_current_data(self):
        html = FIXTURE.with_name("codex-usage-credits-dialog.html").read_text(encoding="utf-8").replace("1,234", "0")
        probe = self._probe(html, "https://chatgpt.com/#settings/Usage", {"user": {"id": "user-current"}, "account": {"id": "account-current"}})
        self.assertIs(probe.get("creditsOnly"), True)
        self.assertEqual(extract_usage_metrics_from_semantic_blocks(probe["metricBlocks"]), {"remaining_credit": "0"})

    def test_nested_overview_cards_yield_current_values_and_exact_reset(self):
        probe = self._probe(FIXTURE.read_text(encoding="utf-8"))
        metrics = extract_usage_metrics_from_semantic_blocks(probe["metricBlocks"])
        self.assertEqual(metrics, {"weekly_limit": "71%", "remaining_credit": "62462"})
        resets = extract_usage_reset_info_from_semantic_blocks(
            probe["metricBlocks"], captured_at="2026-10-04T10:00:00+00:00")
        self.assertEqual(resets.get("weekly_limit_reset_at"), "2026-10-09T22:40:04.000Z")
        self.assertFalse(resets.get("five_hour_limit_reset_at"))

    def _snapshot(self, cards):
        probe = self._probe(f"<main><div>{cards}</div></main>")
        with tempfile.TemporaryDirectory() as tmp:
            monitor = CodexUsageMonitor(config_dir=tmp)
            monitor._CodexUsageMonitor__now_iso = lambda: "2026-12-24T10:47:45+09:00"
            snapshot = monitor._CodexUsageMonitor__build_snapshot_from_probe(probe)
        self.assertIsNotNone(snapshot)
        return snapshot

    def test_five_hour_and_weekly_cards_keep_their_own_percent_and_reset(self):
        for first, cards in (("5h", FIVE_HOUR + WEEKLY), ("7d", WEEKLY + FIVE_HOUR)):
            with self.subTest(first=first):
                snapshot = self._snapshot(cards)
                self.assertEqual(snapshot.reported_metric_keys, ("five_hour_limit", "weekly_limit"))
                self.assertEqual(snapshot.five_hour_limit, "100%")
                self.assertEqual(snapshot.weekly_limit, "0%")
                self.assertEqual(snapshot.five_hour_limit_reset_at, "2026-12-24T06:47:45.000Z")
                self.assertEqual(snapshot.weekly_limit_reset_at, "2026-12-28T04:29:30.000Z")

    def test_missing_weekly_reset_does_not_borrow_the_five_hour_deadline(self):
        snapshot = self._snapshot(FIVE_HOUR + _limit_card("주간 사용 한도", 71, ""))
        self.assertEqual(snapshot.weekly_limit, "71%")
        self.assertEqual(snapshot.weekly_limit_reset_at, "")
        self.assertEqual(snapshot.five_hour_limit_reset_at, "2026-12-24T06:47:45.000Z")

    def test_unrecognized_card_does_not_supply_the_weekly_reading(self):
        other = _limit_card("다른 한도", 93, "2026-12-24T06:47:45Z")
        snapshot = self._snapshot(other + WEEKLY)
        self.assertEqual(snapshot.reported_metric_keys, ("weekly_limit",))
        self.assertEqual(snapshot.weekly_limit, "0%")
        self.assertEqual(snapshot.weekly_limit_reset_at, "2026-12-28T04:29:30.000Z")

    def test_plain_cards_without_meters_are_scoped_inside_wrappers(self):
        cards = "<div><div>다른 한도 98% 남음</div><div>주간 사용 한도 20% 남음</div></div>"
        snapshot = self._snapshot(cards)
        self.assertEqual(snapshot.weekly_limit, "20%")

    def test_one_card_can_repeat_the_percentage_or_show_both_used_and_remaining(self):
        for text in ("58% 남음 (42% 사용)", "58% 남음 58% 남음", "42% used, 58% remaining"):
            with self.subTest(text=text):
                card = _limit_card("5시간 단위 한도", 58, "").replace("58% 남음", text)
                snapshot = self._snapshot(card + WEEKLY)
                self.assertEqual(snapshot.five_hour_limit, "58%")
                self.assertEqual(snapshot.weekly_limit, "0%")

    def test_card_deadline_can_be_in_a_separate_row_below_its_meter(self):
        card = _limit_card("주간 사용 한도", 61, "")
        deadline = '<span title="2026-12-28T04:29:30Z">4일 후 초기화됩니다</span>'
        # Long explanatory text excludes the whole section as a short label.
        section = f"<section>{card}{deadline}<p>{'설명 ' * 50}</p></section>"
        snapshot = self._snapshot(FIVE_HOUR + section)
        self.assertEqual(snapshot.weekly_limit_reset_at, "2026-12-28T04:29:30.000Z")
        self.assertEqual(snapshot.five_hour_limit_reset_at, "2026-12-24T06:47:45.000Z")

    def test_plan_heading_does_not_hide_a_separate_deadline(self):
        card = _limit_card("주간 사용 한도", 61, "", meter_label="남은 사용량")
        deadline = '<span title="2026-12-28T04:29:30Z">4일 후 초기화됩니다</span>'
        for heading in ("<h2>플랜 사용 한도</h2>", "<div>Plan limits</div>"):
            with self.subTest(heading=heading):
                section = f"<section>{heading}{card}{deadline}<p>{'설명 ' * 50}</p></section>"
                snapshot = self._snapshot(FIVE_HOUR + section)
                self.assertEqual(snapshot.weekly_limit_reset_at, "2026-12-28T04:29:30.000Z")

    def test_visible_meter_label_identifies_a_limit_with_a_short_heading(self):
        card = _limit_card("현재 세션", 42, "", meter_label="5시간 단위 한도")
        snapshot = self._snapshot(card + WEEKLY)
        self.assertEqual(snapshot.five_hour_limit, "42%")
        self.assertEqual(snapshot.weekly_limit, "0%")
        self.assertEqual(snapshot.five_hour_limit_reset_at, "")

    def test_incomplete_card_cannot_claim_a_neighbor_with_a_generic_meter(self):
        loading = "<div>5-hour limit</div>"
        ready = _limit_card("weekly usage limit", 71, "2026-12-28T04:29:30Z", meter_label="Remaining usage")
        flat = '<div>weekly usage limit 71% remaining <progress aria-label="Remaining usage"></progress></div>'
        for cards in (loading + ready, ready + loading, loading + flat, flat + loading):
            with self.subTest(order=cards[:40]):
                snapshot = self._snapshot(cards)
                self.assertEqual(snapshot.five_hour_limit, "")
                self.assertEqual(snapshot.five_hour_limit_reset_at, "")
                self.assertEqual(snapshot.weekly_limit, "71%")
                expected_reset = "2026-12-28T04:29:30.000Z" if ready in cards else ""
                self.assertEqual(snapshot.weekly_limit_reset_at, expected_reset)

    def test_an_unrecognized_limit_with_a_generic_meter_cannot_fill_a_loading_card(self):
        loading = "<div>5-hour limit</div>"
        for title in ("Other limit", "현재 주기"):
            with self.subTest(title=title):
                ready = _limit_card(title, 71, "2026-12-28T04:29:30Z", meter_label="Remaining usage")
                probe = self._probe(f"<main><div>{loading}{ready}</div></main>")
                self.assertNotIn("five_hour_limit", extract_usage_metrics_from_semantic_blocks(probe["metricBlocks"]))

    def test_limit_reached_message_is_not_another_card(self):
        card = WEEKLY.replace("0% 남음", "0% 남음 (한도 도달)")
        snapshot = self._snapshot(card + FIVE_HOUR)
        self.assertEqual(snapshot.weekly_limit, "0%")
        self.assertEqual(snapshot.weekly_limit_reset_at, "2026-12-28T04:29:30.000Z")

    def test_deadline_under_another_heading_does_not_fill_a_missing_reset(self):
        ready = _limit_card("주간 사용 한도", 71, "", meter_label="남은 사용량")
        loading = '<div>5시간 단위 한도</div><span title="2026-12-24T06:47:45Z">5시간 1분 후 초기화됩니다</span>'
        snapshot = self._snapshot(ready + loading)
        self.assertEqual(snapshot.weekly_limit_reset_at, "")
        self.assertEqual(snapshot.five_hour_limit, "")

    def test_separate_reset_row_can_contain_a_slash_date(self):
        card = _limit_card("weekly limit", 61, "")
        deadline = '<span title="2026-12-28T04:29:30Z">Resets 12/28/2026 at 4:29 AM</span>'
        snapshot = self._snapshot(f"<section>{card}{deadline}<p>{'details ' * 25}</p></section>")
        self.assertEqual(snapshot.weekly_limit_reset_at, "2026-12-28T04:29:30.000Z")

    def test_loading_neighbor_cannot_claim_a_single_ready_meter(self):
        ready = _limit_card("현재 주기", 71, "2026-12-24T05:47:45Z", meter_label="주간 사용 한도")
        for placeholder in ("불러오는 중", ""):
            with self.subTest(placeholder=placeholder):
                loading = f"<div><div>5시간 단위 한도</div><span>{placeholder}</span></div>"
                snapshot = self._snapshot(loading + ready)
                self.assertEqual(snapshot.five_hour_limit, "")
                self.assertEqual(snapshot.five_hour_limit_reset_at, "")
                self.assertEqual(snapshot.weekly_limit, "71%")
                self.assertEqual(snapshot.weekly_limit_reset_at, "2026-12-24T05:47:45.000Z")

    def test_generic_meter_label_does_not_duplicate_a_named_spark_card(self):
        spark = _limit_card("gpt-5.3-codex-spark 5-hour limit", 68, "", meter_label="5-hour limit")
        snapshot = self._snapshot(spark + WEEKLY)
        self.assertEqual(snapshot.gpt_5_3_codex_spark_five_hour_limit, "68%")
        self.assertEqual(snapshot.five_hour_limit, "")
        self.assertNotIn("five_hour_limit", snapshot.reported_metric_keys)

    def test_weekly_only_card_close_to_reset_stays_weekly(self):
        snapshot = self._snapshot(_limit_card("주간 사용 한도", 42, "2026-12-24T06:47:45Z"))
        self.assertEqual(snapshot.reported_metric_keys, ("weekly_limit",))
        self.assertEqual(snapshot.weekly_limit, "42%")
        self.assertEqual(snapshot.weekly_limit_reset_at, "2026-12-24T06:47:45.000Z")

    def test_loading_limit_never_borrows_history_percentage(self):
        html = FIXTURE.read_text(encoding="utf-8").replace("71% 남음", "불러오는 중")
        probe = self._probe(html)
        metrics = extract_usage_metrics_from_semantic_blocks(probe["metricBlocks"])
        self.assertNotIn("weekly_limit", metrics)
        self.assertNotIn("five_hour_limit", metrics)

    def test_monthly_plan_with_zero_remaining_is_a_valid_current_limit(self):
        html = FIXTURE.read_text(encoding="utf-8").replace("주간 사용 한도", "월 사용 한도").replace("71% 남음", "0% 남음")
        probe = self._probe(html)
        metrics = extract_usage_metrics_from_semantic_blocks(probe["metricBlocks"])
        self.assertEqual(metrics, {"monthly_limit": "0%", "remaining_credit": "62462"})
        resets = extract_usage_reset_info_from_semantic_blocks(
            probe["metricBlocks"], captured_at="2026-10-04T10:00:00+00:00")
        self.assertEqual(resets.get("monthly_limit_reset_at"), "2026-10-09T22:40:04.000Z")

    def test_hidden_analytics_never_creates_limits_on_the_overview(self):
        html = FIXTURE.read_text(encoding="utf-8")
        history = '<section style="display:none"><h2>5-hour usage limit</h2><p>66% left</p></section>'
        probe = self._probe(html.replace("</body>", history + "</body>"))
        metrics = extract_usage_metrics_from_semantic_blocks(probe["metricBlocks"])
        self.assertEqual(metrics, {"weekly_limit": "71%", "remaining_credit": "62462"})

    def test_loading_current_card_never_uses_hidden_history_of_same_limit(self):
        html = FIXTURE.read_text(encoding="utf-8").replace("71% 남음", "불러오는 중")
        history = '<section hidden><h2>주간 사용 한도</h2><p>42% 남음</p></section>'
        probe = self._probe(html.replace("</body>", history + "</body>"))
        metrics = extract_usage_metrics_from_semantic_blocks(probe["metricBlocks"])
        self.assertNotIn("weekly_limit", metrics)


if __name__ == "__main__":
    unittest.main()
