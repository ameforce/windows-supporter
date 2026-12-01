from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import os
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

from src.apps.flex_worktime import (
    FLEX_WEB_URL,
    FlexBrowserClient,
    FlexBrowserSyncResult,
    FlexWeeklyWorkTotal,
    parse_flex_schedule_response,
)
from src.apps.Wrike import Wrike


_RECOGNIZED_LABEL = "이번 주 Flex 인정시간(연차 포함)"
_BELOW_LIMIT = f"{_RECOGNIZED_LABEL} 51시간 59분 · 52시간까지 1분 남음"
_AT_LIMIT = f"{_RECOGNIZED_LABEL} 52시간 · 52시간 도달 (잔여 0분)"
_ABOVE_LIMIT = f"{_RECOGNIZED_LABEL} 52시간 1분 · 52시간보다 1분 초과"
_SEOUL = timezone(timedelta(hours=9))


class FlexWeeklyWorkTotalTests(unittest.TestCase):
    _NOW = datetime(2026, 12, 9, 15, 29, tzinfo=_SEOUL)
    _MONDAY = date(2026, 12, 7)
    _TODAY = _NOW.date()
    _SUNDAY = date(2026, 12, 13)
    _SELF = "11111111-1111-1111-1111-111111111111"
    _OTHER = "22222222-2222-2222-2222-222222222222"

    @classmethod
    def _summary_url(cls, user: str) -> str:
        return f"https://flex.team/api/v3/time-tracking/users/{user}/work-schedules/summary/by-date-range"

    @classmethod
    def _summary(
        cls, minutes: int | None, *, start: date = _MONDAY, end: date = _SUNDAY,
    ) -> dict:
        midnight = datetime.min.time()
        result = {
            "timezone": "Asia/Seoul",
            "range": {
                "from": int(datetime.combine(start, midnight, _SEOUL).timestamp() * 1000),
                "to": int(datetime.combine(end + timedelta(days=1), midnight, _SEOUL).timestamp() * 1000),
            },
            "totalActualWorkingMinutes": 2700,
            "totalTimeOffMinutes": 120,
            "totalOverWorkingMinutes": 80,
        }
        if minutes is not None:
            result["totalRecognizedWorkingMinutes"] = minutes
        return result

    def _fetch(
        self,
        body: dict,
        *,
        captured_user: str = _SELF,
        default_range: bool = True,
        summary_in_main_frame: bool = True,
        status_in_main_frame: bool = True,
        status_delay: float = 0.0,
        conflicting_status: str | None = None,
        daily_content: bool = True,
        daily_during_get: bool = False,
        status_code: int = 200,
    ) -> tuple[FlexBrowserSyncResult, Mock]:
        client = FlexBrowserClient(self.enterContext(tempfile.TemporaryDirectory()), content_timeout_sec=5)
        page = Mock(url=FLEX_WEB_URL, main_frame=Mock(url=FLEX_WEB_URL))
        listeners = {}
        page.on.side_effect = listeners.__setitem__
        elapsed = 0.0
        status_sent = False

        def wait_for_timeout(milliseconds):
            nonlocal elapsed
            elapsed += milliseconds / 1000
            if not status_sent and elapsed >= status_delay:
                capture_status(self._SELF)

        page.wait_for_timeout.side_effect = wait_for_timeout

        def capture(url, payload, *, frame=page.main_frame):
            request = Mock(url=url, method="GET", resource_type="fetch", frame=frame)
            response = Mock(url=url, request=request, ok=True, status=200)
            response.json.return_value = payload
            listeners["response"](response)

        def capture_status(user):
            nonlocal status_sent
            capture(
                f"https://flex.team/api/v2/time-tracking/work-clock/users/{user}/current-status",
                {
                    "targetDate": self._TODAY.isoformat(),
                    "category": "WORKING",
                    "targetDayWorkSchedule": {"date": self._TODAY.isoformat()},
                },
                frame=page.main_frame if status_in_main_frame else Mock(url=FLEX_WEB_URL),
            )
            status_sent = True

        def goto(_page, **_kwargs):
            if not status_delay:
                capture_status(self._SELF)
            if conflicting_status == "before_get":
                capture_status(self._OTHER)
            start = date(2026, 12, 6) if default_range else self._MONDAY
            end = date(2026, 12, 12) if default_range else self._SUNDAY
            query = urlencode({"from": start, "to": end, "timezone": "Asia/Seoul"})
            capture(
                f"{self._summary_url(captured_user)}?{query}",
                self._summary(3999, start=start, end=end),
                frame=page.main_frame if summary_in_main_frame else Mock(url=FLEX_WEB_URL),
            )
            if daily_content and not daily_during_get:
                capture_daily()

        def capture_daily():
            day = self._TODAY.isoformat()
            capture(f"https://flex.team/api/v3/time-tracking/users/{self._SELF}/work-schedules", {
                "userWorkSchedules": [{
                    "employeeNumber": "E-42",
                    "days": [{
                        "date": day,
                        "workBlocks": [{
                            "type": "WORK_RECORD",
                            "formName": "기본 근무",
                            "blockFrom": f"{day}T09:00",
                            "blockTo": f"{day}T17:00",
                        }],
                    }],
                }],
            })

        def get(url, *, params=None, **_kwargs):
            nonlocal elapsed
            if daily_during_get:
                capture_daily()
                elapsed += _kwargs["timeout"] / 1000
                if status_code == 0:
                    raise TimeoutError("weekly summary timed out")
            if conflicting_status == "during_get":
                capture_status(self._OTHER)
            request_url = f"{url}?{urlencode(params)}" if params else url
            response = Mock(url=request_url, ok=status_code == 200, status=status_code)
            response.json.return_value = body
            return response

        page.request.get.side_effect = get
        with (
            patch.object(client, "_get_page", return_value=page),
            patch.object(client, "_goto_work_page", side_effect=goto),
            patch.object(client, "_body_text", return_value=""),
            patch("src.apps.flex_worktime.time", Mock(monotonic=lambda: elapsed)),
        ):
            result = client.fetch_schedule_period(
                self._MONDAY, self._SUNDAY, employee_number="E-42",
                now=self._NOW, return_metadata=True,
            )

        self.assertCountEqual(page.on.call_args_list, page.remove_listener.call_args_list)
        self.assertIsInstance(result, FlexBrowserSyncResult)
        self.assertEqual(result.daily_schedule_available, daily_content)
        if daily_content:
            self.assertEqual(result.schedules[self._TODAY].regular_work_minutes, 480)
            self.assertIsNone(result.schedules[self._TODAY].actual_start)
        else:
            self.assertEqual(result.schedules, {})
        return result, page.request.get

    def _assert_exact_week_get(self, get: Mock) -> None:
        get.assert_called_once()
        url = urlsplit(get.call_args.args[0])
        destination = urlsplit(self._summary_url(self._SELF))
        self.assertEqual((url.scheme, url.netloc, url.path), (destination.scheme, destination.netloc, destination.path))
        params = get.call_args.kwargs.get("params")
        self.assertEqual(params or {key: values[0] for key, values in parse_qs(url.query).items()}, {
            "from": "2026-12-07", "to": "2026-12-13", "timezone": "Asia/Seoul",
        })
        self.assertEqual(get.call_args.kwargs["headers"]["Accept"], "application/json")
        self.assertEqual(get.call_args.kwargs["max_redirects"], 0)

    def test_sunday_start_summary_triggers_monday_through_sunday_get_for_the_same_user(self) -> None:
        result, get = self._fetch(self._summary(3119))

        self._assert_exact_week_get(get)
        self.assertEqual(result.weekly_work_total, FlexWeeklyWorkTotal(self._MONDAY, self._SUNDAY, 3119))

    def test_only_recognized_minutes_are_used_across_the_52_hour_boundary(self) -> None:
        for recognized, actual in ((3119, 3130), (3120, 2980), (3121, 2980)):
            with self.subTest(recognized=recognized, actual=actual):
                body = self._summary(recognized)
                body["totalActualWorkingMinutes"] = actual
                result, get = self._fetch(body)
                self._assert_exact_week_get(get)
                self.assertEqual(
                    result.weekly_work_total,
                    FlexWeeklyWorkTotal(self._MONDAY, self._SUNDAY, recognized),
                )

        recognized_only = self._summary(3120)
        for other in ("totalActualWorkingMinutes", "totalTimeOffMinutes", "totalOverWorkingMinutes"):
            del recognized_only[other]
        result, _ = self._fetch(recognized_only)
        self.assertEqual(result.weekly_work_total, FlexWeeklyWorkTotal(self._MONDAY, self._SUNDAY, 3120))

    def test_zero_total_is_valid_and_missing_or_incomplete_week_is_unavailable(self) -> None:
        valid_zero, _ = self._fetch(self._summary(0))
        self.assertEqual(valid_zero.weekly_work_total, FlexWeeklyWorkTotal(self._MONDAY, self._SUNDAY, 0))

        for body in (
            self._summary(None),
            self._summary(3119, end=self._TODAY),
            self._summary(3119, end=self._SUNDAY - timedelta(days=1)),
            self._summary(3119, start=date(2026, 12, 6)),
        ):
            with self.subTest(body=body):
                result, _ = self._fetch(body)
                self.assertIsNone(result.weekly_work_total)

    def test_invalid_recognized_minutes_do_not_fall_back_to_other_totals(self) -> None:
        for invalid in (None, "3120", 3120.0, True, -1):
            with self.subTest(value=invalid, value_type=type(invalid).__name__):
                body = self._summary(None)
                body["totalRecognizedWorkingMinutes"] = invalid
                result, _ = self._fetch(body)
                self.assertIsNone(result.weekly_work_total)

    def test_wrong_account_or_subframe_summary_cannot_supply_the_weekly_total(self) -> None:
        for user, main_frame in ((self._OTHER, True), (self._SELF, False)):
            with self.subTest(user=user, main_frame=main_frame):
                result, get = self._fetch(
                    self._summary(3120), captured_user=user, default_range=False,
                    summary_in_main_frame=main_frame, status_code=503,
                )
                self.assertIsNone(result.weekly_work_total)
                get.assert_called_once()
                self.assertEqual(urlsplit(get.call_args.args[0]).path, urlsplit(self._summary_url(self._SELF)).path)

    def test_main_frame_principal_is_required_to_reuse_or_fetch_a_total(self) -> None:
        result, get = self._fetch(self._summary(3120), default_range=False, status_in_main_frame=False)

        self.assertIsNone(result.weekly_work_total)
        get.assert_not_called()

    def test_matching_portal_summary_is_reused_without_an_additional_request(self) -> None:
        result, get = self._fetch(self._summary(3120), default_range=False)

        self.assertEqual(result.weekly_work_total, FlexWeeklyWorkTotal(self._MONDAY, self._SUNDAY, 3999))
        get.assert_not_called()

    def test_weekly_request_failure_preserves_the_daily_schedule(self) -> None:
        result, get = self._fetch(self._summary(3121), status_code=503)

        get.assert_called_once()
        self.assertIsNone(result.weekly_work_total)

    def test_own_status_can_arrive_after_the_already_usable_daily_plan(self) -> None:
        result, get = self._fetch(self._summary(3119), status_delay=1.25)

        self._assert_exact_week_get(get)
        self.assertEqual(result.weekly_work_total, FlexWeeklyWorkTotal(self._MONDAY, self._SUNDAY, 3119))

    def test_daily_response_arriving_during_a_deadline_length_weekly_request_is_preserved(self) -> None:
        for status in (200, 0):
            with self.subTest(status=status):
                result, get = self._fetch(self._summary(3120), daily_during_get=True, status_code=status)
                self._assert_exact_week_get(get)
                expected = FlexWeeklyWorkTotal(self._MONDAY, self._SUNDAY, 3120) if status else None
                self.assertEqual(result.weekly_work_total, expected)

    def test_exact_week_get_survives_missing_daily_schedule_content(self) -> None:
        result, get = self._fetch(self._summary(3120), daily_content=False)

        self._assert_exact_week_get(get)
        self.assertEqual(result.weekly_work_total, FlexWeeklyWorkTotal(self._MONDAY, self._SUNDAY, 3120))

    def test_distinct_main_frame_statuses_do_not_authorize_either_principal(self) -> None:
        for conflict in ("before_get", "during_get"):
            with self.subTest(conflicting_status=conflict):
                result, get = self._fetch(
                    self._summary(3121), captured_user=self._OTHER, default_range=False,
                    conflicting_status=conflict,
                )
                self.assertIsNone(result.weekly_work_total)
                if conflict == "before_get":
                    get.assert_not_called()
                else:
                    self._assert_exact_week_get(get)


class _Clock(datetime):
    current: datetime

    @classmethod
    def now(cls, tz=None) -> datetime:
        if tz is not None:
            return cls.current.astimezone(tz)
        return cls.current


class WrikeWeeklyWorktimeLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        appdata = self.enterContext(tempfile.TemporaryDirectory())
        _Clock.current = datetime(2026, 12, 9, 15, 29, tzinfo=_SEOUL).astimezone().replace(tzinfo=None)
        with patch.dict(os.environ, {"APPDATA": appdata}):
            self.wrike = Wrike()
        self.wrike._Wrike__lib.datetime = _Clock
        self.wrike._Wrike__flex_enabled = True
        self.wrike._Wrike__flex_employee_number = "E-42"
        self.root = object()
        self.wrike._Wrike__root = self.root
        self.wrike._Wrike__background_active = True
        overtime_store = self.wrike._Wrike__overtime_state_store
        started_at = _Clock.current - timedelta(minutes=29)
        overtime_store.set_pending(started_at.date(), started_at, started_at)
        overtime_store.start(started_at.date(), started_at)

    @staticmethod
    def _daily_plan() -> dict:
        today = _Clock.current.date()
        seoul_day = _Clock.current.astimezone(_SEOUL).date()
        monday = seoul_day - timedelta(days=seoul_day.weekday())
        planned_days = [(today, "09:00", "17:00")]
        planned_days.extend(
            (day, "10:00", "12:00")
            for day in (monday + timedelta(days=5), monday + timedelta(days=6))
            if day > today
        )
        payload = {
            "userWorkSchedules": [{
                "employeeNumber": "E-42",
                "days": [{
                    "date": day.isoformat(),
                    "workBlocks": [{
                        "type": "WORK_RECORD",
                        "formName": "기본 근무",
                        "blockFrom": f"{day}T{start}",
                        "blockTo": f"{day}T{end}",
                    }],
                } for day, start, end in planned_days],
            }],
        }
        return parse_flex_schedule_response(payload, employee_number="E-42", now=_Clock.current)

    def _apply_browser_result(self, result: tuple) -> None:
        with (
            patch.object(self.wrike, "_Wrike__submit_flex_browser_job", return_value=result),
            patch.object(self.wrike, "_Wrike__ui_safe", return_value=False),
        ):
            generation = self.wrike._Wrike__flex_sync_generation
            self.wrike._Wrike__run_flex_sync(generation, self.root)

    def _sync(self, minutes: int | None) -> None:
        today = _Clock.current.astimezone(_SEOUL).date()
        monday = today - timedelta(days=today.weekday())
        sunday = monday + timedelta(days=6)
        total = None if minutes is None else FlexWeeklyWorkTotal(monday, sunday, minutes)
        result = FlexBrowserSyncResult(
            schedules=self._daily_plan(),
            employee_number="E-42",
            weekly_work_total=total,
        )
        self._apply_browser_result((True, result))

    def _assert_shared_weekly_line(self, *, overtime: bool = True) -> str:
        model = self.wrike._Wrike__build_worktime_panel_model()
        heading = model.week_heading
        weekly_line = heading.text, heading.color
        live_lines = self.wrike._Wrike__build_live_worktime_lines()
        self.assertEqual(len(live_lines), 6)
        self.assertEqual(live_lines.count(weekly_line), 1)
        snapshot = self.wrike._Wrike__get_timelog_snapshot()
        summary_lines = self.wrike._Wrike__build_timelog_summary_lines(snapshot)
        self.assertEqual(summary_lines.count(weekly_line), 1)
        if overtime:
            self.assertEqual(self.wrike._Wrike__overtime_tooltip_lines().count(weekly_line), 1)
        return heading.text

    def _assert_week_unavailable(self, *, overtime: bool = True) -> None:
        line = self._assert_shared_weekly_line(overtime=overtime)
        self.assertEqual(line, f"{_RECOGNIZED_LABEL} · 52시간 기준 확인 불가")

    def test_flex_recognized_hours_use_the_official_total_once_across_all_views(self) -> None:
        self._sync(3119)
        today_plan = self.wrike._Wrike__flex_schedule_for_day(_Clock.current.date())
        self.assertEqual(today_plan.scheduled_quit.time(), time(17))
        for weekend in (date(2026, 12, 12), date(2026, 12, 13)):
            self.assertEqual(self.wrike._Wrike__flex_schedule_for_day(weekend).regular_work_minutes, 120)
        live_tooltip = self.wrike._Wrike__build_live_worktime_lines()
        self.assertEqual(self._assert_shared_weekly_line(), _BELOW_LIMIT)

        _Clock.current += timedelta(minutes=1)
        self.assertEqual(self._assert_shared_weekly_line(), _BELOW_LIMIT)
        self.assertIn(_BELOW_LIMIT, [text for text, _ in live_tooltip.refresh()])

        self._sync(3120)
        self.assertEqual(self._assert_shared_weekly_line(), _AT_LIMIT)
        self.assertIn(_AT_LIMIT, [text for text, _ in live_tooltip.refresh()])

        self._sync(3121)
        self.assertEqual(self._assert_shared_weekly_line(), _ABOVE_LIMIT)
        self.assertIn(_ABOVE_LIMIT, [text for text, _ in live_tooltip.refresh()])

    def test_zero_flex_total_differs_from_an_unavailable_total(self) -> None:
        self._sync(0)
        self.assertEqual(
            self._assert_shared_weekly_line(),
            f"{_RECOGNIZED_LABEL} 0분 · 52시간까지 52시간 남음",
        )

        self._sync(None)
        self._assert_week_unavailable()
        model = self.wrike._Wrike__build_worktime_panel_model()
        self.assertIn("Flex 근무 8시간", model.today_lines[0].text)

    def test_sync_failure_hides_the_old_total_until_a_successful_refresh(self) -> None:
        self._sync(3119)
        self.assertEqual(self._assert_shared_weekly_line(), _BELOW_LIMIT)

        self._apply_browser_result((False, ("Synthetic sync failure", "navigation_failed")))
        self._assert_week_unavailable()

        self._sync(3120)
        self.assertEqual(self._assert_shared_weekly_line(), _AT_LIMIT)

    def test_verified_week_is_displayed_while_daily_cache_reports_a_read_failure(self) -> None:
        self._sync(3119)
        before = self.wrike._Wrike__flex_status_snapshot()
        today = _Clock.current.astimezone(_SEOUL).date()
        monday = today - timedelta(days=today.weekday())
        sunday = monday + timedelta(days=6)
        cached_day = self.wrike._Wrike__flex_schedule_for_day(_Clock.current.date())
        self.assertEqual(before["state"], "fresh")
        self.assertIsNotNone(cached_day)
        _Clock.current += timedelta(minutes=1)

        self._apply_browser_result((True, FlexBrowserSyncResult(
            schedules={}, weekly_work_total=FlexWeeklyWorkTotal(monday, sunday, 3120),
            daily_schedule_available=False,
        )))

        after = self.wrike._Wrike__flex_status_snapshot()
        self.assertEqual(after["state"], "error")
        self.assertEqual(after["error_code"], "schedule_not_found")
        for preserved in ("last_success_ts", "schedule_days", "employee_number"):
            self.assertEqual(after[preserved], before[preserved])
        self.assertEqual(self.wrike._Wrike__flex_schedule_for_day(_Clock.current.date()), cached_day)
        self.assertEqual(self._assert_shared_weekly_line(), _AT_LIMIT)

    def test_expired_total_and_previous_week_are_unavailable(self) -> None:
        self._sync(3119)
        self.assertEqual(self._assert_shared_weekly_line(), _BELOW_LIMIT)

        fresh_at = _Clock.current
        timeout = 2 * self.wrike._Wrike__flex_poll_interval_sec
        _Clock.current = fresh_at + timedelta(seconds=timeout + 1)
        self._assert_week_unavailable()

        _Clock.current = datetime(2026, 12, 14, 0, 1, tzinfo=_SEOUL).astimezone().replace(tzinfo=None)
        self._assert_week_unavailable(overtime=False)

    def test_sunday_total_expires_when_the_seoul_week_rolls_over(self) -> None:
        _Clock.current = datetime(2026, 12, 13, 23, 59, tzinfo=_SEOUL).astimezone().replace(tzinfo=None)
        self._sync(3121)
        self.assertEqual(self._assert_shared_weekly_line(overtime=False), _ABOVE_LIMIT)

        _Clock.current += timedelta(minutes=2)
        self._assert_week_unavailable(overtime=False)

        self._sync(0)
        self.assertEqual(
            self._assert_shared_weekly_line(overtime=False),
            f"{_RECOGNIZED_LABEL} 0분 · 52시간까지 52시간 남음",
        )

    def test_week_changes_at_seoul_midnight_even_with_a_different_workstation_date(self) -> None:
        _Clock.current = datetime(2026, 12, 6, 16, 30, tzinfo=timezone.utc)
        monday_in_seoul = date(2026, 12, 7)
        self._apply_browser_result((True, FlexBrowserSyncResult(
            schedules={}, employee_number="E-42",
            weekly_work_total=FlexWeeklyWorkTotal(monday_in_seoul, date(2026, 12, 13), 120),
        )))

        line = self.wrike._Wrike__weekly_limit_line(_Clock.current)
        self.assertEqual(line.text, f"{_RECOGNIZED_LABEL} 2시간 · 52시간까지 50시간 남음")


if __name__ == "__main__":
    unittest.main()
