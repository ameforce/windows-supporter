from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import queue
import socket
import ssl
import tempfile
import time
import unittest
import urllib.error
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import parse_qs, urlparse

from src.apps.Monitor import Monitor
from src.apps.Wrike import Wrike
from src.apps.flex_worktime import FlexDaySchedule, FlexWorkBlock
from src.apps.wrike_worktime_panel import WorktimeQuickPanel
from src.apps.wrike_ical import CalendarError, CalendarErrorCode, CalendarSuccess
from src.apps.wrike_timelog_details import TimelogDayDetails
from src.apps.wrike_ui import WrikeSettingsView
from src.apps.wrike_worktime import BreakInterval
from src.apps.wrike_timelog_snapshot import (
    TimelogDay,
    TimelogSnapshotState,
    WrikeTimelogSnapshotStore,
    apply_stale_threshold,
    error_from_last_good,
    loading_from_last_good,
    make_error_snapshot,
    make_fresh_snapshot,
    make_loading_snapshot,
)
from src.utils.secret_store import SecretStore


class _FrozenDateTime(datetime):
    current = datetime(2026, 4, 6, 9, 0)

    @classmethod
    def now(cls, tz=None):
        if tz is not None:
            return tz.fromutc(cls.current.replace(tzinfo=tz))
        return cls.current


class _FakeThread:
    created = []

    def __init__(self, target=None, daemon=None):
        self.target = target
        self.daemon = daemon
        self.started = False
        self.__class__.created.append(self)

    def start(self):
        self.started = True


class _FakeRoot:
    def __init__(self) -> None:
        self.after_calls = []
        self.cancelled = []
        self._next_id = 0

    def after(self, delay_ms, callback):
        self._next_id += 1
        after_id = f"after-{self._next_id}"
        self.after_calls.append((after_id, int(delay_ms), callback))
        return after_id

    def after_cancel(self, after_id):
        self.cancelled.append(after_id)
        self.after_calls = [item for item in self.after_calls if item[0] != after_id]


class _FakeCalendarResponse:
    def __init__(
        self,
        body: bytes,
        *,
        url: str = "https://calendar.google.com/calendar/ical/test/basic.ics",
        headers=None,
        status: int = 200,
        read_error: BaseException | None = None,
    ) -> None:
        self.headers = headers or {}
        self.status = status
        self._url = url
        self._body = io.BytesIO(body)
        self._read_error = read_error

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def geturl(self):
        return self._url

    def getcode(self):
        return self.status

    def read(self, size=-1):
        if self._read_error is not None:
            raise self._read_error
        return self._body.read(size)


class _FakeOpener:
    def __init__(self, result) -> None:
        self.result = result
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append((request, timeout))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


class _FakeVar:
    def __init__(self, value="") -> None:
        self.value = value

    def set(self, value):
        self.value = value

    def get(self):
        return self.value


class _TraceFakeVar(_FakeVar):
    def __init__(self, value="") -> None:
        super().__init__(value)
        self._write_traces = []

    def trace_add(self, mode, callback):
        if mode == "write":
            self._write_traces.append(callback)

    def set(self, value):
        self.value = value
        for callback in tuple(self._write_traces):
            callback("", "", "write")


class _FakePanel:
    instances = []

    def __init__(self, root=None, model_provider=None, **callbacks) -> None:
        self.root = root
        self.model_provider = model_provider
        self.callbacks = callbacks
        self.idle_timeout_ms = callbacks.get("idle_timeout_ms")
        self.idle_timeout_updates = []
        self.visible = False
        self.show_result = True
        self.show_maps = True
        self.toggle_calls = []
        self.show_calls = []
        self.hide_calls = 0
        self.destroy_calls = 0
        self.__class__.instances.append(self)

    def set_idle_timeout_ms(self, value):
        self.idle_timeout_ms = int(value)
        self.idle_timeout_updates.append(int(value))

    def toggle(self, activate=False):
        self.toggle_calls.append(bool(activate))
        self.visible = not self.visible

    def show(self, activate=False):
        self.show_calls.append(bool(activate))
        self.visible = bool(self.show_result and self.show_maps)
        return bool(self.show_result)

    def is_visible(self):
        return self.visible

    def hide(self):
        self.hide_calls += 1
        self.visible = False

    def destroy(self):
        self.destroy_calls += 1
        self.visible = False


class _FakeWatcher:
    def __init__(self) -> None:
        self.start_calls = 0
        self.stop_calls = 0
        self.reset_calls = 0

    def start(self):
        self.start_calls += 1

    def stop(self):
        self.stop_calls += 1

    def reset_baseline(self):
        self.reset_calls += 1


class _FakeKeyboard:
    def add_hotkey(self, *_args, **_kwargs):
        return object()

    def unhook_all(self):
        return None

    def stash_state(self):
        return None


class WrikeRealtimeProgressIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.appdata = Path(self.temp_dir.name)
        _FakeThread.created = []
        _FakePanel.instances = []
        _FrozenDateTime.current = datetime(2026, 4, 6, 9, 0)

    def _new_wrike(self) -> Wrike:
        with patch.dict(os.environ, {"APPDATA": str(self.appdata)}, clear=False):
            wrike = Wrike()
        wrike._Wrike__lib.datetime = _FrozenDateTime
        return wrike

    def _write_settings_payload(self, payload: dict) -> Path:
        settings_path = self.appdata / "windows-supporter" / "wrike_settings.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps(payload), encoding="utf-8")
        return settings_path

    @staticmethod
    def _empty_compiled_vacation() -> dict:
        return {
            "vacation_schema_version": 1,
            "calendar_matched": True,
            "events": [],
        }

    @staticmethod
    def _week_datetimes(start: date = date(2026, 4, 6)) -> list[datetime]:
        return [
            datetime.combine(start + timedelta(days=index), datetime.min.time())
            for index in range(7)
        ]

    @staticmethod
    def _fresh_snapshot(
        minutes=(0, 0, 0, 0, 0, 0, 0),
        *,
        generation=1,
        fetched_at=datetime(2026, 4, 6, 9, 0),
    ):
        start = date(2026, 4, 6)
        return make_fresh_snapshot(
            days=tuple(
                TimelogDay(start + timedelta(days=index), int(value))
                for index, value in enumerate(minutes)
            ),
            display_name="Integration User",
            fetched_at=fetched_at,
            generation=generation,
        )

    def _install_snapshot(self, wrike: Wrike, snapshot) -> None:
        wrike._Wrike__timelog_snapshot = snapshot
        wrike._Wrike__timelog_last_good = snapshot
        wrike._Wrike__timelog_refresh_generation = snapshot.generation
        wrike._Wrike__timelog_refresh_running = False
        wrike._Wrike__timelog_refresh_running_generation = None

    def test_authoritative_contact_query_ignores_folder_and_paginates_with_dedupe(self) -> None:
        wrike = self._new_wrike()
        wrike._Wrike__monitor_folder_path = [{"id": "folder-secret", "title": "Private"}]
        pages = [
            {
                "data": [
                    {"id": "a", "trackedDate": "2026-04-06", "hours": 1},
                    {"id": "b", "trackedDate": "2026-04-07", "hours": 2},
                ],
                "nextPageToken": "page-2",
            },
            {
                "data": [
                    {"id": "b", "trackedDate": "2026-04-07", "hours": 2},
                    {"id": "c", "trackedDate": "2026-04-08", "hours": 3},
                ]
            },
        ]
        get_json = Mock(side_effect=pages)
        wrike._Wrike__api_get_json = get_json

        items, error = wrike._Wrike__query_authoritative_timelogs_week(
            "token-value",
            "KU 123/45",
            self._week_datetimes(),
        )

        self.assertIsNone(error)
        self.assertEqual([item["id"] for item in items], ["a", "b", "c"])
        self.assertEqual(get_json.call_count, 2)
        urls = [call.args[0] for call in get_json.call_args_list]
        self.assertTrue(all("/contacts/KU%20123%2F45/timelogs?" in url for url in urls))
        self.assertTrue(all("/folders/" not in url for url in urls))
        first_query = parse_qs(urlparse(urls[0]).query)
        self.assertEqual(
            json.loads(first_query["trackedDate"][0]),
            {"start": "2026-04-06", "end": "2026-04-12"},
        )
        self.assertEqual(first_query["plainText"], ["true"])
        second_query = parse_qs(urlparse(urls[1]).query)
        self.assertEqual(second_query["nextPageToken"], ["page-2"])

    def test_detail_rows_keep_comments_in_memory_and_dedupe_title_lookup(self) -> None:
        wrike = self._new_wrike()
        week = self._week_datetimes()
        details = wrike._Wrike__build_timelog_day_details(
            [
                {
                    "id": "log-a",
                    "trackedDate": "2026-04-06",
                    "_authoritative_minutes": 30,
                    "taskId": "task-a",
                    "comment": "첫 코멘트",
                },
                {
                    "id": "log-b",
                    "trackedDate": "2026-04-06",
                    "_authoritative_minutes": 45,
                    "taskId": "task-a",
                    "comment": "둘째 코멘트",
                },
            ],
            week,
        )
        self.assertTrue(all(isinstance(item, TimelogDayDetails) for item in details))
        self.assertEqual(details[0].total_minutes, 75)
        self.assertEqual([row.comment for row in details[0].rows], ["첫 코멘트", "둘째 코멘트"])
        self.assertEqual({row.task_id for row in details[0].rows}, {"task-a"})
        self.assertEqual(details[1].state, "available")
        self.assertEqual(details[1].rows, ())

        api_get = Mock(return_value={"data": [{"id": "task-a", "title": "작업 A"}]})
        wrike._Wrike__api_get_json = api_get
        titles = wrike._Wrike__query_task_titles("token", ("task-a", "task-a"))
        self.assertEqual(titles, {"task-a": "작업 A"})
        api_get.assert_called_once()
        self.assertIn("/tasks/task-a", api_get.call_args.args[0])

    def test_retained_details_accept_current_title_but_reject_newer_lookup(self) -> None:
        wrike = self._new_wrike()
        wrike._Wrike__wrike_api_token_session = "title-account"
        fingerprint = wrike._Wrike__timelog_token_fingerprint("title-account")
        details = wrike._Wrike__build_timelog_day_details(
            [
                {
                    "id": "log-1",
                    "trackedDate": "2026-04-06",
                    "_authoritative_minutes": 30,
                    "taskId": "task-1",
                    "comment": "retained detail",
                }
            ],
            self._week_datetimes(),
        )
        fresh = self._fresh_snapshot((30, 0, 0, 0, 0, 0, 0), generation=1)
        wrike._Wrike__timelog_day_details = details
        wrike._Wrike__timelog_day_details_generation = 1
        wrike._Wrike__timelog_snapshot = loading_from_last_good(
            fresh,
            generation=2,
        )
        wrike._Wrike__timelog_refresh_generation = 2
        wrike._Wrike__timelog_title_lookup_inflight = {"task-1": 10}

        self.assertTrue(
            wrike._Wrike__apply_timelog_title_lookup(
                1,
                fingerprint,
                ("task-1",),
                {"task-1": "현재 계정 제목"},
                lookup_id=10,
            )
        )
        self.assertEqual(
            wrike._Wrike__timelog_day_details[0].rows[0].task_title,
            "현재 계정 제목",
        )

        wrike._Wrike__timelog_title_lookup_inflight["task-1"] = 11
        self.assertFalse(
            wrike._Wrike__apply_timelog_title_lookup(
                1,
                fingerprint,
                ("task-1",),
                {"task-1": "늦은 제목"},
                lookup_id=10,
            )
        )
        self.assertEqual(
            wrike._Wrike__timelog_day_details[0].rows[0].task_title,
            "현재 계정 제목",
        )

    def test_title_cache_ttl_and_manual_refresh_revalidation(self) -> None:
        wrike = self._new_wrike()
        now = _FrozenDateTime.current
        cache = {"task-1": ("ready", "이전 제목", now)}
        self.assertTrue(
            wrike._Wrike__timelog_title_cache_is_fresh(
                "task-1", now, force=False, cache=cache
            )
        )
        self.assertFalse(
            wrike._Wrike__timelog_title_cache_is_fresh(
                "task-1", now, force=True, cache=cache
            )
        )
        self.assertFalse(
            wrike._Wrike__timelog_title_cache_is_fresh(
                "task-1", now + timedelta(minutes=5), force=False, cache=cache
            )
        )

    def test_overtime_pause_resume_and_start_edit_handlers(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 6, 19, 0)
        wrike = self._new_wrike()
        store = wrike._Wrike__overtime_state_store
        day = date(2026, 4, 6)
        self.assertEqual(
            store.set_pending(
                day,
                datetime(2026, 4, 6, 18, 5),
                datetime(2026, 4, 6, 18, 0),
            ),
            (True, None),
        )
        wrike._Wrike__panel_overtime_prompt_accept("18:06")
        self.assertEqual(store.get(day)["status"], "active")

        wrike._Wrike__panel_overtime_toggle_pause()
        self.assertEqual(store.get(day)["paused_at"], "2026-04-06T19:00:00")

        _FrozenDateTime.current = datetime(2026, 4, 6, 19, 30)
        wrike._Wrike__panel_overtime_toggle_pause()
        entry = store.get(day)
        self.assertIsNone(entry["paused_at"])
        self.assertEqual(entry["paused_seconds"], 1800)

        self.assertTrue(wrike._Wrike__panel_overtime_edit_start("18:10"))
        self.assertEqual(store.get(day)["started_at"], "2026-04-06T18:10:00")
        self.assertFalse(wrike._Wrike__panel_overtime_edit_start("not-a-time"))

    def test_flex_actual_clock_in_and_work_duration_drive_overtime_boundary(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 6, 17, 5)
        wrike = self._new_wrike()
        day = date(2026, 4, 6)
        planned_start = datetime(2026, 4, 6, 8, 0)
        planned_quit = datetime(2026, 4, 6, 17, 0)
        actual_start = datetime(2026, 4, 6, 8, 45)
        schedule = FlexDaySchedule(
            date=day,
            blocks=(
                FlexWorkBlock("기본 근무", planned_start, planned_quit, "WORK_RECORD"),
                FlexWorkBlock(
                    "점심 휴게",
                    datetime(2026, 4, 6, 12, 0),
                    datetime(2026, 4, 6, 13, 0),
                    "WORK_RECORD",
                ),
                FlexWorkBlock("출퇴근 기록", actual_start, None, "WORK_CLOCK"),
            ),
            break_intervals=(
                (datetime(2026, 4, 6, 12, 0), datetime(2026, 4, 6, 13, 0)),
            ),
            scheduled_start=planned_start,
            regular_quit=planned_quit,
            scheduled_quit=planned_quit,
            actual_start=actual_start,
            actual_quit=None,
            target_minutes=8 * 60,
            overtime_assigned_minutes=0,
            overtime_scheduled_quit=None,
            fetched_at=datetime(2026, 4, 6, 17, 0),
        )
        with wrike._Wrike__flex_schedule_lock:
            wrike._Wrike__flex_schedule_by_date = {day: schedule}

        plan = wrike._Wrike__plan_for_date(day)
        self.assertEqual(plan["clock_in"], "08:45")
        overview = wrike._Wrike__today_overview(_FrozenDateTime.current)
        self.assertEqual(overview.projected_quit, datetime(2026, 4, 6, 17, 45))
        self.assertEqual(
            wrike._Wrike__overtime_scheduled_quit(day, overview),
            datetime(2026, 4, 6, 17, 45),
        )

        # An approved Flex extension increases the overall target but does not
        # move the start of the local overtime measurement past regular work.
        approved_schedule = replace(
            schedule,
            target_minutes=10 * 60,
            overtime_assigned_minutes=2 * 60,
            scheduled_quit=datetime(2026, 4, 6, 19, 0),
        )
        with wrike._Wrike__flex_schedule_lock:
            wrike._Wrike__flex_schedule_by_date = {day: approved_schedule}
        approved_overview = wrike._Wrike__today_overview(_FrozenDateTime.current)
        self.assertEqual(
            approved_overview.projected_quit,
            datetime(2026, 4, 6, 19, 45),
        )
        self.assertEqual(
            wrike._Wrike__overtime_scheduled_quit(
                day,
                approved_overview,
                now=_FrozenDateTime.current,
            ),
            datetime(2026, 4, 6, 17, 45),
        )

        with wrike._Wrike__flex_schedule_lock:
            wrike._Wrike__flex_schedule_by_date = {day: schedule}

        # Flex's planned 08:00-17:00 range must not open the prompt at 17:05.
        wrike._Wrike__maybe_record_overtime_activity(_FrozenDateTime.current, plan)
        self.assertIsNone(wrike._Wrike__overtime_state_store.get(day))

        model = wrike._Wrike__build_worktime_panel_model()
        self.assertIn("Flex 근무 8시간 · 실제 출근 08:45 기준", model.today_lines[0].text)
        self.assertNotIn("Flex 퇴근 17:00", model.today_lines[0].text)
        self.assertIn("출근 08:45 · 예상 퇴근 17:45", model.today_lines[1].text)

        wrike._Wrike__maybe_record_overtime_activity(
            datetime(2026, 4, 6, 17, 46),
            plan,
        )
        pending = wrike._Wrike__overtime_state_store.get(day)
        self.assertIsNotNone(pending)
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(pending["scheduled_quit"], "2026-04-06T17:45:00")

    def test_local_arrival_priority_and_flex_duration_drive_panel(self) -> None:
        """사용자 지정 계약: 실제 출근 우선 + Flex 근무시간 + 휴게 = 예상 퇴근."""
        _FrozenDateTime.current = datetime(2026, 4, 6, 16, 0)
        wrike = self._new_wrike()
        day = date(2026, 4, 6)
        now = _FrozenDateTime.current
        local_arrival = datetime(2026, 4, 6, 9, 15)
        flex_arrival = datetime(2026, 4, 6, 8, 0)
        wrike.update_workday_plan(day, 7 * 60, "09:15")
        schedule = FlexDaySchedule(
            date=day,
            blocks=(),
            break_intervals=(
                (datetime(2026, 4, 6, 12, 0), datetime(2026, 4, 6, 13, 0)),
            ),
            scheduled_start=flex_arrival,
            regular_quit=datetime(2026, 4, 6, 17, 0),
            scheduled_quit=datetime(2026, 4, 6, 17, 0),
            actual_start=flex_arrival,
            actual_quit=None,
            target_minutes=8 * 60,
            overtime_assigned_minutes=0,
            overtime_scheduled_quit=None,
            fetched_at=now,
        )
        with wrike._Wrike__flex_schedule_lock:
            wrike._Wrike__flex_schedule_by_date = {day: schedule}

        plan = wrike._Wrike__plan_for_date(day)
        self.assertEqual(plan["clock_in"], "09:15")
        self.assertEqual(plan["target_net_minutes"], 8 * 60)
        overview = wrike._Wrike__today_overview(now)
        self.assertEqual(overview.clock_in, local_arrival)
        self.assertEqual(
            overview.projected_quit,
            datetime(2026, 4, 6, 18, 15),
        )
        self.assertEqual(
            wrike._Wrike__overtime_scheduled_quit(day, overview, now),
            datetime(2026, 4, 6, 18, 15),
        )

        model = wrike._Wrike__build_worktime_panel_model()
        visible = WorktimeQuickPanel._visible_today_lines(model)
        self.assertIn("출근 09:15 · 예상 퇴근 18:15", visible[1].text)

    def test_flex_actual_clock_out_is_displayed_instead_of_projected_quit(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 6, 18, 30)
        wrike = self._new_wrike()
        day = date(2026, 4, 6)
        actual_start = datetime(2026, 4, 6, 8, 45)
        actual_quit = datetime(2026, 4, 6, 18, 12)
        schedule = FlexDaySchedule(
            date=day,
            blocks=(
                FlexWorkBlock(
                    "출퇴근 기록",
                    actual_start,
                    actual_quit,
                    "WORK_CLOCK",
                ),
            ),
            break_intervals=(),
            scheduled_start=datetime(2026, 4, 6, 8, 0),
            regular_quit=datetime(2026, 4, 6, 17, 0),
            scheduled_quit=datetime(2026, 4, 6, 17, 0),
            actual_start=actual_start,
            actual_quit=actual_quit,
            target_minutes=8 * 60,
            overtime_assigned_minutes=0,
            overtime_scheduled_quit=None,
            fetched_at=datetime(2026, 4, 6, 18, 30),
        )
        with wrike._Wrike__flex_schedule_lock:
            wrike._Wrike__flex_schedule_by_date = {day: schedule}

        model = wrike._Wrike__build_worktime_panel_model()
        today_text = model.today_lines[1].text
        self.assertIn("출근 08:45 · 실제 퇴근 18:12", today_text)
        self.assertNotIn("예상 퇴근", today_text)

    @staticmethod
    def _leave_schedule(
        day: date,
        *,
        now: datetime,
        leave_minutes: int = 480,
        leave_all_day: bool = True,
        target_minutes: int = 8 * 60,
        day_off_types: tuple[str, ...] = (),
    ) -> FlexDaySchedule:
        return FlexDaySchedule(
            date=day,
            blocks=(),
            break_intervals=(),
            scheduled_start=None,
            regular_quit=None,
            scheduled_quit=None,
            actual_start=None,
            actual_quit=None,
            target_minutes=target_minutes,
            overtime_assigned_minutes=0,
            overtime_scheduled_quit=None,
            fetched_at=now,
            leave_minutes=leave_minutes,
            leave_all_day=leave_all_day,
            day_off_types=day_off_types,
        )

    def _configure_unconfigured_vacation(self, wrike: Wrike) -> None:
        wrike._Wrike__vacation_ical_url_session = ""
        wrike._Wrike__vacation_ical_calendar = {}
        wrike._Wrike__vacation_ical_state = "unconfigured"
        wrike._Wrike__vacation_ical_last_error = ""

    def test_flex_all_day_leave_suppresses_prompt_and_daily_target(self) -> None:
        day = date(2026, 4, 6)
        _FrozenDateTime.current = datetime(2026, 4, 6, 8, 5)
        wrike = self._new_wrike()
        self._configure_unconfigured_vacation(wrike)
        with wrike._Wrike__flex_schedule_lock:
            wrike._Wrike__flex_schedule_by_date = {
                day: self._leave_schedule(day, now=_FrozenDateTime.current),
            }

        vacation = wrike._Wrike__vacation_result_for_date(day)
        self.assertTrue(vacation.get("all_day"))
        self.assertEqual(vacation.get("leave_minutes"), 480)
        self.assertTrue(vacation.get("automatic_prompt_allowed"))

        wrike._Wrike__on_worktime_activity(datetime(2026, 4, 6, 8, 5))
        self.assertIsNone(
            wrike._Wrike__worktime_state_store.get_activity_prompt(day)
        )
        self.assertIsNone(wrike.get_workday_plan(day)["clock_in"])

        overview = wrike._Wrike__today_overview(_FrozenDateTime.current)
        self.assertEqual(overview.vacation_minutes, 480)
        self.assertEqual(overview.effective_target_minutes, 0)
        self.assertIsNone(overview.projected_quit)

    def test_flex_leave_weekday_row_deducts_target_and_holiday_is_off(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 6, 9, 0)
        wrike = self._new_wrike()
        self._configure_unconfigured_vacation(wrike)
        self._install_snapshot(
            wrike,
            self._fresh_snapshot(
                (330, 0, 0, 0, 0, 0, 0),
                fetched_at=_FrozenDateTime.current,
            ),
        )
        leave_day = date(2026, 4, 6)
        holiday = date(2026, 4, 7)
        half_day = date(2026, 4, 8)
        with wrike._Wrike__flex_schedule_lock:
            wrike._Wrike__flex_schedule_by_date = {
                leave_day: self._leave_schedule(
                    leave_day, now=_FrozenDateTime.current
                ),
                holiday: self._leave_schedule(
                    holiday,
                    now=_FrozenDateTime.current,
                    leave_minutes=0,
                    leave_all_day=False,
                    target_minutes=0,
                    day_off_types=("CUSTOM_HOLIDAY",),
                ),
                half_day: self._leave_schedule(
                    half_day,
                    now=_FrozenDateTime.current,
                    leave_minutes=240,
                    leave_all_day=False,
                    target_minutes=8 * 60,
                ),
            }

        model = wrike._Wrike__build_worktime_panel_model()
        rows = {row.date_key: row.summary for row in model.rows}

        self.assertIn("초과 5시간 30분", rows[leave_day.isoformat()])
        self.assertEqual(rows[holiday.isoformat()], "휴무")
        self.assertIn("휴가 4시간", rows[half_day.isoformat()])
        self.assertIn("적용 4시간", rows[half_day.isoformat()])

    def test_today_panel_shows_leave_label_instead_of_clock_line(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 6, 9, 0)
        wrike = self._new_wrike()
        self._configure_unconfigured_vacation(wrike)
        self._install_snapshot(
            wrike,
            self._fresh_snapshot(
                (0, 0, 0, 0, 0, 0, 0),
                fetched_at=_FrozenDateTime.current,
            ),
        )
        day = date(2026, 4, 6)
        with wrike._Wrike__flex_schedule_lock:
            wrike._Wrike__flex_schedule_by_date = {
                day: self._leave_schedule(day, now=_FrozenDateTime.current),
            }

        model = wrike._Wrike__build_worktime_panel_model()
        self.assertEqual(model.today_lines[1].text, "휴가🌴")
        self.assertEqual(model.today_lines[1].color, "#059669")

        overview = wrike._Wrike__today_overview(_FrozenDateTime.current)
        self.assertTrue(overview.vacation_all_day)
        self.assertEqual(overview.rest_day_label, "휴가🌴")
        tooltip_texts = [
            text for text, _color in overview.as_lines(_FrozenDateTime.current)
        ]
        self.assertIn("휴가🌴", tooltip_texts)
        self.assertFalse(
            any("출근" in text and "순경과" in text for text in tooltip_texts)
        )

    def test_today_panel_shows_holiday_label_for_flex_day_off(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 7, 9, 0)
        wrike = self._new_wrike()
        self._configure_unconfigured_vacation(wrike)
        self._install_snapshot(
            wrike,
            self._fresh_snapshot(
                (0, 0, 0, 0, 0, 0, 0),
                fetched_at=_FrozenDateTime.current,
            ),
        )
        day = date(2026, 4, 7)
        with wrike._Wrike__flex_schedule_lock:
            wrike._Wrike__flex_schedule_by_date = {
                day: self._leave_schedule(
                    day,
                    now=_FrozenDateTime.current,
                    leave_minutes=0,
                    leave_all_day=False,
                    target_minutes=0,
                    day_off_types=("CUSTOM_HOLIDAY",),
                ),
            }

        model = wrike._Wrike__build_worktime_panel_model()
        self.assertEqual(model.today_lines[1].text, "휴일")
        self.assertEqual(model.today_lines[1].color, "#059669")

    def test_half_day_leave_keeps_clock_line(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 8, 9, 0)
        wrike = self._new_wrike()
        self._configure_unconfigured_vacation(wrike)
        self._install_snapshot(
            wrike,
            self._fresh_snapshot(
                (0, 0, 0, 0, 0, 0, 0),
                fetched_at=_FrozenDateTime.current,
            ),
        )
        day = date(2026, 4, 8)
        with wrike._Wrike__flex_schedule_lock:
            wrike._Wrike__flex_schedule_by_date = {
                day: self._leave_schedule(
                    day,
                    now=_FrozenDateTime.current,
                    leave_minutes=240,
                    leave_all_day=False,
                ),
            }

        model = wrike._Wrike__build_worktime_panel_model()
        self.assertIn("출근 -", model.today_lines[1].text)
        self.assertIn("예상 퇴근", model.today_lines[1].text)

    def test_leave_label_yields_to_actual_clock_in(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 6, 12, 0)
        wrike = self._new_wrike()
        self._configure_unconfigured_vacation(wrike)
        self._install_snapshot(
            wrike,
            self._fresh_snapshot(
                (0, 0, 0, 0, 0, 0, 0),
                fetched_at=_FrozenDateTime.current,
            ),
        )
        day = date(2026, 4, 6)
        schedule = replace(
            self._leave_schedule(day, now=_FrozenDateTime.current),
            actual_start=datetime(2026, 4, 6, 8, 50),
        )
        with wrike._Wrike__flex_schedule_lock:
            wrike._Wrike__flex_schedule_by_date = {day: schedule}

        model = wrike._Wrike__build_worktime_panel_model()
        self.assertIn("출근 08:50", model.today_lines[1].text)
        self.assertNotIn("휴가🌴", model.today_lines[1].text)

    def test_leave_label_hidden_by_flex_actual_start_under_explicit_plan(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 6, 12, 0)
        wrike = self._new_wrike()
        self._configure_unconfigured_vacation(wrike)
        self._install_snapshot(
            wrike,
            self._fresh_snapshot(
                (0, 0, 0, 0, 0, 0, 0),
                fetched_at=_FrozenDateTime.current,
            ),
        )
        day = date(2026, 4, 6)
        ok, _err = wrike.update_workday_plan(day, 8 * 60, None)
        self.assertTrue(ok)
        schedule = replace(
            self._leave_schedule(day, now=_FrozenDateTime.current),
            actual_start=datetime(2026, 4, 6, 8, 50),
        )
        with wrike._Wrike__flex_schedule_lock:
            wrike._Wrike__flex_schedule_by_date = {day: schedule}

        overview = wrike._Wrike__today_overview(_FrozenDateTime.current)
        self.assertTrue(overview.actual_event)
        self.assertIsNone(overview.rest_day_label)
        model = wrike._Wrike__build_worktime_panel_model()
        self.assertIn("출근 -", model.today_lines[1].text)
        self.assertNotIn("휴가🌴", model.today_lines[1].text)
        tooltip_texts = [
            text for text, _color in overview.as_lines(_FrozenDateTime.current)
        ]
        self.assertNotIn("휴가🌴", tooltip_texts)

    def test_flex_half_leave_with_explicit_plan_deducts_leave_once(self) -> None:
        day = date(2026, 4, 6)
        _FrozenDateTime.current = datetime(2026, 4, 6, 14, 0)
        wrike = self._new_wrike()
        self._configure_unconfigured_vacation(wrike)
        wrike.update_workday_plan(day, 8 * 60, "09:00")
        with wrike._Wrike__flex_schedule_lock:
            wrike._Wrike__flex_schedule_by_date = {
                day: self._leave_schedule(
                    day,
                    now=_FrozenDateTime.current,
                    leave_minutes=240,
                    leave_all_day=False,
                    target_minutes=8 * 60,
                ),
            }

        plan = wrike._Wrike__plan_for_date(day)
        self.assertEqual(plan["target_net_minutes"], 8 * 60)
        overview = wrike._Wrike__today_overview(_FrozenDateTime.current)
        self.assertEqual(overview.vacation_minutes, 240)
        self.assertEqual(overview.effective_target_minutes, 240)

    def test_pending_prompt_hidden_on_flex_day_off(self) -> None:
        day = date(2026, 4, 6)
        _FrozenDateTime.current = datetime(2026, 4, 6, 8, 10)
        wrike = self._new_wrike()
        self._configure_unconfigured_vacation(wrike)
        wrike._Wrike__worktime_state_store.record_activity_prompt_pending(
            day,
            datetime(2026, 4, 6, 8, 5),
        )
        with wrike._Wrike__flex_schedule_lock:
            wrike._Wrike__flex_schedule_by_date = {
                day: self._leave_schedule(
                    day,
                    now=_FrozenDateTime.current,
                    leave_minutes=0,
                    leave_all_day=False,
                    target_minutes=0,
                    day_off_types=("CUSTOM_HOLIDAY",),
                ),
            }

        self.assertIsNone(
            wrike._Wrike__visible_activity_prompt(_FrozenDateTime.current)
        )

    def test_flex_leave_day_without_schedule_falls_back_normally(self) -> None:
        day = date(2026, 4, 6)
        _FrozenDateTime.current = datetime(2026, 4, 6, 8, 5)
        wrike = self._new_wrike()
        self._configure_unconfigured_vacation(wrike)

        plan = wrike._Wrike__plan_for_date(day)
        self.assertEqual(plan["target_net_minutes"], 8 * 60)
        vacation = wrike._Wrike__vacation_result_for_date(day)
        self.assertFalse(vacation.get("all_day"))
        self.assertFalse(vacation.get("leave_minutes"))

    def test_overtime_idle_auto_pause_and_input_auto_resume(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 6, 19, 0)
        wrike = self._new_wrike()
        wrike._Wrike__root = _FakeRoot()
        wrike._Wrike__background_active = True
        wrike._Wrike__show_tooltip = Mock()
        store = wrike._Wrike__overtime_state_store
        day = date(2026, 4, 6)
        store.set_pending(
            day,
            datetime(2026, 4, 6, 18, 5),
            datetime(2026, 4, 6, 18, 0),
        )
        store.start(day, datetime(2026, 4, 6, 18, 6))

        # A manual pause must not auto-resume on input.
        self.assertEqual(
            store.pause(day, datetime(2026, 4, 6, 19, 0)), (True, None)
        )
        wrike._Wrike__on_worktime_activity(datetime(2026, 4, 6, 19, 10))
        entry = store.get(day)
        self.assertEqual(entry["paused_at"], "2026-04-06T19:00:00")
        self.assertFalse(entry["pause_auto"])

        self.assertEqual(
            store.resume(day, datetime(2026, 4, 6, 19, 11)), (True, None)
        )
        wrike._Wrike__on_overtime_idle_input(datetime(2026, 4, 6, 19, 11, 30))
        entry = store.get(day)
        self.assertEqual(entry["paused_at"], "2026-04-06T19:11:30")
        self.assertTrue(entry["pause_auto"])

        # The next input event resumes only an automatic pause.
        wrike._Wrike__on_worktime_activity(datetime(2026, 4, 6, 19, 12))
        entry = store.get(day)
        self.assertIsNone(entry["paused_at"])
        self.assertFalse(entry["pause_auto"])
        self.assertEqual(entry["paused_seconds"], 660 + 30)
        self.assertEqual(wrike._Wrike__break_return_idle_seconds(), 30)
        wrike._Wrike__overtime_idle_pause_enabled = False
        self.assertEqual(wrike._Wrike__break_return_idle_seconds(), 30)

    def test_overtime_idle_pause_respects_disabled_setting(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 6, 19, 0)
        wrike = self._new_wrike()
        store = wrike._Wrike__overtime_state_store
        day = date(2026, 4, 6)
        store.set_pending(
            day,
            datetime(2026, 4, 6, 18, 5),
            datetime(2026, 4, 6, 18, 0),
        )
        store.start(day, datetime(2026, 4, 6, 18, 6))

        self.assertEqual(wrike._Wrike__overtime_idle_threshold_seconds(), 30)
        wrike._Wrike__overtime_idle_pause_enabled = False
        wrike._Wrike__on_overtime_idle_input(datetime(2026, 4, 6, 19, 30))
        self.assertIsNone(store.get(day)["paused_at"])

        wrike._Wrike__overtime_idle_pause_enabled = True
        wrike._Wrike__overtime_idle_pause_sec = 900
        self.assertEqual(wrike._Wrike__overtime_idle_threshold_seconds(), 900)
        wrike._Wrike__overtime_idle_pause_enabled = False
        self.assertIsNone(wrike._Wrike__overtime_idle_threshold_seconds())

    def test_overtime_interval_settings_migrate_legacy_defaults_and_custom_values(self) -> None:
        cases = (
            ("missing", {}, 600, 30),
            (
                "legacy defaults",
                {
                    "overtime_notice_interval_min": 10,
                    "overtime_idle_pause_min": 5,
                },
                600,
                30,
            ),
            (
                "legacy custom",
                {
                    "overtime_notice_interval_min": 15,
                    "overtime_idle_pause_min": 20,
                },
                900,
                1200,
            ),
        )
        for name, payload, notice_seconds, idle_seconds in cases:
            with self.subTest(name=name):
                settings_path = self._write_settings_payload(payload)
                wrike = self._new_wrike()
                snapshot = wrike.get_settings_snapshot()
                self.assertEqual(snapshot["overtime_notice_interval_sec"], notice_seconds)
                self.assertEqual(snapshot["overtime_idle_pause_sec"], idle_seconds)
                self.assertEqual(
                    snapshot["overtime_notice_interval_min"],
                    notice_seconds / 60.0,
                )
                stored = json.loads(settings_path.read_text(encoding="utf-8"))
                self.assertEqual(stored["overtime_notice_interval_sec"], notice_seconds)
                self.assertEqual(stored["overtime_idle_pause_sec"], idle_seconds)
                self.assertNotIn("overtime_notice_interval_min", stored)
                self.assertNotIn("overtime_idle_pause_min", stored)

                reloaded = self._new_wrike()
                reloaded_settings = reloaded.get_settings_snapshot()
                self.assertEqual(
                    reloaded_settings["overtime_notice_interval_sec"],
                    notice_seconds,
                )
                self.assertEqual(
                    reloaded_settings["overtime_idle_pause_sec"],
                    idle_seconds,
                )

    def test_overtime_interval_migration_canonical_precedence_invalid_and_bounds(self) -> None:
        cases = (
            (
                "canonical wins",
                {
                    "settings_version": 11,
                    "overtime_notice_interval_sec": 75,
                    "overtime_notice_interval_min": 10,
                    "overtime_idle_pause_sec": 45,
                    "overtime_idle_pause_min": 5,
                },
                75,
                45,
            ),
            (
                "invalid canonical wins",
                {
                    "settings_version": 11,
                    "overtime_notice_interval_sec": "invalid",
                    "overtime_notice_interval_min": 25,
                    "overtime_idle_pause_sec": None,
                    "overtime_idle_pause_min": 20,
                },
                600,
                30,
            ),
            (
                "invalid legacy",
                {
                    "settings_version": 11,
                    "overtime_notice_interval_min": "invalid",
                    "overtime_idle_pause_min": "invalid",
                },
                600,
                30,
            ),
        )
        for name, payload, notice_seconds, idle_seconds in cases:
            with self.subTest(name=name):
                self._write_settings_payload(payload)
                wrike = self._new_wrike()
                snapshot = wrike.get_settings_snapshot()
                self.assertEqual(snapshot["overtime_notice_interval_sec"], notice_seconds)
                self.assertEqual(snapshot["overtime_idle_pause_sec"], idle_seconds)

        for key in (
            "overtime_notice_interval_sec",
            "overtime_idle_pause_sec",
        ):
            for raw, expected in ((29, 30), (30, 30), (7200, 7200), (7201, 7200)):
                with self.subTest(key=key, raw=raw):
                    self._write_settings_payload({"settings_version": 11, key: raw})
                    wrike = self._new_wrike()
                    self.assertEqual(wrike.get_settings_snapshot()[key], expected)

        legacy_cases = (
            (
                "overtime_notice_interval_min",
                ((0, 60), (1, 60), (10, 600), (11, 660), (120, 7200), (121, 7200)),
            ),
            (
                "overtime_idle_pause_min",
                ((0, 60), (1, 60), (5, 30), (6, 360), (120, 7200), (121, 7200)),
            ),
        )
        for legacy_key, values in legacy_cases:
            canonical_key = legacy_key.removesuffix("_min") + "_sec"
            for raw, expected in values + (
                ("invalid", 600 if legacy_key == "overtime_notice_interval_min" else 30),
            ):
                with self.subTest(legacy_key=legacy_key, raw=raw):
                    self._write_settings_payload({legacy_key: raw})
                    wrike = self._new_wrike()
                    self.assertEqual(
                        wrike.get_settings_snapshot()[canonical_key],
                        expected,
                    )

    def test_overtime_notice_v10_default_migrates_once_and_v11_explicit_30_is_kept(self) -> None:
        cases = (
            (
                "v10 canonical default",
                {"settings_version": 10, "overtime_notice_interval_sec": 30},
                600,
            ),
            (
                "v10 custom canonical value",
                {"settings_version": 10, "overtime_notice_interval_sec": 75},
                75,
            ),
            (
                "v11 explicit 30 seconds",
                {"settings_version": 11, "overtime_notice_interval_sec": 30},
                30,
            ),
        )
        for name, payload, expected in cases:
            with self.subTest(name=name):
                settings_path = self._write_settings_payload(payload)
                wrike = self._new_wrike()
                self.assertEqual(
                    wrike.get_settings_snapshot()["overtime_notice_interval_sec"],
                    expected,
                )
                stored = json.loads(settings_path.read_text(encoding="utf-8"))
                self.assertEqual(stored["settings_version"], 11)
                self.assertEqual(stored["overtime_notice_interval_sec"], expected)

                reloaded = self._new_wrike()
                self.assertEqual(
                    reloaded.get_settings_snapshot()["overtime_notice_interval_sec"],
                    expected,
                )

    def test_future_schema_does_not_reapply_v11_notice_default_migration(self) -> None:
        wrike = self._new_wrike()
        settings_path = Path(wrike._Wrike__settings_path)
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        settings["settings_version"] = 11
        settings["overtime_notice_interval_sec"] = 30
        wrike._Wrike__settings_version = 12

        ok, error = wrike._Wrike__apply_settings_data(settings, None, allow_save=True)

        self.assertTrue(ok, error)
        self.assertEqual(
            wrike.get_settings_snapshot()["overtime_notice_interval_sec"], 30
        )
        stored = json.loads(settings_path.read_text(encoding="utf-8"))
        self.assertEqual(stored["settings_version"], 12)
        self.assertEqual(stored["overtime_notice_interval_sec"], 30)

    def test_overtime_notice_fresh_and_invalid_settings_use_ten_minute_default(self) -> None:
        fresh = self._new_wrike()
        self.assertEqual(
            fresh.get_settings_snapshot()["overtime_notice_interval_sec"], 600
        )

        settings_path = self.appdata / "windows-supporter" / "wrike_settings.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text("{invalid", encoding="utf-8")
        repaired = self._new_wrike()
        self.assertEqual(
            repaired.get_settings_snapshot()["overtime_notice_interval_sec"], 600
        )
        stored = json.loads(settings_path.read_text(encoding="utf-8"))
        self.assertEqual(stored["settings_version"], 11)
        self.assertEqual(stored["overtime_notice_interval_sec"], 600)

    def test_overtime_interval_update_settings_compatibility_and_partial_save(self) -> None:
        wrike = self._new_wrike()

        ok, error = wrike.update_settings(
            {
                "overtime_notice_interval_min": 10,
                "overtime_idle_pause_min": 5,
            }
        )
        self.assertTrue(ok, error)
        settings = wrike.get_settings_snapshot()
        self.assertEqual(settings["overtime_notice_interval_sec"], 600)
        self.assertEqual(settings["overtime_idle_pause_sec"], 300)
        self.assertEqual(settings["overtime_notice_interval_min"], 10.0)
        self.assertEqual(settings["overtime_idle_pause_min"], 5.0)

        ok, error = wrike.update_settings({"monitor_interval_sec": 10})
        self.assertTrue(ok, error)
        payload = json.loads(
            Path(wrike._Wrike__settings_path).read_text(encoding="utf-8")
        )
        self.assertEqual(payload["overtime_notice_interval_sec"], 600)
        self.assertEqual(payload["overtime_idle_pause_sec"], 300)
        self.assertNotIn("overtime_notice_interval_min", payload)
        self.assertNotIn("overtime_idle_pause_min", payload)

        reloaded = self._new_wrike()
        reloaded_settings = reloaded.get_settings_snapshot()
        self.assertEqual(reloaded_settings["overtime_notice_interval_sec"], 600)
        self.assertEqual(reloaded_settings["overtime_idle_pause_sec"], 300)

        explicit_30 = self._new_wrike()
        ok, error = explicit_30.update_settings({"overtime_notice_interval_sec": 30})
        self.assertTrue(ok, error)
        ok, error = explicit_30.update_settings({"monitor_interval_sec": 10})
        self.assertTrue(ok, error)
        stored_explicit_30 = json.loads(
            Path(explicit_30._Wrike__settings_path).read_text(encoding="utf-8")
        )
        self.assertEqual(stored_explicit_30["settings_version"], 11)
        self.assertEqual(stored_explicit_30["overtime_notice_interval_sec"], 30)

    def test_overtime_interval_change_reschedules_only_unpaused_active_timer(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 6, 19, 0)
        wrike = self._new_wrike()
        root = _FakeRoot()
        wrike._Wrike__root = root
        wrike._Wrike__background_active = True
        wrike._Wrike__show_tooltip = Mock()
        wrike._Wrike__overtime_tooltip_lines = Mock(return_value=[("active", None)])
        store = wrike._Wrike__overtime_state_store
        day = date(2026, 4, 6)
        store.set_pending(day, datetime(2026, 4, 6, 18, 5), datetime(2026, 4, 6, 18, 0))
        store.start(day, datetime(2026, 4, 6, 18, 6))

        wrike._Wrike__start_overtime_notice_timer(show_now=False)
        first_timer_id = wrike._Wrike__overtime_notice_after_id
        self.assertEqual(
            next(item[1] for item in root.after_calls if item[0] == first_timer_id),
            600_000,
        )
        first_callback = next(
            item[2] for item in root.after_calls if item[0] == first_timer_id
        )
        first_callback()
        recurring_timer_id = wrike._Wrike__overtime_notice_after_id
        self.assertEqual(
            next(item[1] for item in root.after_calls if item[0] == recurring_timer_id),
            600_000,
        )

        ok, error = wrike.update_settings({"overtime_notice_interval_sec": 60})
        self.assertTrue(ok, error)
        self.assertIn(recurring_timer_id, root.cancelled)
        updated_timer_id = wrike._Wrike__overtime_notice_after_id
        self.assertEqual(
            next(item[1] for item in root.after_calls if item[0] == updated_timer_id),
            60_000,
        )

        store.pause(day, datetime(2026, 4, 6, 19, 1))
        wrike._Wrike__cancel_overtime_notice_timer()
        ok, error = wrike.update_settings({"overtime_notice_interval_sec": 90})
        self.assertTrue(ok, error)
        self.assertIsNone(wrike._Wrike__overtime_notice_after_id)

    def test_overtime_tooltip_formats_duration_at_hour_boundaries(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 6, 23, 20)
        wrike = self._new_wrike()
        state = {
            "status": "active",
            "started_at": "2026-04-06T18:11:00",
            "paused_at": None,
            "pause_auto": False,
            "assigned_minutes": 65,
            "scheduled_quit": "2026-04-06T18:11:00",
        }
        wrike._Wrike__overtime_active_state = Mock(return_value=state)

        for elapsed_minutes, elapsed_text in (
            (59, "59분"),
            (60, "1시간"),
            (65, "1시간 5분"),
            (309, "5시간 9분"),
        ):
            with self.subTest(elapsed_minutes=elapsed_minutes):
                with patch(
                    "src.apps.Wrike.net_elapsed_seconds",
                    return_value=elapsed_minutes * 60,
                ):
                    lines = wrike._Wrike__overtime_tooltip_lines()

                self.assertEqual(
                    lines[0][0], f"초과근무 {elapsed_text} · 시작 18:11"
                )
                self.assertEqual(lines[2][0], "Flex 연장 배정 1시간 5분")

        for paused_at, pause_auto, heading in (
            ("2026-04-06T23:20:00", False, "초과근무 일시정지 · 경과 5시간 9분"),
            (
                "2026-04-06T23:20:00",
                True,
                "초과근무 자동 일시정지 · 경과 5시간 9분",
            ),
        ):
            with self.subTest(pause_auto=pause_auto):
                state["paused_at"] = paused_at
                state["pause_auto"] = pause_auto
                with patch(
                    "src.apps.Wrike.net_elapsed_seconds", return_value=309 * 60
                ):
                    lines = wrike._Wrike__overtime_tooltip_lines()
                self.assertTrue(lines[0][0].startswith(heading))

    def test_migrated_notice_schedules_ten_minutes_without_an_immediate_popup(self) -> None:
        self._write_settings_payload(
            {
                "settings_version": 10,
                "overtime_notice_interval_sec": 30,
            }
        )
        wrike = self._new_wrike()
        root = _FakeRoot()
        wrike._Wrike__root = root
        wrike._Wrike__background_active = True
        wrike._Wrike__show_tooltip = Mock()
        wrike._Wrike__overtime_tooltip_lines = Mock(return_value=[("active", None)])
        store = wrike._Wrike__overtime_state_store
        day = date(2026, 4, 6)
        store.set_pending(
            day, datetime(2026, 4, 6, 18, 5), datetime(2026, 4, 6, 18, 0)
        )
        store.start(day, datetime(2026, 4, 6, 18, 6))

        wrike._Wrike__start_overtime_notice_timer(show_now=False)

        self.assertEqual(root.after_calls[-1][1], 600_000)
        wrike._Wrike__show_tooltip.assert_not_called()

    def test_continuing_overtime_activity_only_schedules_the_periodic_notice(self) -> None:
        wrike = self._new_wrike()
        root = _FakeRoot()
        wrike._Wrike__root = root
        wrike._Wrike__background_active = True
        wrike._Wrike__show_tooltip = Mock()
        with (
            patch.object(
                wrike,
                "_Wrike__today_overview",
                return_value=object(),
            ),
            patch.object(
                wrike,
                "_Wrike__overtime_scheduled_quit",
                return_value=datetime(2026, 4, 6, 18, 59),
            ),
            patch.object(
                wrike,
                "_Wrike__overtime_active_state",
                return_value={"status": "active", "paused_at": None},
            ),
            patch.object(wrike, "_Wrike__surface_overtime_panel"),
        ):
            wrike._Wrike__maybe_record_overtime_activity(
                datetime(2026, 4, 6, 19, 0),
                {"clock_in": datetime(2026, 4, 6, 9, 0)},
            )

        wrike._Wrike__show_tooltip.assert_not_called()
        self.assertEqual(root.after_calls[-1][1], 600_000)

    def test_overtime_auto_transitions_show_once_and_manual_transitions_stay_silent(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 6, 19, 0)
        wrike = self._new_wrike()
        root = _FakeRoot()
        wrike._Wrike__root = root
        wrike._Wrike__background_active = True
        wrike._Wrike__show_tooltip = Mock()
        wrike._Wrike__overtime_tooltip_lines = Mock(return_value=[("active", None)])
        store = wrike._Wrike__overtime_state_store
        day = date(2026, 4, 6)
        store.set_pending(
            day, datetime(2026, 4, 6, 18, 5), datetime(2026, 4, 6, 18, 0)
        )
        store.start(day, datetime(2026, 4, 6, 18, 6))

        # The user's pause and resume update the state without an overtime popup.
        wrike._Wrike__panel_overtime_toggle_pause()
        self.assertFalse(store.get(day)["pause_auto"])
        wrike._Wrike__panel_overtime_toggle_pause()
        wrike._Wrike__show_tooltip.assert_not_called()

        # A successful idle pause shows one specific notice.
        wrike._Wrike__on_overtime_idle_input(datetime(2026, 4, 6, 19, 11, 30))
        self.assertTrue(store.get(day)["pause_auto"])
        self.assertEqual(wrike._Wrike__show_tooltip.call_count, 1)
        self.assertEqual(
            wrike._Wrike__show_tooltip.call_args.args[1],
            "초과근무 자동 일시정지",
        )

        with (
            patch.object(wrike, "_Wrike__maybe_prompt_break_return"),
            patch.object(
                wrike,
                "_Wrike__plan_for_date",
                return_value={
                    "clock_in": None,
                    "target_net_minutes": 0,
                    "explicit": False,
                },
            ),
        ):
            # An input timestamp before the pause cannot resume or notify.
            wrike._Wrike__on_worktime_activity(datetime(2026, 4, 6, 19, 11, 29))
            self.assertTrue(store.get(day)["paused_at"])
            self.assertEqual(wrike._Wrike__show_tooltip.call_count, 1)

            # The next valid input resumes and has one explicit auto-resume notice.
            wrike._Wrike__on_worktime_activity(datetime(2026, 4, 6, 19, 12, 0))

        self.assertIsNone(store.get(day)["paused_at"])
        self.assertEqual(
            [call.args[1] for call in wrike._Wrike__show_tooltip.call_args_list],
            ["초과근무 자동 일시정지", "초과근무 자동 재개"],
        )
        self.assertEqual(root.after_calls[-1][1], 600_000)

    def test_overtime_tooltips_follow_active_session_across_midnight(self) -> None:
        prior_day = date(2026, 4, 6)
        started_at = datetime(2026, 4, 6, 23, 15)
        _FrozenDateTime.current = datetime(2026, 4, 6, 23, 55)
        wrike = self._new_wrike()
        root = _FakeRoot()
        wrike._Wrike__root = root
        wrike._Wrike__background_active = True
        wrike._Wrike__show_tooltip = Mock()
        store = wrike._Wrike__overtime_state_store
        store.set_pending(
            prior_day,
            datetime(2026, 4, 6, 23, 5),
            datetime(2026, 4, 6, 23, 0),
        )
        store.start(prior_day, started_at)

        wrike._Wrike__start_overtime_notice_timer(show_now=False)
        first_timer_id = wrike._Wrike__overtime_notice_after_id
        periodic_tick = next(
            callback
            for timer_id, _delay, callback in root.after_calls
            if timer_id == first_timer_id
        )

        # The scheduled reminder fires after midnight for yesterday's session.
        _FrozenDateTime.current = datetime(2026, 4, 7, 0, 5)
        periodic_tick()
        self.assertEqual(
            [call.args[1] for call in wrike._Wrike__show_tooltip.call_args_list],
            ["초과근무 (실시간)"],
        )
        periodic_lines = wrike._Wrike__show_tooltip.call_args.kwargs["lines"]
        self.assertTrue(periodic_lines[0][0].startswith("초과근무 50분 · 시작 23:15"))

        # Idle detection and the next input pause and resume that same record.
        _FrozenDateTime.current = datetime(2026, 4, 7, 0, 6, 30)
        wrike._Wrike__on_overtime_idle_input(_FrozenDateTime.current)
        self.assertTrue(store.get(prior_day)["pause_auto"])
        self.assertEqual(
            [call.args[1] for call in wrike._Wrike__show_tooltip.call_args_list],
            ["초과근무 (실시간)", "초과근무 자동 일시정지"],
        )

        active_timer_before_resume = wrike._Wrike__overtime_notice_after_id
        self.assertIsNone(active_timer_before_resume)
        scheduled_before_resume = {
            timer_id for timer_id, _delay, _callback in root.after_calls
        }
        _FrozenDateTime.current = datetime(2026, 4, 7, 0, 7)
        wrike._Wrike__on_worktime_activity(_FrozenDateTime.current)
        self.assertIsNone(store.get(prior_day)["paused_at"])
        self.assertEqual(
            [call.args[1] for call in wrike._Wrike__show_tooltip.call_args_list],
            [
                "초과근무 (실시간)",
                "초과근무 자동 일시정지",
                "초과근무 자동 재개",
            ],
        )
        resumed_timer_id = wrike._Wrike__overtime_notice_after_id
        resumed_timers = [
            item
            for item in root.after_calls
            if item[0] not in scheduled_before_resume
        ]
        self.assertEqual(len(resumed_timers), 1)
        self.assertEqual(resumed_timers[0][0], resumed_timer_id)
        self.assertEqual(resumed_timers[0][1], 600_000)

        # Ending the cross-midnight record retains the Flex handoff confirmation.
        _FrozenDateTime.current = datetime(2026, 4, 7, 0, 8)
        with patch.object(wrike, "_Wrike__open_flex_worktime_page") as open_flex:
            wrike._Wrike__panel_overtime_end()

        self.assertEqual(
            [call.args[1] for call in wrike._Wrike__show_tooltip.call_args_list],
            [
                "초과근무 (실시간)",
                "초과근무 자동 일시정지",
                "초과근무 자동 재개",
                "초과근무 종료",
            ],
        )
        end_lines = wrike._Wrike__show_tooltip.call_args.kwargs["lines"]
        self.assertIn(
            "Flex에 등록할 때까지 패널에 보관됩니다.",
            [line for line, _color in end_lines],
        )
        open_flex.assert_called_once_with()

    def test_prompt_start_and_edit_schedule_without_immediate_overtime_popup(self) -> None:
        for mode in ("accept", "edit"):
            with self.subTest(mode=mode):
                _FrozenDateTime.current = datetime(2026, 4, 6, 19, 0)
                wrike = self._new_wrike()
                root = _FakeRoot()
                wrike._Wrike__root = root
                wrike._Wrike__background_active = True
                wrike._Wrike__show_tooltip = Mock()
                store = wrike._Wrike__overtime_state_store
                day = date(2026, 4, 6)
                detected_at = datetime(2026, 4, 6, 18, 55)
                store.set_pending(day, detected_at, datetime(2026, 4, 6, 18, 0))

                if mode == "accept":
                    wrike._Wrike__panel_overtime_prompt_accept("18:55")
                else:
                    self.assertTrue(
                        wrike._Wrike__panel_overtime_prompt_edit(
                            "18:55", "18:54"
                        )
                    )

                wrike._Wrike__show_tooltip.assert_not_called()
                self.assertEqual(root.after_calls[-1][1], 600_000)

    def test_overtime_notice_interval_change_keeps_paused_stopped_and_disabled_guards(self) -> None:
        for mode in ("paused", "stopped", "disabled"):
            with self.subTest(mode=mode):
                _FrozenDateTime.current = datetime(2026, 4, 6, 19, 0)
                wrike = self._new_wrike()
                root = _FakeRoot()
                wrike._Wrike__root = root
                wrike._Wrike__background_active = True
                store = wrike._Wrike__overtime_state_store
                day = date(2026, 4, 6)
                store.set_pending(
                    day,
                    datetime(2026, 4, 6, 18, 5),
                    datetime(2026, 4, 6, 18, 0),
                )
                store.start(day, datetime(2026, 4, 6, 18, 6))
                wrike._Wrike__start_overtime_notice_timer(show_now=False)

                payload = {"overtime_notice_interval_sec": 60}
                if mode == "paused":
                    store.pause(day, datetime(2026, 4, 6, 18, 59))
                    wrike._Wrike__cancel_overtime_notice_timer()
                elif mode == "stopped":
                    store.complete(day, datetime(2026, 4, 6, 18, 59))
                    wrike._Wrike__cancel_overtime_notice_timer()
                else:
                    payload["monitor_enabled"] = False

                ok, error = wrike.update_settings(payload)
                self.assertTrue(ok, error)
                self.assertIsNone(wrike._Wrike__overtime_notice_after_id)

    def test_overtime_interval_ui_load_and_save_uses_seconds(self) -> None:
        backend = Mock()
        backend.get_settings_snapshot.return_value = {
            "overtime_notice_interval_sec": 90,
            "overtime_idle_pause_sec": 45,
            "overtime_idle_pause_enabled": True,
        }
        backend.update_settings.return_value = (True, None)
        view = WrikeSettingsView(None, backend)
        view._overtime_interval_var = _FakeVar()
        view._overtime_idle_seconds_var = _FakeVar()
        view._refresh_flex_status_from_backend = Mock()
        view._set_status = Mock()
        view._load_settings()
        self.assertEqual(view._overtime_interval_var.get(), "90")
        self.assertEqual(view._overtime_idle_seconds_var.get(), "45")
        backend.get_settings_snapshot.return_value = {
            "overtime_idle_pause_sec": 30,
        }
        view._load_settings()
        self.assertEqual(view._overtime_interval_var.get(), "600")

        view._token_var = _FakeVar("")
        view._daily_var = _FakeVar("8")
        view._tooltip_var = _FakeVar("6")
        view._monitor_interval_var = _FakeVar("5")
        view._flex_enabled_var = _FakeVar(False)
        view._flex_employee_number_var = _FakeVar("")
        view._flex_interval_var = _FakeVar("5")
        view._overtime_interval_var = _FakeVar("30")
        view._overtime_idle_enabled_var = _FakeVar(True)
        view._overtime_idle_seconds_var = _FakeVar("30")
        view._lunch_enabled_var = _FakeVar(True)
        view._lunch_start_var = _FakeVar("12:00")
        view._lunch_end_var = _FakeVar("13:00")
        view._ical_keywords_var = _FakeVar("")
        view._ical_interval_var = _FakeVar("15")

        view._save_settings()
        saved = backend.update_settings.call_args.args[0]
        self.assertEqual(saved["overtime_notice_interval_sec"], 30)
        self.assertEqual(saved["overtime_idle_pause_sec"], 30)
        self.assertNotIn("overtime_notice_interval_min", saved)
        self.assertNotIn("overtime_idle_pause_min", saved)

    def test_successful_settings_autosave_does_not_reschedule_from_normalization(self) -> None:
        backend = Mock()
        backend.update_settings.return_value = (True, None)
        root = _FakeRoot()
        view = WrikeSettingsView(root, backend)
        view._win = root
        view._token_var = _FakeVar("")
        view._daily_var = _FakeVar("8")
        view._tooltip_var = _FakeVar("6")
        view._monitor_interval_var = _FakeVar("5")
        view._flex_enabled_var = _FakeVar(False)
        view._flex_employee_number_var = _FakeVar("")
        view._flex_interval_var = _FakeVar("5")
        view._overtime_interval_var = _TraceFakeVar("30")
        view._overtime_idle_enabled_var = _FakeVar(True)
        view._overtime_idle_seconds_var = _TraceFakeVar("30")
        view._lunch_enabled_var = _FakeVar(True)
        view._lunch_start_var = _FakeVar("12:00")
        view._lunch_end_var = _FakeVar("13:00")
        view._ical_keywords_var = _FakeVar("")
        view._ical_interval_var = _FakeVar("15")
        view._refresh_flex_status_from_backend = Mock()
        view._set_status = Mock()
        view._bind_autosave_var(view._overtime_interval_var)
        view._bind_autosave_var(view._overtime_idle_seconds_var)

        # An actual edit schedules one save; normalization writes during that
        # save must not schedule another save, even for an unchanged value.
        view._overtime_interval_var.set("29")
        self.assertEqual(len(root.after_calls), 1)
        _after_id, delay_ms, callback = root.after_calls.pop(0)
        self.assertEqual(delay_ms, 350)
        callback()

        self.assertEqual(backend.update_settings.call_count, 1)
        self.assertEqual(root.after_calls, [])
        self.assertEqual(view._overtime_interval_var.get(), "30")
        self.assertEqual(view._overtime_idle_seconds_var.get(), "30")

    def test_panel_idle_autopause_toggle_updates_and_persists_settings(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 6, 19, 0)
        wrike = self._new_wrike()
        self.assertTrue(wrike._Wrike__overtime_idle_pause_enabled)

        wrike._Wrike__panel_overtime_idle_autopause()
        self.assertFalse(wrike._Wrike__overtime_idle_pause_enabled)
        self.assertIsNone(wrike._Wrike__overtime_idle_threshold_seconds())

        payload = json.loads(
            Path(wrike._Wrike__settings_path).read_text(encoding="utf-8")
        )
        self.assertFalse(payload["overtime_idle_pause_enabled"])

        wrike._Wrike__panel_overtime_idle_autopause()
        self.assertTrue(wrike._Wrike__overtime_idle_pause_enabled)
        payload = json.loads(
            Path(wrike._Wrike__settings_path).read_text(encoding="utf-8")
        )
        self.assertTrue(payload["overtime_idle_pause_enabled"])

    def test_panel_idle_autopause_toggle_failure_keeps_flag(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 6, 19, 0)
        wrike = self._new_wrike()
        self.assertTrue(wrike._Wrike__overtime_idle_pause_enabled)

        show_error = Mock()
        with (
            patch.object(wrike, "_Wrike__save_settings", return_value=False),
            patch.object(
                wrike, "_Wrike__show_panel_action_error", show_error
            ),
        ):
            wrike._Wrike__panel_overtime_idle_autopause()
        self.assertTrue(wrike._Wrike__overtime_idle_pause_enabled)
        show_error.assert_called_once()

    def test_update_settings_keeps_single_flex_poll_chain(self) -> None:
        wrike = self._new_wrike()
        root = _FakeRoot()
        wrike._Wrike__root = root
        wrike._Wrike__background_active = True
        wrike._Wrike__flex_enabled = True
        wrike._Wrike__flex_employee_number = "E12345"
        wrike._Wrike__flex_poll_interval_sec = 300

        ok, error = wrike.update_settings({"flex_poll_interval_sec": 300})
        self.assertTrue(ok, error)
        ok, error = wrike.update_settings({"flex_poll_interval_sec": 300})
        self.assertTrue(ok, error)

        flex_calls = [
            item
            for item in root.after_calls
            if item[2] == wrike._Wrike__flex_poll_tick
        ]
        self.assertEqual(len(flex_calls), 1)

    def test_overtime_prompt_edit_requires_current_context(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 6, 19, 0)
        wrike = self._new_wrike()
        store = wrike._Wrike__overtime_state_store
        day = date(2026, 4, 6)
        store.set_pending(
            day,
            datetime(2026, 4, 6, 18, 5),
            datetime(2026, 4, 6, 18, 0),
        )
        self.assertFalse(
            wrike._Wrike__panel_overtime_prompt_edit("17:59", "18:00")
        )
        self.assertEqual(store.get(day)["status"], "pending")
        self.assertTrue(
            wrike._Wrike__panel_overtime_prompt_edit("18:05", "18:00")
        )
        entry = store.get(day)
        self.assertEqual(entry["status"], "active")
        self.assertEqual(entry["started_at"], "2026-04-06T18:00:00")

    def test_overtime_end_keeps_record_pending_for_flex(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 6, 20, 30)
        wrike = self._new_wrike()
        store = wrike._Wrike__overtime_state_store
        day = date(2026, 4, 6)
        store.set_pending(
            day,
            datetime(2026, 4, 6, 18, 5),
            datetime(2026, 4, 6, 18, 0),
        )
        store.start(day, datetime(2026, 4, 6, 18, 6))
        with patch.object(
            wrike, "_Wrike__open_flex_worktime_page", return_value=True
        ) as opened:
            wrike._Wrike__panel_overtime_end()
        opened.assert_called_once_with()
        entry = store.get(day)
        self.assertEqual(entry["status"], "completed")
        self.assertTrue(entry["flex_pending"])
        self.assertEqual(store.flex_pending_days(), ["2026-04-06"])

        model = wrike._Wrike__build_worktime_panel_model()
        self.assertEqual(len(model.flex_pending), 1)
        record = model.flex_pending[0]
        self.assertEqual(record.date_key, "2026-04-06")
        self.assertEqual(record.start_time, "18:06")
        self.assertEqual(record.end_time, "20:30")
        self.assertEqual(record.net_minutes, 144)

    def test_flex_pending_edit_and_done_handlers(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 6, 21, 0)
        wrike = self._new_wrike()
        store = wrike._Wrike__overtime_state_store
        day = date(2026, 4, 6)
        store.set_pending(
            day,
            datetime(2026, 4, 6, 18, 5),
            datetime(2026, 4, 6, 18, 0),
        )
        store.start(day, datetime(2026, 4, 6, 18, 6))
        store.complete(day, datetime(2026, 4, 6, 20, 6))

        self.assertTrue(
            wrike._Wrike__panel_flex_pending_edit(
                "2026-04-06", "18:30", "20:45"
            )
        )
        entry = store.get(day)
        self.assertEqual(entry["started_at"], "2026-04-06T18:30:00")
        self.assertEqual(entry["ended_at"], "2026-04-06T20:45:00")
        self.assertTrue(entry["flex_pending"])

        self.assertFalse(
            wrike._Wrike__panel_flex_pending_edit(
                "2026-04-06", "20:00", "19:00"
            )
        )
        self.assertFalse(
            wrike._Wrike__panel_flex_pending_edit(
                "2026-04-07", "18:00", "19:00"
            )
        )
        # A 24:00 end is accepted and lands at midnight on the next day.
        self.assertTrue(
            wrike._Wrike__panel_flex_pending_edit(
                "2026-04-06", "18:30", "24:00"
            )
        )
        self.assertEqual(
            store.get(day)["ended_at"], "2026-04-07T00:00:00"
        )
        self.assertEqual(
            wrike._Wrike__build_worktime_panel_model().flex_pending[0].end_time,
            "24:00",
        )

        wrike._Wrike__panel_flex_pending_done("2026-04-06")
        self.assertFalse(store.get(day)["flex_pending"])
        self.assertEqual(store.flex_pending_days(), [])
        self.assertEqual(
            wrike._Wrike__build_worktime_panel_model().flex_pending, ()
        )

        # Completing again without a record must not raise.
        wrike._Wrike__panel_flex_pending_done("2026-04-06")
        self.assertFalse(store.get(day)["flex_pending"])

    def test_completed_overtime_raises_past_day_target_and_delta(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 8, 10, 0)
        wrike = self._new_wrike()
        store = wrike._Wrike__overtime_state_store
        monday = date(2026, 4, 6)
        store.set_pending(
            monday,
            datetime(2026, 4, 6, 18, 5),
            datetime(2026, 4, 6, 18, 0),
        )
        store.start(monday, datetime(2026, 4, 6, 18, 6))
        store.pause(monday, datetime(2026, 4, 6, 19, 6))
        store.resume(monday, datetime(2026, 4, 6, 19, 36))
        store.complete(monday, datetime(2026, 4, 6, 20, 6))
        wrike.update_workday_plan(monday, 8 * 60, None)
        wrike.update_workday_plan(date(2026, 4, 7), 8 * 60, None)
        wrike.update_workday_plan(date(2026, 4, 8), 8 * 60, "08:00")
        self._install_snapshot(
            wrike,
            self._fresh_snapshot(
                (9 * 60, 8 * 60, 4 * 60, 0, 0, 0, 0),
                generation=9,
                fetched_at=_FrozenDateTime.current,
            ),
        )

        model = wrike._Wrike__build_worktime_panel_model()
        monday_row = model.rows[0]
        # 8h plan + 1h30m net overtime (30m pause excluded) vs 9h recorded.
        self.assertIn("목표 9시간 30분", monday_row.summary)
        self.assertIn("초과근무 1시간 30분", monday_row.summary)
        self.assertIn("부족 30분", monday_row.summary)
        tuesday_row = model.rows[1]
        self.assertIn("딱 맞음", tuesday_row.summary)
        self.assertNotIn("초과근무", tuesday_row.summary)

    def test_active_overtime_extends_today_expected_minutes(self) -> None:
        _FrozenDateTime.current = datetime(2026, 4, 8, 19, 30)
        wrike = self._new_wrike()
        store = wrike._Wrike__overtime_state_store
        day = date(2026, 4, 8)
        wrike.update_workday_plan(day, 8 * 60, "09:00")
        store.set_pending(
            day,
            datetime(2026, 4, 8, 18, 5),
            datetime(2026, 4, 8, 18, 0),
        )
        store.start(day, datetime(2026, 4, 8, 18, 6))
        store.pause(day, datetime(2026, 4, 8, 19, 0))
        self._install_snapshot(
            wrike,
            self._fresh_snapshot(
                (0, 0, 8 * 60, 0, 0, 0, 0),
                generation=10,
                fetched_at=_FrozenDateTime.current,
            ),
        )

        model = wrike._Wrike__build_worktime_panel_model()
        # Paused since 19:00 -> 54 net overtime minutes; expected = 8h + 54m.
        self.assertIn("현재 기대 8시간 54분", model.rows[2].summary)
        self.assertTrue(
            any("초과근무 54분" in line.text for line in model.today_lines)
        )
        self.assertIn("부족 54분", model.rows[2].summary)

    def test_authoritative_pagination_token_is_strict_and_opaque(self) -> None:
        malformed_tokens = (
            None,
            "",
            " page-2",
            "page-2 ",
            7,
            ["page-2"],
            {"token": "page-2"},
        )
        first_entry = {"id": "a", "trackedDate": "2026-04-06", "hours": 1}
        for raw_token in malformed_tokens:
            with self.subTest(raw_token=raw_token):
                wrike = self._new_wrike()
                wrike._Wrike__api_get_json = Mock(
                    return_value={"data": [first_entry], "nextPageToken": raw_token}
                )

                items, error = wrike._Wrike__query_authoritative_timelogs_week(
                    "token",
                    "contact",
                    self._week_datetimes(),
                )

                self.assertIsNone(items)
                self.assertEqual(error, "invalid_response")

        opaque_token = "opaque token/+=:value"
        wrike = self._new_wrike()
        get_json = Mock(
            side_effect=[
                {"data": [first_entry], "nextPageToken": opaque_token},
                {"data": []},
            ]
        )
        wrike._Wrike__api_get_json = get_json

        items, error = wrike._Wrike__query_authoritative_timelogs_week(
            "token",
            "contact",
            self._week_datetimes(),
        )

        self.assertIsNone(error)
        self.assertEqual([item["id"] for item in items], ["a"])
        second_query = parse_qs(urlparse(get_json.call_args_list[1].args[0]).query)
        self.assertEqual(second_query["nextPageToken"], [opaque_token])

    def test_authoritative_empty_week_does_not_follow_wrike_placeholder_token(self) -> None:
        # Live Wrike v4 shape for a tracked-date range without timelogs: the
        # placeholder token is rejected with HTTP 400 invalid_parameter.
        empty_pages = {
            "with-response-size": {
                "kind": "timelogs",
                "data": [],
                "responseSize": 0,
                "nextPageToken": "IEAGXYZABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ab",
            },
            "without-response-size": {
                "kind": "timelogs",
                "data": [],
                "nextPageToken": "IEAGXYZABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ab",
            },
        }
        for name, page in empty_pages.items():
            with self.subTest(name=name):
                wrike = self._new_wrike()
                get_json = Mock(
                    side_effect=[
                        page,
                        AssertionError("placeholder token must not be followed"),
                    ]
                )
                wrike._Wrike__api_get_json = get_json

                items, error = wrike._Wrike__query_authoritative_timelogs_week(
                    "token",
                    "contact",
                    self._week_datetimes(),
                )

                self.assertIsNone(error)
                self.assertEqual(items, [])
                self.assertEqual(get_json.call_count, 1)

    def test_authoritative_pagination_stops_at_announced_response_size(self) -> None:
        wrike = self._new_wrike()
        get_json = Mock(
            side_effect=[
                {
                    "data": [
                        {"id": "a", "trackedDate": "2026-04-06", "hours": 1},
                        {"id": "b", "trackedDate": "2026-04-07", "hours": 1},
                    ],
                    "responseSize": 3,
                    "nextPageToken": "page-2",
                },
                {
                    "data": [
                        {"id": "c", "trackedDate": "2026-04-08", "minutes": 30},
                    ],
                    "nextPageToken": "trailing-placeholder",
                },
                AssertionError("trailing token after the full total must not be followed"),
            ]
        )
        wrike._Wrike__api_get_json = get_json

        items, error = wrike._Wrike__query_authoritative_timelogs_week(
            "token",
            "contact",
            self._week_datetimes(),
        )

        self.assertIsNone(error)
        self.assertEqual([item["id"] for item in items], ["a", "b", "c"])
        self.assertEqual(get_json.call_count, 2)

    def test_authoritative_end_of_result_is_trusted_below_announced_total(self) -> None:
        # Entries deleted between page requests (or duplicated across pages)
        # can leave fewer unique entries than page 1 announced.  Wrike's end
        # of result wins so the week is never pinned to an error again.
        endings = {
            "empty-page-with-token": {"data": [], "nextPageToken": "page-3"},
            "tokenless-page": {
                "data": [{"id": "a", "trackedDate": "2026-04-06", "hours": 1}],
            },
        }
        for name, second_page in endings.items():
            with self.subTest(name=name):
                wrike = self._new_wrike()
                get_json = Mock(
                    side_effect=[
                        {
                            "data": [
                                {"id": "a", "trackedDate": "2026-04-06", "hours": 1},
                            ],
                            "responseSize": 3,
                            "nextPageToken": "page-2",
                        },
                        second_page,
                        AssertionError("pagination must end here"),
                    ]
                )
                wrike._Wrike__api_get_json = get_json

                items, error = wrike._Wrike__query_authoritative_timelogs_week(
                    "token",
                    "contact",
                    self._week_datetimes(),
                )

                self.assertIsNone(error)
                self.assertEqual([item["id"] for item in items], ["a"])
                self.assertEqual(get_json.call_count, 2)
        log_text = (
            self.appdata / "windows-supporter" / "wrike.log"
        ).read_text(encoding="utf-8")
        self.assertIn("authoritative contact timelogs: 1 entries, 2 pages, announced 3", log_text)

    def test_authoritative_malformed_response_size_keeps_following_tokens(self) -> None:
        for raw_total in (True, "1", -1, 1.0, None):
            with self.subTest(raw_total=raw_total):
                wrike = self._new_wrike()
                get_json = Mock(
                    side_effect=[
                        {
                            "data": [
                                {"id": "a", "trackedDate": "2026-04-06", "hours": 1},
                            ],
                            "responseSize": raw_total,
                            "nextPageToken": "page-2",
                        },
                        {
                            "data": [
                                {"id": "b", "trackedDate": "2026-04-07", "hours": 1},
                            ],
                        },
                    ]
                )
                wrike._Wrike__api_get_json = get_json

                items, error = wrike._Wrike__query_authoritative_timelogs_week(
                    "token",
                    "contact",
                    self._week_datetimes(),
                )

                self.assertIsNone(error)
                self.assertEqual([item["id"] for item in items], ["a", "b"])
                self.assertEqual(get_json.call_count, 2)

    def test_empty_week_refresh_is_fresh_zero_instead_of_request_failed(self) -> None:
        wrike = self._new_wrike()
        wrike._Wrike__root = _FakeRoot()
        wrike._Wrike__background_active = True
        wrike._Wrike__wrike_api_token_session = "token"
        wrike._Wrike__resolve_contact_identity = Mock(
            return_value=("contact", "Integration User", None)
        )
        get_json = Mock(
            side_effect=[
                {
                    "kind": "timelogs",
                    "data": [],
                    "responseSize": 0,
                    "nextPageToken": "IEAGXYZABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ab",
                },
                None,
            ]
        )
        wrike._Wrike__api_get_json = get_json

        with patch("src.apps.Wrike.threading.Thread", _FakeThread):
            generation = wrike._Wrike__request_timelog_snapshot_refresh(force=True)
        _FakeThread.created[0].target()
        wrike._Wrike__drain_ui_queue()

        snapshot = wrike.get_timelog_snapshot()
        self.assertEqual(snapshot.generation, generation)
        self.assertEqual(snapshot.state, TimelogSnapshotState.FRESH)
        self.assertIsNone(snapshot.error_code)
        self.assertEqual(len(snapshot.days), 7)
        self.assertEqual(snapshot.recorded_minutes_for(date(2026, 4, 6)), 0)
        self.assertEqual(get_json.call_count, 1)

    def _query_authoritative_week(
        self,
        wrike: Wrike,
        *,
        entries: int = 1,
        pages: tuple[dict, ...] | None = None,
    ) -> None:
        payloads = list(pages) if pages is not None else [
            {
                "data": [
                    {"id": f"log-{index}", "trackedDate": "2026-04-06", "hours": 1}
                    for index in range(entries)
                ]
            }
        ]
        with patch.object(wrike, "_Wrike__api_get_json", side_effect=payloads):
            _items, error = wrike._Wrike__query_authoritative_timelogs_week(
                "token",
                "contact",
                self._week_datetimes(),
            )
        self.assertIsNone(error)

    def _authoritative_log_lines(self) -> list[str]:
        return [
            line
            for line in self._wrike_log_lines()
            if line.startswith("authoritative contact timelogs:")
        ]

    def test_unchanged_authoritative_result_is_logged_once_per_repeat_interval(self) -> None:
        # The monitor reads Wrike every 5 s; the unchanged line is a heartbeat.
        wrike = self._new_wrike()
        start = datetime(2026, 4, 6, 9, 0)
        for offset in (0, 5, 10, 150, 299):
            _FrozenDateTime.current = start + timedelta(seconds=offset)
            self._query_authoritative_week(wrike)
        self.assertEqual(
            self._authoritative_log_lines(),
            ["authoritative contact timelogs: 1 entries, 1 pages"],
        )

        _FrozenDateTime.current = start + timedelta(seconds=300)
        self._query_authoritative_week(wrike)
        self.assertEqual(len(self._authoritative_log_lines()), 2)

        # The interval is counted from the line that was written last.
        _FrozenDateTime.current = start + timedelta(seconds=599)
        self._query_authoritative_week(wrike)
        self.assertEqual(len(self._authoritative_log_lines()), 2)
        _FrozenDateTime.current = start + timedelta(seconds=600)
        self._query_authoritative_week(wrike)
        self.assertEqual(len(self._authoritative_log_lines()), 3)

    def test_changed_authoritative_result_is_logged_at_once(self) -> None:
        wrike = self._new_wrike()
        start = datetime(2026, 4, 6, 9, 0)
        for offset, entries in ((0, 1), (5, 2), (10, 2), (15, 1)):
            _FrozenDateTime.current = start + timedelta(seconds=offset)
            self._query_authoritative_week(wrike, entries=entries)

        # Only the latest line counts: 1 entries again differs from 2 entries.
        self.assertEqual(
            self._authoritative_log_lines(),
            [
                "authoritative contact timelogs: 1 entries, 1 pages",
                "authoritative contact timelogs: 2 entries, 1 pages",
                "authoritative contact timelogs: 1 entries, 1 pages",
            ],
        )

    def test_pages_and_announced_total_are_part_of_the_authoritative_result(self) -> None:
        wrike = self._new_wrike()
        entry = {"id": "a", "trackedDate": "2026-04-06", "hours": 1}
        self._query_authoritative_week(wrike, pages=({"data": [entry]},))
        self._query_authoritative_week(
            wrike,
            pages=(
                {"data": [entry], "nextPageToken": "page-2"},
                {"data": []},
            ),
        )
        self._query_authoritative_week(
            wrike,
            pages=(
                {"data": [entry], "responseSize": 3, "nextPageToken": "page-2"},
                {"data": [entry]},
            ),
        )
        # Same text as the line before: unchanged, not written again.
        self._query_authoritative_week(
            wrike,
            pages=(
                {"data": [entry], "responseSize": 3, "nextPageToken": "page-2"},
                {"data": [entry]},
            ),
        )

        self.assertEqual(
            self._authoritative_log_lines(),
            [
                "authoritative contact timelogs: 1 entries, 1 pages",
                "authoritative contact timelogs: 1 entries, 2 pages",
                "authoritative contact timelogs: 1 entries, 2 pages, announced 3",
            ],
        )

    def test_authoritative_line_is_written_again_when_the_clock_was_set_back(self) -> None:
        wrike = self._new_wrike()
        self._query_authoritative_week(wrike)

        _FrozenDateTime.current = datetime(2026, 4, 6, 8, 59, 50)
        self._query_authoritative_week(wrike)
        self.assertEqual(len(self._authoritative_log_lines()), 2)

        # The interval restarts from the line written after the clock change.
        _FrozenDateTime.current = datetime(2026, 4, 6, 8, 59, 55)
        self._query_authoritative_week(wrike)
        self.assertEqual(len(self._authoritative_log_lines()), 2)

    def test_authoritative_line_is_written_when_the_interval_cannot_be_computed(self) -> None:
        # A time that cannot be compared with the last one is not "recent".
        wrike = self._new_wrike()
        self._query_authoritative_week(wrike)

        _FrozenDateTime.current = datetime(2026, 4, 6, 9, 0, 5, tzinfo=timezone.utc)
        self._query_authoritative_week(wrike)

        self.assertEqual(len(self._authoritative_log_lines()), 2)

    def _run_refresh_sequence(self, answers: list, identities: list) -> None:
        # Four refreshes five seconds apart; Wrike answers as listed.
        wrike = self._new_wrike()
        wrike._Wrike__root = _FakeRoot()
        wrike._Wrike__background_active = True
        wrike._Wrike__wrike_api_token_session = "token"
        wrike._Wrike__resolve_contact_identity = Mock(side_effect=identities)
        wrike._Wrike__api_get_json = Mock(side_effect=answers)

        for step in range(4):
            _FrozenDateTime.current = datetime(2026, 4, 6, 9, 0, 5 * step)
            with patch("src.apps.Wrike.threading.Thread", _FakeThread):
                wrike._Wrike__request_timelog_snapshot_refresh(force=True)
            _FakeThread.created[-1].target()
            wrike._Wrike__drain_ui_queue()

    def test_authoritative_line_is_written_again_after_a_failed_refresh(self) -> None:
        ok = {"data": [{"id": "a", "trackedDate": "2026-04-06", "hours": 1}]}
        identity = ("contact", "Integration User", None)

        # ok, Wrike answers with an error, ok again right after it, then unchanged.
        self._run_refresh_sequence([ok, None, ok, ok], [identity] * 4)

        self.assertEqual(
            self._authoritative_log_lines(),
            ["authoritative contact timelogs: 1 entries, 1 pages"] * 2,
        )

    def test_authoritative_line_is_written_again_after_a_contact_failure(self) -> None:
        ok = {"data": [{"id": "a", "trackedDate": "2026-04-06", "hours": 1}]}
        identity = ("contact", "Integration User", None)
        no_contact = (None, None, "contact_not_found")

        # The second refresh finds no contact and makes no timelog request.
        self._run_refresh_sequence([ok, ok, ok], [identity, no_contact, identity, identity])

        self.assertEqual(
            self._authoritative_log_lines(),
            ["authoritative contact timelogs: 1 entries, 1 pages"] * 2,
        )

    def test_authoritative_line_is_written_again_after_a_refresh_that_raised(self) -> None:
        ok = {"data": [{"id": "a", "trackedDate": "2026-04-06", "hours": 1}]}
        identity = ("contact", "Integration User", None)

        self._run_refresh_sequence(
            [ok, RuntimeError("unreadable answer"), ok, ok],
            [identity] * 4,
        )

        self.assertEqual(
            self._authoritative_log_lines(),
            ["authoritative contact timelogs: 1 entries, 1 pages"] * 2,
        )
        self.assertIn(
            "authoritative timelog refresh failed: RuntimeError('unreadable answer')",
            self._wrike_log_lines(),
        )

    def test_authoritative_failures_are_logged_every_time(self) -> None:
        wrike = self._new_wrike()
        self._query_authoritative_week(wrike)

        def refused(*_args, **_kwargs):
            raise urllib.error.HTTPError(
                "https://www.wrike.com/api/v4/contacts/contact/timelogs",
                503,
                "Service Unavailable",
                {},
                io.BytesIO(b"{}"),
            )

        for _attempt in range(3):
            with patch("src.apps.Wrike.urllib.request.urlopen", side_effect=refused):
                items, error = wrike._Wrike__query_authoritative_timelogs_week(
                    "token",
                    "contact",
                    self._week_datetimes(),
                )
            self.assertIsNone(items)
            self.assertEqual(error, "request_failed")

        failures = [
            line
            for line in self._wrike_log_lines()
            if line.startswith("api http error: 503")
        ]
        self.assertEqual(len(failures), 3)

    def _flex_ready_wrike(self) -> tuple[Wrike, list]:
        wrike = self._new_wrike()
        wrike._Wrike__root = _FakeRoot()
        wrike._Wrike__background_active = True
        wrike._Wrike__flex_enabled = True
        wrike._Wrike__flex_employee_number = "E-42"
        tooltips: list = []

        def capture_tooltip(_root, text, lines=None, duration_ms=None, **_kwargs):
            tooltips.append((text, list(lines or []), duration_ms))

        wrike._Wrike__show_tooltip = capture_tooltip
        return wrike, tooltips

    @staticmethod
    def _flex_submit(outcome, login_outcome=(True, None)) -> Mock:
        """Browser-job stand-in: ``login`` jobs get ``login_outcome``."""

        def respond(kind, payload=None, **_kwargs):
            _ = payload
            return login_outcome if kind == "login" else outcome

        return Mock(side_effect=respond)

    @staticmethod
    def _flex_calls(submit: Mock, kind: str) -> list:
        return [call for call in submit.call_args_list if call.args[0] == kind]

    def _run_flex_sync_once(
        self,
        wrike: Wrike,
        outcome,
        *,
        announce: bool = False,
        login_outcome=(True, None),
    ):
        started = []

        class _ArgsThread:
            def __init__(self, target=None, args=(), daemon=None):
                self.target = target
                self.args = args
                started.append(self)

            def start(self):
                return None

        submit = self._flex_submit(outcome, login_outcome)
        wrike._Wrike__submit_flex_browser_job = submit
        with patch("src.apps.Wrike.threading.Thread", _ArgsThread):
            self.assertTrue(
                wrike._Wrike__request_flex_sync(force=True, announce=announce)
            )
        self.assertEqual(wrike._Wrike__flex_state, "loading")
        self.assertEqual(len(started), 1)
        started[0].target(*started[0].args)
        wrike._Wrike__drain_ui_queue()
        return submit

    def _run_flex_window_event(
        self,
        wrike: Wrike,
        event: str,
        mode: str,
        detail=None,
        *,
        sync_outcome=None,
        login_outcome=(True, None),
    ):
        """Deliver a worker window event; run the sync it starts, if any."""

        started = []

        class _ArgsThread:
            def __init__(self, target=None, args=(), daemon=None):
                self.target = target
                self.args = args
                started.append(self)

            def start(self):
                return None

        submit = self._flex_submit(sync_outcome, login_outcome)
        wrike._Wrike__submit_flex_browser_job = submit
        with patch("src.apps.Wrike.threading.Thread", _ArgsThread):
            wrike._Wrike__apply_flex_window_event(event, mode, detail)
            index = 0
            while index < len(started):
                thread = started[index]
                index += 1
                thread.target(*thread.args)
                wrike._Wrike__drain_ui_queue()
        return submit, started

    def _wrike_log_lines(self) -> list[str]:
        log_path = self.appdata / "windows-supporter" / "wrike.log"
        if not log_path.exists():
            return []
        return [
            line.split("] ", 1)[-1]
            for line in log_path.read_text(encoding="utf-8").splitlines()
        ]

    def test_flex_login_expiry_opens_the_login_window_once_per_expiry(self) -> None:
        wrike, tooltips = self._flex_ready_wrike()
        login_required = ("Flex 로그인이 필요합니다.", "login_required")

        submit = self._run_flex_sync_once(wrike, (False, login_required))

        # Periodic syncs mark themselves as background reads.
        self.assertTrue(self._flex_calls(submit, "sync")[-1].args[1][4])
        login_calls = self._flex_calls(submit, "login")
        self.assertEqual(len(login_calls), 1)
        # A background expiry opens the window without taking the foreground
        # and without blocking the Tk thread on the browser launch.
        self.assertEqual(
            login_calls[0].args[1], {
                "source": "periodic", "activate": False,
                "automatic_generation": wrike._Wrike__automatic_ui_generation,
            }
        )
        self.assertFalse(login_calls[0].kwargs["wait"])
        status = wrike._Wrike__flex_status_snapshot()
        self.assertEqual(status["state"], "error")
        self.assertEqual(status["error_code"], "login_required")
        model = wrike._Wrike__build_worktime_panel_model()
        self.assertIn("Flex 로그인 필요", model.sync_text)
        self.assertNotIn("Flex error", model.sync_text)
        self.assertEqual(model.sync_state, "warning")
        # The notice waits for the worker to report the window.
        self.assertEqual(tooltips, [])

        self._run_flex_window_event(
            wrike, "opened", "login", {"result": "opened", "source": "periodic"}
        )
        self.assertEqual([item[0] for item in tooltips], ["Flex 로그인 필요"])
        self.assertIn("로그인 창을 열었습니다", tooltips[0][1][0][0])
        status = wrike._Wrike__flex_status_snapshot()
        self.assertTrue(status["login_window_open"])
        self.assertIn("열린 Flex 로그인 창", status["error"])
        self.assertIn(
            "flex login window opened: source=periodic", self._wrike_log_lines()
        )

        # The 5-minute retry keeps failing: no second window, no log spam.
        submit = self._run_flex_sync_once(wrike, (False, login_required))
        self.assertEqual(self._flex_calls(submit, "login"), [])
        self.assertEqual(len(tooltips), 1)
        self.assertEqual(
            self._wrike_log_lines().count("flex sync failed: code=login_required"),
            1,
        )

        self._run_flex_sync_once(wrike, (True, {}))
        status = wrike._Wrike__flex_status_snapshot()
        self.assertEqual(status["state"], "fresh")
        self.assertEqual(status["error_code"], "")
        self.assertFalse(status["login_window_open"])
        self.assertIn(
            "flex sync recovered after code=login_required",
            self._wrike_log_lines(),
        )
        model = wrike._Wrike__build_worktime_panel_model()
        self.assertIn("Flex fresh", model.sync_text)
        self.assertNotEqual(model.sync_state, "warning")

        # The next expiry opens the window again.
        submit = self._run_flex_sync_once(wrike, (False, login_required))
        self.assertEqual(len(self._flex_calls(submit, "login")), 1)

    def test_manual_flex_sync_login_expiry_opens_the_login_window_in_front(self) -> None:
        wrike, tooltips = self._flex_ready_wrike()
        login_required = (False, ("Flex 로그인이 필요합니다.", "login_required"))

        submit = self._run_flex_sync_once(wrike, login_required, announce=True)

        self.assertFalse(self._flex_calls(submit, "sync")[-1].args[1][4])
        login_calls = self._flex_calls(submit, "login")
        self.assertEqual(len(login_calls), 1)
        self.assertEqual(
            login_calls[0].args[1], {
                "source": "manual", "activate": True,
                "automatic_generation": wrike._Wrike__automatic_ui_generation,
            }
        )
        # "Flex 로그인 · 지금 동기화" reports the login window, not a failure.
        self.assertEqual(tooltips, [])
        self.assertIn(
            "로그인 창을 여는 중", wrike._Wrike__flex_status_snapshot()["error"]
        )

        # Every explicit click opens it, even within the same expiry.
        submit = self._run_flex_sync_once(wrike, login_required, announce=True)
        self.assertEqual(len(self._flex_calls(submit, "login")), 1)
        self.assertEqual(tooltips, [])

    def test_flex_login_finished_in_the_window_syncs_and_announces_it(self) -> None:
        wrike, tooltips = self._flex_ready_wrike()
        self._run_flex_sync_once(
            wrike, (False, ("Flex 로그인이 필요합니다.", "login_required"))
        )
        self._run_flex_window_event(
            wrike, "opened", "login", {"result": "opened", "source": "periodic"}
        )
        schedule_day = date(2026, 4, 6)

        submit, started = self._run_flex_window_event(
            wrike,
            "logged_in",
            "login",
            sync_outcome=(True, {schedule_day: object()}),
        )

        sync_calls = self._flex_calls(submit, "sync")
        self.assertEqual(len(sync_calls), 1)
        self.assertEqual(len(started), 1)
        self.assertEqual(self._flex_calls(submit, "login"), [])
        status = wrike._Wrike__flex_status_snapshot()
        self.assertEqual(status["state"], "fresh")
        self.assertFalse(status["login_window_open"])
        self.assertEqual(tooltips[-1][0], "Flex 로그인 완료")
        self.assertIn("근무 일정 1일 반영", tooltips[-1][1][0][0])
        self.assertIn(
            "flex login finished in the app login window", self._wrike_log_lines()
        )

    def test_flex_login_window_closed_without_login_syncs_once_without_reopening(self) -> None:
        wrike, tooltips = self._flex_ready_wrike()
        login_required = (False, ("Flex 로그인이 필요합니다.", "login_required"))
        self._run_flex_sync_once(wrike, login_required)
        self._run_flex_window_event(
            wrike, "opened", "login", {"result": "opened", "source": "periodic"}
        )

        submit, _started = self._run_flex_window_event(
            wrike, "closed", "login", sync_outcome=login_required
        )

        self.assertEqual(len(self._flex_calls(submit, "sync")), 1)
        # Closed by the employee: the same expiry does not reopen it.
        self.assertEqual(self._flex_calls(submit, "login"), [])
        status = wrike._Wrike__flex_status_snapshot()
        self.assertEqual(status["state"], "error")
        self.assertFalse(status["login_window_open"])
        self.assertIn("Flex 로그인 · 지금 동기화", status["error"])
        self.assertEqual([item[0] for item in tooltips], ["Flex 로그인 필요"])
        self.assertIn("flex window closed: mode=login", self._wrike_log_lines())

    def test_flex_login_not_kept_after_the_window_does_not_reopen_it(self) -> None:
        wrike, tooltips = self._flex_ready_wrike()
        login_required = (False, ("Flex 로그인이 필요합니다.", "login_required"))
        self._run_flex_sync_once(wrike, login_required)
        self._run_flex_window_event(
            wrike, "opened", "login", {"result": "opened", "source": "periodic"}
        )

        submit, _started = self._run_flex_window_event(
            wrike, "logged_in", "login", sync_outcome=login_required
        )

        self.assertEqual(self._flex_calls(submit, "login"), [])
        self.assertEqual(tooltips[-1][0], "Flex 로그인 확인 실패")
        # The fallback is the window the app never closes by itself.
        self.assertIn("Flex 웹 열기", tooltips[-1][1][1][0])
        status = wrike._Wrike__flex_status_snapshot()
        self.assertEqual(status["state"], "error")
        self.assertIn("Flex 웹 열기", status["error"])

    def test_employee_window_close_triggers_an_immediate_background_sync(self) -> None:
        wrike, tooltips = self._flex_ready_wrike()

        submit, _started = self._run_flex_window_event(
            wrike, "closed", "window", sync_outcome=(True, {})
        )

        sync_calls = self._flex_calls(submit, "sync")
        self.assertEqual(len(sync_calls), 1)
        self.assertTrue(sync_calls[0].args[1][4])
        self.assertEqual(wrike._Wrike__flex_status_snapshot()["state"], "fresh")
        # Not an announced sync: no tooltip for a routine refresh.
        self.assertEqual(tooltips, [])

    def test_window_event_during_a_running_sync_resyncs_after_it(self) -> None:
        wrike, _tooltips = self._flex_ready_wrike()
        started = []

        class _ArgsThread:
            def __init__(self, target=None, args=(), daemon=None):
                self.target = target
                self.args = args
                started.append(self)

            def start(self):
                return None

        deferred = (
            False,
            ("Flex 창이 열려 있어 백그라운드 동기화를 미뤘습니다.", "login_window_open"),
        )
        outcomes = [deferred, (True, {})]

        def respond(kind, payload=None, **_kwargs):
            _ = payload
            return outcomes.pop(0) if kind == "sync" else (True, None)

        submit = Mock(side_effect=respond)
        wrike._Wrike__submit_flex_browser_job = submit
        with patch("src.apps.Wrike.threading.Thread", _ArgsThread):
            self.assertTrue(wrike._Wrike__request_flex_sync(force=True))
            # The employee closes the window while that sync is in flight.
            wrike._Wrike__apply_flex_window_event("closed", "window", None)
            self.assertEqual(len(started), 1)
            started[0].target(*started[0].args)
            wrike._Wrike__drain_ui_queue()
            self.assertEqual(len(started), 2)
            self.assertEqual(started[1].args[3], "window_closed")
            started[1].target(*started[1].args)
            wrike._Wrike__drain_ui_queue()

        self.assertEqual(len(self._flex_calls(submit, "sync")), 2)
        self.assertEqual(wrike._Wrike__flex_status_snapshot()["state"], "fresh")

    def test_login_pending_deferral_keeps_login_required_on_the_panel(self) -> None:
        wrike, _tooltips = self._flex_ready_wrike()
        self._run_flex_sync_once(
            wrike, (False, ("Flex 로그인이 필요합니다.", "login_required"))
        )
        pending = (
            False,
            (
                "Flex 로그인 창에서 로그인을 기다리고 있어 백그라운드 동기화를 미뤘습니다.",
                "login_pending",
            ),
        )

        self._run_flex_sync_once(wrike, pending)
        self._run_flex_sync_once(wrike, pending)

        status = wrike._Wrike__flex_status_snapshot()
        self.assertEqual(status["state"], "deferred")
        self.assertEqual(status["error_code"], "login_pending")
        model = wrike._Wrike__build_worktime_panel_model()
        self.assertIn("Flex 로그인 필요", model.sync_text)
        self.assertNotIn("동기화 대기", model.sync_text)
        self.assertEqual(model.sync_state, "warning")
        self.assertEqual(
            self._wrike_log_lines().count("flex sync deferred: waiting for Flex login"),
            1,
        )

    def test_login_window_open_failure_gives_guidance_that_can_work(self) -> None:
        wrike, tooltips = self._flex_ready_wrike()

        self._run_flex_sync_once(
            wrike,
            (False, ("Flex 로그인이 필요합니다.", "login_required")),
            login_outcome=(False, ("Flex 로그인 브라우저를 시작하지 못했습니다.", "worker_start_failed")),
        )

        self.assertEqual([item[0] for item in tooltips], ["Flex 로그인 필요"])
        # The app's browser failed: 'Flex 웹 열기' would fail the same way.
        guidance = tooltips[0][1][1][0]
        self.assertIn("앱을 다시 시작한 뒤", guidance)
        self.assertIn("'Flex 로그인 · 지금 동기화'", guidance)
        self.assertNotIn("Flex 웹 열기", guidance)
        status = wrike._Wrike__flex_status_snapshot()
        self.assertFalse(status["login_window_open"])
        self.assertIn("앱을 다시 시작한 뒤", status["error"])
        self.assertIn(
            "flex login window open failed: code=worker_start_failed source=periodic",
            self._wrike_log_lines(),
        )

        # A navigation failure means Flex did not answer, not a broken browser.
        self._run_flex_window_event(
            wrike,
            "open_failed",
            "login",
            {"code": "navigation_failed", "source": "manual"},
        )
        self.assertIn("네트워크를 확인한 뒤", tooltips[-1][1][1][0])

    def test_manual_sync_while_the_login_window_waits_points_to_it(self) -> None:
        wrike, tooltips = self._flex_ready_wrike()
        self._run_flex_sync_once(
            wrike, (False, ("Flex 로그인이 필요합니다.", "login_required"))
        )
        self._run_flex_window_event(
            wrike, "opened", "login", {"result": "opened", "source": "periodic"}
        )

        submit = self._run_flex_sync_once(
            wrike,
            (
                False,
                ("Flex 로그인 창에서 로그인을 기다리고 있어 백그라운드 동기화를 미뤘습니다.", "login_pending"),
            ),
            announce=True,
        )

        self.assertEqual(self._flex_calls(submit, "login"), [])
        self.assertEqual(tooltips[-1][0], "Flex 로그인 필요")
        self.assertIn("열려 있는 Flex 로그인 창", tooltips[-1][1][0][0])
        self.assertTrue(wrike._Wrike__flex_status_snapshot()["login_window_open"])

    def test_manual_login_expiry_keeps_the_settings_view_waiting_for_the_window(self) -> None:
        wrike, _tooltips = self._flex_ready_wrike()
        # No "opened" event yet: the worker is still launching Chromium.
        self._run_flex_sync_once(
            wrike, (False, ("Flex 로그인이 필요합니다.", "login_required")), announce=True
        )

        class _Backend:
            def get_settings_snapshot(self):
                return {
                    "flex_employee_number": "E-42",
                    "flex_status": wrike._Wrike__flex_status_snapshot(),
                }

        class _Var:
            def __init__(self):
                self.value = ""

            def get(self):
                return self.value

            def set(self, value):
                self.value = value

        class _Label:
            def configure(self, **_kwargs):
                return None

        class _Win:
            def __init__(self):
                self.after_delays = []

            def after(self, delay, _callback):
                self.after_delays.append(int(delay))
                return "after-1"

        view = WrikeSettingsView(None, _Backend())
        view._win = _Win()
        view._status_var = _Var()
        view._status_label = _Label()
        view._flex_status_var = _Var()
        view._flex_sync_feedback_active = True
        view._flex_status_poll_started_at = time.monotonic()

        view._poll_flex_status()

        self.assertNotIn("실패", view._status_var.get())
        self.assertIn("로그인 창을 여는 중", view._status_var.get())
        self.assertTrue(view._flex_sync_feedback_active)
        self.assertEqual(view._win.after_delays, [1500])

    def test_replaced_window_logs_why_it_went_away(self) -> None:
        wrike, _tooltips = self._flex_ready_wrike()

        self._run_flex_window_event(
            wrike, "replaced", "window", {"reason": "window_closed"}
        )
        self._run_flex_window_event(
            wrike, "replaced", "window", {"reason": "explicit_sync"}
        )

        log_lines = self._wrike_log_lines()
        self.assertIn("flex window closed before a background sync: mode=window", log_lines)
        self.assertIn("flex window replaced by an explicit sync: mode=window", log_lines)

    def test_stopping_or_disabling_flex_closes_the_apps_login_window(self) -> None:
        wrike, _tooltips = self._flex_ready_wrike()

        class _AliveThread:
            def is_alive(self):
                return True

        jobs: queue.Queue = queue.Queue()
        wrike._Wrike__flex_browser_worker_thread = _AliveThread()
        wrike._Wrike__flex_browser_queue = jobs
        wrike._Wrike__flex_login_window_open = True

        # The dashboard background toggle stops Wrike without a shutdown.
        wrike.stop_background()

        self.assertEqual(jobs.get_nowait()[0], "close_login")
        self.assertFalse(wrike._Wrike__flex_status_snapshot()["login_window_open"])

        wrike._Wrike__background_active = True
        wrike._Wrike__submit_flex_browser_job = self._flex_submit((True, {}))
        ok, error = wrike.update_settings({"flex_enabled": False})
        self.assertTrue(ok, error)
        kinds = []
        while not jobs.empty():
            kinds.append(jobs.get_nowait()[0])
        self.assertIn("close_login", kinds)

    def test_login_window_opened_after_a_stop_is_closed_without_a_notice(self) -> None:
        wrike, tooltips = self._flex_ready_wrike()
        self._run_flex_sync_once(
            wrike, (False, ("Flex 로그인이 필요합니다.", "login_required"))
        )

        class _AliveThread:
            def is_alive(self):
                return True

        jobs: queue.Queue = queue.Queue()
        wrike._Wrike__flex_browser_worker_thread = _AliveThread()
        wrike._Wrike__flex_browser_queue = jobs

        wrike.stop_background()

        status = wrike._Wrike__flex_status_snapshot()
        self.assertFalse(status["login_window_open"])
        # No promise of a window that the stop just closed.
        self.assertNotIn("여는 중", status["error"])
        self.assertIn("Flex 로그인 · 지금 동기화", status["error"])
        while not jobs.empty():
            jobs.get_nowait()

        # The login job queued before the stop still reports its window.
        wrike._Wrike__apply_flex_window_event(
            "opened", "login", {"result": "opened", "source": "periodic"}
        )

        self.assertEqual(tooltips, [])
        self.assertFalse(wrike._Wrike__flex_status_snapshot()["login_window_open"])
        self.assertEqual(jobs.get_nowait()[0], "close_login")
        self.assertIn(
            "flex login window opened after background stopped; closing: source=periodic",
            self._wrike_log_lines(),
        )

    def test_close_request_never_starts_a_worker(self) -> None:
        wrike, _tooltips = self._flex_ready_wrike()
        self.assertIsNone(wrike._Wrike__flex_browser_worker_thread)

        wrike.stop_background()

        self.assertIsNone(wrike._Wrike__flex_browser_worker_thread)
        self.assertTrue(wrike._Wrike__flex_browser_queue.empty())

    def test_stop_background_drops_a_pending_window_follow_up(self) -> None:
        wrike, _tooltips = self._flex_ready_wrike()
        started = []

        class _ArgsThread:
            def __init__(self, target=None, args=(), daemon=None):
                self.target = target
                self.args = args
                started.append(self)

            def start(self):
                return None

        wrike._Wrike__submit_flex_browser_job = self._flex_submit((True, {}))
        with patch("src.apps.Wrike.threading.Thread", _ArgsThread):
            self.assertTrue(wrike._Wrike__request_flex_sync(force=True))
            wrike._Wrike__apply_flex_window_event("closed", "window", None)
        self.assertEqual(wrike._Wrike__flex_resync_pending, "window_closed")

        wrike.stop_background()

        self.assertEqual(wrike._Wrike__flex_resync_pending, "")

    def test_login_expiry_with_an_open_employee_window_waits_for_that_window(self) -> None:
        wrike, tooltips = self._flex_ready_wrike()
        self._run_flex_sync_once(
            wrike, (False, ("Flex 로그인이 필요합니다.", "login_required"))
        )

        self._run_flex_window_event(
            wrike, "opened", "login", {"result": "already_open", "source": "periodic"}
        )

        status = wrike._Wrike__flex_status_snapshot()
        self.assertTrue(status["login_window_open"])
        self.assertIn("열려 있는 Flex 창", status["error"])
        self.assertIn("열려 있는 Flex 창", tooltips[-1][1][0][0])
        self.assertIn(
            "flex login window already open: source=periodic",
            self._wrike_log_lines(),
        )

        self._run_flex_window_event(
            wrike, "closed", "window", sync_outcome=(True, {})
        )
        status = wrike._Wrike__flex_status_snapshot()
        self.assertEqual(status["state"], "fresh")
        self.assertFalse(status["login_window_open"])

    def test_replaced_login_window_is_not_treated_as_an_employee_close(self) -> None:
        wrike, _tooltips = self._flex_ready_wrike()
        self._run_flex_sync_once(
            wrike, (False, ("Flex 로그인이 필요합니다.", "login_required"))
        )
        self._run_flex_window_event(
            wrike, "opened", "login", {"result": "opened", "source": "periodic"}
        )

        submit, started = self._run_flex_window_event(wrike, "replaced", "login")

        self.assertEqual(started, [])
        self.assertEqual(submit.call_args_list, [])
        self.assertFalse(wrike._Wrike__flex_status_snapshot()["login_window_open"])

    def test_other_flex_failures_keep_their_code_visible(self) -> None:
        wrike, tooltips = self._flex_ready_wrike()

        self._run_flex_sync_once(
            wrike,
            (False, ("Flex 근무 기록 화면에서 ...", "schedule_not_found")),
        )

        model = wrike._Wrike__build_worktime_panel_model()
        self.assertIn("Flex error · schedule_not_found", model.sync_text)
        self.assertEqual(model.sync_state, "warning")
        self.assertEqual(tooltips, [])
        self.assertIn(
            "flex sync failed: code=schedule_not_found",
            self._wrike_log_lines(),
        )

    def test_deferred_flex_sync_reports_open_window_instead_of_loading(self) -> None:
        wrike, tooltips = self._flex_ready_wrike()
        self._run_flex_sync_once(
            wrike,
            (False, ("Flex 로그인이 필요합니다.", "login_required")),
        )
        deferred = (
            False,
            ("Flex 창이 열려 있어 백그라운드 동기화를 미뤘습니다.", "login_window_open"),
        )

        self._run_flex_sync_once(wrike, deferred)
        self._run_flex_sync_once(wrike, deferred)

        status = wrike._Wrike__flex_status_snapshot()
        self.assertEqual(status["state"], "deferred")
        self.assertEqual(status["error_code"], "login_window_open")
        self.assertFalse(wrike._Wrike__flex_sync_running)
        model = wrike._Wrike__build_worktime_panel_model()
        self.assertIn("Flex 창 열림 · 동기화 대기", model.sync_text)
        self.assertNotEqual(model.sync_state, "warning")
        # The login window was requested once; its notice comes with the
        # worker's "opened" event, which this test does not deliver.
        self.assertEqual(tooltips, [])
        log_lines = self._wrike_log_lines()
        self.assertEqual(
            log_lines.count("flex sync deferred: headed Flex window is open"),
            1,
        )
        self.assertEqual(log_lines.count("flex sync failed: code=login_required"), 1)

        # The deferrals read nothing, so the same failure after the window
        # closes is the same failure: not logged again, and the same expiry
        # does not open a second login window.
        submit = self._run_flex_sync_once(
            wrike,
            (False, ("Flex 로그인이 필요합니다.", "login_required")),
        )
        self.assertEqual(
            self._wrike_log_lines().count("flex sync failed: code=login_required"),
            1,
        )
        self.assertEqual(self._flex_calls(submit, "login"), [])
        self.assertEqual(tooltips, [])

    def test_recovery_after_a_deferred_login_wait_is_logged(self) -> None:
        wrike, _tooltips = self._flex_ready_wrike()
        self._run_flex_sync_once(
            wrike, (False, ("Flex 로그인이 필요합니다.", "login_required"))
        )
        pending = (
            False,
            ("Flex 로그인 창에서 로그인을 기다리고 있어 백그라운드 동기화를 미뤘습니다.", "login_pending"),
        )
        self._run_flex_sync_once(wrike, pending)

        self._run_flex_sync_once(wrike, (True, {}))

        self.assertIn(
            "flex sync recovered after code=login_required",
            self._wrike_log_lines(),
        )

    def test_flex_reconfiguration_logs_the_new_configurations_first_failure(self) -> None:
        wrike, _tooltips = self._flex_ready_wrike()
        wrike._Wrike__flex_poll_interval_sec = 300
        login_required = (False, ("Flex 로그인이 필요합니다.", "login_required"))
        self._run_flex_sync_once(wrike, login_required)
        started = []

        class _ArgsThread:
            def __init__(self, target=None, args=(), daemon=None):
                self.target = target
                self.args = args
                started.append(self)

            def start(self):
                return None

        wrike._Wrike__submit_flex_browser_job = Mock(return_value=login_required)
        with patch("src.apps.Wrike.threading.Thread", _ArgsThread):
            ok, error = wrike.update_settings({"flex_poll_interval_sec": 600})
        self.assertTrue(ok, error)
        flex_threads = [
            thread
            for thread in started
            if "run_flex_sync" in str(getattr(thread.target, "__name__", ""))
        ]
        self.assertEqual(len(flex_threads), 1)
        flex_threads[0].target(*flex_threads[0].args)
        wrike._Wrike__drain_ui_queue()

        self.assertEqual(
            self._wrike_log_lines().count("flex sync failed: code=login_required"),
            2,
        )

    def test_wrike_error_keeps_error_color_over_flex_warning(self) -> None:
        from src.apps.wrike_timelog_snapshot import make_error_snapshot

        wrike, _tooltips = self._flex_ready_wrike()
        self._run_flex_sync_once(
            wrike,
            (False, ("Flex 로그인이 필요합니다.", "login_required")),
        )
        with wrike._Wrike__timelog_snapshot_lock:
            wrike._Wrike__timelog_snapshot = make_error_snapshot(
                generation=1,
                error_code="request_failed",
            )

        model = wrike._Wrike__build_worktime_panel_model()

        self.assertIn("error · request_failed", model.sync_text)
        self.assertIn("Flex 로그인 필요", model.sync_text)
        self.assertEqual(model.sync_state, "error")

    def test_authoritative_parser_rejects_noncanonical_identity_date_and_duration(self) -> None:
        invalid_entries = {
            "non-string-id": {
                "id": {"not": "a string"},
                "trackedDate": "2026-04-06",
                "hours": 1,
            },
            "date-suffix": {
                "id": "bad-date",
                "trackedDate": "2026-04-06Tnot-a-time",
                "hours": 1,
            },
            "numeric-string": {
                "id": "bad-string",
                "trackedDate": "2026-04-06",
                "hours": "1.5",
            },
            "scaled-overflow": {
                "id": "bad-overflow",
                "trackedDate": "2026-04-06",
                "hours": 1e308,
            },
            "integer-overflow": {
                "id": "bad-integer-overflow",
                "trackedDate": "2026-04-06",
                "hours": 10**10000,
            },
        }
        for name, entry in invalid_entries.items():
            with self.subTest(name=name):
                wrike = self._new_wrike()
                wrike._Wrike__api_get_json = Mock(return_value={"data": [entry]})
                items, error = wrike._Wrike__query_authoritative_timelogs_week(
                    "token",
                    "contact",
                    self._week_datetimes(),
                )
                self.assertIsNone(items)
                self.assertEqual(error, "invalid_response")

    def test_authoritative_pagination_cycle_and_limit_fail_closed(self) -> None:
        wrike = self._new_wrike()
        wrike._Wrike__api_get_json = Mock(
            side_effect=[
                {
                    "data": [
                        {"id": "a", "trackedDate": "2026-04-06", "hours": 1}
                    ],
                    "nextPageToken": "repeat",
                },
                {
                    "data": [
                        {"id": "b", "trackedDate": "2026-04-07", "hours": 1}
                    ],
                    "nextPageToken": "repeat",
                },
            ]
        )
        items, error = wrike._Wrike__query_authoritative_timelogs_week(
            "token", "contact", self._week_datetimes()
        )
        self.assertIsNone(items)
        self.assertEqual(error, "pagination_cycle")

        wrike._Wrike__wrike_api_max_pages = 1
        wrike._Wrike__api_get_json = Mock(
            return_value={
                "data": [
                    {
                        "id": "partial",
                        "trackedDate": "2026-04-06",
                        "minutes": 15,
                    }
                ],
                "nextPageToken": "more",
            }
        )
        items, error = wrike._Wrike__query_authoritative_timelogs_week(
            "token", "contact", self._week_datetimes()
        )
        self.assertIsNone(items)
        self.assertEqual(error, "pagination_limit")

    def test_malformed_authoritative_entry_is_error_and_never_cached_as_fresh(self) -> None:
        wrike = self._new_wrike()
        root = _FakeRoot()
        wrike._Wrike__root = root
        wrike._Wrike__background_active = True
        wrike._Wrike__wrike_api_token_session = "token"
        wrike._Wrike__resolve_contact_identity = Mock(
            return_value=("contact", "Integration User", None)
        )
        wrike._Wrike__api_get_json = Mock(
            return_value={
                "data": [
                    {
                        "id": "broken",
                        "trackedDate": "2026-04-06",
                        "hours": "NaN",
                    }
                ]
            }
        )

        with patch("src.apps.Wrike.threading.Thread", _FakeThread):
            generation = wrike._Wrike__request_timelog_snapshot_refresh(force=True)
        _FakeThread.created[0].target()
        wrike._Wrike__drain_ui_queue()

        snapshot = wrike.get_timelog_snapshot()
        self.assertEqual(snapshot.generation, generation)
        self.assertEqual(snapshot.state, TimelogSnapshotState.ERROR)
        self.assertEqual(snapshot.error_code, "invalid_response")
        self.assertFalse(snapshot.has_last_good_data)
        self.assertFalse(
            (self.appdata / "windows-supporter" / "wrike_timelog_cache.json").exists()
        )

    def test_refresh_success_cache_error_retention_and_late_generation_rejection(self) -> None:
        wrike = self._new_wrike()
        root = _FakeRoot()
        wrike._Wrike__root = root
        wrike._Wrike__background_active = True
        wrike._Wrike__wrike_api_token_session = "token"
        wrike._Wrike__resolve_contact_identity = Mock(
            return_value=("contact-id", "Integration User", None)
        )
        wrike._Wrike__query_authoritative_timelogs_week = Mock(
            return_value=(
                [
                    {
                        "id": "entry-1",
                        "trackedDate": "2026-04-06",
                        "hours": 2.5,
                    }
                ],
                None,
            )
        )

        with patch("src.apps.Wrike.threading.Thread", _FakeThread):
            generation = wrike._Wrike__request_timelog_snapshot_refresh(force=True)

        self.assertEqual(len(_FakeThread.created), 1)
        self.assertEqual(wrike.get_timelog_snapshot().state, TimelogSnapshotState.LOADING)
        _FakeThread.created[0].target()
        wrike._Wrike__drain_ui_queue()

        snapshot = wrike.get_timelog_snapshot()
        self.assertEqual(snapshot.state, TimelogSnapshotState.FRESH)
        self.assertEqual(snapshot.generation, generation)
        self.assertEqual(snapshot.recorded_minutes_for(date(2026, 4, 6)), 150)
        self.assertEqual(len(snapshot.days), 7)
        cache_path = self.appdata / "windows-supporter" / "wrike_timelog_cache.json"
        self.assertTrue(cache_path.exists())
        cache_text = cache_path.read_text(encoding="utf-8")
        self.assertNotIn("token", cache_text.lower())
        self.assertNotIn("url", cache_text.lower())

        wrike._Wrike__timelog_refresh_generation = int(generation) + 1
        wrike._Wrike__timelog_refresh_running_generation = int(generation) + 1
        self.assertFalse(
            wrike._Wrike__apply_timelog_snapshot_result(
                generation,
                snapshot=snapshot,
                account_fingerprint=wrike._Wrike__timelog_token_fingerprint("token"),
            )
        )
        self.assertIs(wrike.get_timelog_snapshot(), snapshot)

        current_generation = int(generation) + 1
        self.assertTrue(
            wrike._Wrike__apply_timelog_snapshot_result(
                current_generation,
                error_code="request_failed",
            )
        )
        failed = wrike.get_timelog_snapshot()
        self.assertEqual(failed.state, TimelogSnapshotState.ERROR)
        self.assertEqual(failed.error_code, "request_failed")
        self.assertEqual(failed.days, snapshot.days)

        wrike._Wrike__wrike_api_token_session = ""
        missing_generation = wrike._Wrike__request_timelog_snapshot_refresh(force=True)
        missing = wrike.get_timelog_snapshot()
        self.assertEqual(missing.generation, missing_generation)
        self.assertEqual(missing.error_code, "api_token_missing")
        self.assertEqual(missing.days, snapshot.days)

        restored = WrikeTimelogSnapshotStore(cache_path).load(
            expected_account_fingerprint=wrike._Wrike__timelog_token_fingerprint(
                "token"
            ),
            generation=int(generation),
        )
        self.assertIsNotNone(restored)
        assert restored is not None
        restored = apply_stale_threshold(
            restored,
            now=_FrozenDateTime.current,
            stale_after=timedelta(0),
        )
        self.assertEqual(restored.state, TimelogSnapshotState.STALE)
        self.assertEqual(restored.days, snapshot.days)

        wrike._Wrike__wrike_api_token_session = "token"
        with (
            patch.object(wrike, "_Wrike__ui_safe", return_value=False),
            patch("src.apps.Wrike.threading.Thread", _FakeThread),
        ):
            discarded_generation = (
                wrike._Wrike__request_timelog_snapshot_refresh(force=True)
            )
            loading = wrike.get_timelog_snapshot()
            self.assertEqual(loading.state, TimelogSnapshotState.LOADING)
            self.assertEqual(loading.generation, discarded_generation)
            _FakeThread.created[-1].target()

        self.assertIs(wrike.get_timelog_snapshot(), loading)
        self.assertEqual(
            wrike.get_timelog_snapshot().state,
            TimelogSnapshotState.LOADING,
        )
        self.assertEqual(
            wrike._Wrike__timelog_refresh_generation,
            discarded_generation,
        )
        self.assertFalse(wrike._Wrike__timelog_refresh_running)
        self.assertIsNone(wrike._Wrike__timelog_refresh_running_generation)

    def test_replacement_token_restart_does_not_restore_previous_account_cache(self) -> None:
        def protect_value(_store, value):
            return f"protected:{value}"

        def unprotect_value(_store, value):
            raw = str(value or "")
            return raw.split("protected:", 1)[1] if raw.startswith("protected:") else ""

        with patch.object(
            SecretStore,
            "protect",
            autospec=True,
            side_effect=protect_value,
        ), patch.object(
            SecretStore,
            "unprotect",
            autospec=True,
            side_effect=unprotect_value,
        ):
            wrike = self._new_wrike()
            ok, error = wrike.update_settings({"api_token": "account-a-token"})
            self.assertTrue(ok, error)
            generation = wrike._Wrike__timelog_refresh_generation
            account_a = self._fresh_snapshot(
                (60, 0, 0, 0, 0, 0, 0),
                generation=generation,
            )
            self.assertTrue(
                wrike._Wrike__apply_timelog_snapshot_result(
                    generation,
                    snapshot=account_a,
                    account_fingerprint=wrike._Wrike__timelog_token_fingerprint(
                        "account-a-token"
                    ),
                )
            )

            ok, error = wrike.update_settings({"api_token": "account-b-token"})
            self.assertTrue(ok, error)
            restarted = self._new_wrike()

        snapshot = restarted.get_timelog_snapshot()
        self.assertEqual(snapshot.state, TimelogSnapshotState.LOADING)
        self.assertFalse(snapshot.has_last_good_data)
        self.assertNotEqual(snapshot.display_name, "Integration User")
        self.assertTrue(
            (self.appdata / "windows-supporter" / "wrike_timelog_cache.json").exists()
        )

    def test_failed_token_update_rolls_back_runtime_and_cannot_rebind_cache(self) -> None:
        def protect_value(_store, value):
            return f"protected:{value}"

        def unprotect_value(_store, value):
            raw = str(value or "")
            return raw.split("protected:", 1)[1] if raw.startswith("protected:") else ""

        with patch.object(
            SecretStore,
            "protect",
            autospec=True,
            side_effect=protect_value,
        ), patch.object(
            SecretStore,
            "unprotect",
            autospec=True,
            side_effect=unprotect_value,
        ):
            wrike = self._new_wrike()
            ok, error = wrike.update_settings({"api_token": "account-a-token"})
            self.assertTrue(ok, error)
            generation = wrike._Wrike__timelog_refresh_generation
            account_a = self._fresh_snapshot(
                (60, 0, 0, 0, 0, 0, 0),
                generation=generation,
            )
            fingerprint_a = wrike._Wrike__timelog_token_fingerprint(
                "account-a-token"
            )
            self.assertTrue(
                wrike._Wrike__apply_timelog_snapshot_result(
                    generation,
                    snapshot=account_a,
                    account_fingerprint=fingerprint_a,
                )
            )
            details = wrike._Wrike__build_timelog_day_details(
                [
                    {
                        "id": "log-a",
                        "trackedDate": "2026-04-06",
                        "_authoritative_minutes": 60,
                        "taskId": "task-a",
                        "comment": "기존 계정 상세",
                    }
                ],
                self._week_datetimes(),
            )
            wrike._Wrike__timelog_day_details = details
            wrike._Wrike__timelog_day_details_generation = generation
            wrike._Wrike__timelog_title_cache = {
                "task-a": ("ready", "기존 제목", _FrozenDateTime.current)
            }
            wrike._Wrike__timelog_title_lookup_sequence = 37
            wrike._Wrike__timelog_title_lookup_inflight = {"task-a": 37}

            with patch.object(wrike, "_Wrike__save_settings", return_value=False):
                ok, error = wrike.update_settings(
                    {"api_token": "account-b-token"}
                )
            self.assertFalse(ok)
            self.assertEqual(error, "settings save failed")
            self.assertEqual(
                wrike._Wrike__wrike_api_token_session,
                "account-a-token",
            )
            self.assertEqual(wrike.get_timelog_snapshot(), account_a)
            self.assertEqual(wrike._Wrike__timelog_day_details, details)
            self.assertEqual(
                wrike._Wrike__timelog_title_cache,
                {"task-a": ("ready", "기존 제목", _FrozenDateTime.current)},
            )
            self.assertEqual(wrike._Wrike__timelog_title_lookup_sequence, 37)
            self.assertEqual(
                wrike._Wrike__timelog_title_lookup_inflight,
                {"task-a": 37},
            )

            self.assertTrue(
                wrike._Wrike__apply_timelog_title_lookup(
                    generation,
                    fingerprint_a,
                    ("task-a",),
                    {"task-a": "이전 계정 제목"},
                    lookup_id=37,
                )
            )
            self.assertEqual(
                wrike._Wrike__timelog_day_details[0].rows[0].task_title,
                "이전 계정 제목",
            )
            self.assertFalse(
                wrike._Wrike__apply_timelog_title_lookup(
                    generation,
                    wrike._Wrike__timelog_token_fingerprint("account-b-token"),
                    ("task-a",),
                    {"task-a": "새 계정 제목"},
                    lookup_id=38,
                )
            )

            account_b = self._fresh_snapshot(
                (120, 0, 0, 0, 0, 0, 0),
                generation=generation,
            )
            self.assertFalse(
                wrike._Wrike__apply_timelog_snapshot_result(
                    generation,
                    snapshot=account_b,
                    account_fingerprint=wrike._Wrike__timelog_token_fingerprint(
                        "account-b-token"
                    ),
                )
            )
            restarted = self._new_wrike()

        restored = restarted.get_timelog_snapshot()
        self.assertEqual(restored.state, TimelogSnapshotState.STALE)
        self.assertEqual(restored.recorded_minutes_for(date(2026, 4, 6)), 60)

    def test_panel_wrike_total_includes_weekend_and_expires_on_monday(self) -> None:
        wrike = self._new_wrike()
        _FrozenDateTime.current = datetime(2026, 4, 12, 23, 59)
        snapshot = self._fresh_snapshot(
            (480, 480, 480, 480, 480, 60, 35), fetched_at=_FrozenDateTime.current
        )
        self._install_snapshot(wrike, snapshot)
        model = wrike._Wrike__build_worktime_panel_model()
        self.assertEqual(model.wrike_week_total.text, "이번 주 Wrike 합계 41시간 35분")

        _FrozenDateTime.current += timedelta(minutes=1)
        model = wrike._Wrike__build_worktime_panel_model()
        self.assertEqual(model.wrike_week_total.text, "이번 주 Wrike 합계 조회 불가")

    def test_panel_wrike_total_distinguishes_zero_missing_and_cached_data(self) -> None:
        wrike = self._new_wrike()
        fresh = self._fresh_snapshot((90, 0, 0, 0, 0, 0, 0))
        cached = "1시간 30분 (마지막 동기화 기준)"
        for snapshot, expected in (
            (self._fresh_snapshot(), "0분"),
            (make_loading_snapshot(generation=1), "조회 중"),
            (make_error_snapshot(generation=1, error_code="request_failed"), "조회 불가"),
            (replace(fresh, partial=True), "조회 불가"),
            (replace(fresh, state=TimelogSnapshotState.STALE), cached),
            (loading_from_last_good(fresh, generation=2), cached),
            (error_from_last_good(fresh, generation=2, error_code="request_failed"), cached),
        ):
            with self.subTest(state=snapshot.state, expected=expected):
                self._install_snapshot(wrike, snapshot)
                model = wrike._Wrike__build_worktime_panel_model()
                self.assertEqual(model.wrike_week_total.text, f"이번 주 Wrike 합계 {expected}")

    def test_weekly_model_uses_explicit_plan_weekends_future_vacation_and_recorded_actual(self) -> None:
        wrike = self._new_wrike()
        _FrozenDateTime.current = datetime(2026, 4, 9, 23, 55)
        wrike.update_workday_plan(date(2026, 4, 9), 9 * 60, "08:00")
        wrike.update_workday_plan(date(2026, 4, 11), 120, None)
        snapshot = self._fresh_snapshot(
            (480, 480, 480, 510, 0, 0, 0),
            generation=7,
            fetched_at=_FrozenDateTime.current,
        )
        self._install_snapshot(wrike, snapshot)

        def vacation_for_day(target_day):
            if target_day == date(2026, 4, 10):
                return {"all_day": True, "intervals": [], "event_count": 1}
            return {}

        with patch.object(
            wrike,
            "_Wrike__vacation_result_for_date",
            side_effect=vacation_for_day,
        ):
            model = wrike._Wrike__build_worktime_panel_model()
            overview_rows = wrike._Wrike__build_overview_rows([], 9 * 60)

        self.assertEqual(len(model.rows), 7)
        self.assertEqual([row.weekday for row in model.rows], ["월", "화", "수", "목", "금", "토", "일"])
        self.assertEqual(
            [row.date_key for row in model.rows],
            [f"2026-04-{day:02d}" for day in range(6, 13)],
        )
        self.assertEqual(
            [row.target_minutes for row in model.rows],
            [480, 480, 480, 540, 480, 120, 0],
        )
        self.assertIn("부족 30분", overview_rows[-1][0])
        self.assertNotIn("5시간 55분", overview_rows[-1][0])
        today_text = "\n".join(line.text for line in model.today_lines)
        self.assertIn("Wrike 기록 8시간 30분", today_text)
        self.assertEqual(model.wrike_week_total.text, "이번 주 Wrike 합계 32시간 30분")
        self.assertIn("현재 기대 9시간", today_text)
        self.assertIn("현재 기준 부족 30분", today_text)
        self.assertIn("출근 08:00", today_text)
        self.assertIn("예상 퇴근 18:00", today_text)
        self.assertIn("적용 목표 9시간", today_text)
        self.assertNotIn("동기화", today_text)
        self.assertIn("fresh", model.sync_text)
        self.assertEqual(model.clock_in_time, "08:00")
        self.assertTrue(model.has_clock_in)

        friday = model.rows[4]
        saturday = model.rows[5]
        sunday = model.rows[6]
        self.assertEqual(friday.date_key, "2026-04-10")
        self.assertEqual(friday.target_minutes, 480)
        self.assertIn("휴가 8시간", friday.summary)
        self.assertNotIn("부족", friday.summary)
        self.assertEqual(saturday.date_key, "2026-04-11")
        self.assertEqual(saturday.target_minutes, 120)
        self.assertIn("목표 2시간", saturday.summary)
        self.assertNotEqual(saturday.summary, "휴무")
        self.assertEqual(sunday.summary, "휴무")
        self.assertNotIn("부족", sunday.summary)

    def test_weekly_timed_vacation_excludes_break_overlap_for_past_and_future_rows(self) -> None:
        wrike = self._new_wrike()
        _FrozenDateTime.current = datetime(2026, 4, 8, 10, 0)
        monday = date(2026, 4, 6)
        tuesday = date(2026, 4, 7)
        wednesday = date(2026, 4, 8)
        friday = date(2026, 4, 10)
        wrike.update_workday_plan(monday, 8 * 60, None)
        wrike.update_workday_plan(tuesday, 8 * 60, None)
        wrike.update_workday_plan(wednesday, 8 * 60, "08:00")
        wrike.update_workday_plan(friday, 8 * 60, None)
        self._install_snapshot(
            wrike,
            self._fresh_snapshot(
                (7 * 60, 7 * 60, 2 * 60, 0, 0, 0, 0),
                generation=8,
                fetched_at=_FrozenDateTime.current,
            ),
        )
        vacations = {
            monday: {
                "all_day": False,
                "intervals": [
                    (datetime(2026, 4, 6, 12, 30), datetime(2026, 4, 6, 14, 0)),
                ],
                "event_count": 1,
            },
            tuesday: {
                "all_day": False,
                "intervals": [
                    (datetime(2026, 4, 7, 10, 30), datetime(2026, 4, 7, 12, 0)),
                ],
                "event_count": 1,
            },
            friday: {
                "all_day": False,
                "intervals": [
                    (datetime(2026, 4, 10, 15, 30), datetime(2026, 4, 10, 17, 0)),
                ],
                "event_count": 1,
            },
        }
        breaks = {
            monday: [
                BreakInterval(
                    datetime(2026, 4, 6, 12, 0),
                    datetime(2026, 4, 6, 13, 0),
                    "점심",
                ),
            ],
            tuesday: [
                BreakInterval(
                    datetime(2026, 4, 7, 10, 0),
                    datetime(2026, 4, 7, 11, 0),
                    "캘린더",
                ),
            ],
            friday: [
                BreakInterval(
                    datetime(2026, 4, 10, 15, 0),
                    datetime(2026, 4, 10, 16, 0),
                    "수동",
                ),
            ],
        }
        collector_calls = []

        def vacation_for_day(target_day):
            return vacations.get(
                target_day,
                {"all_day": False, "intervals": [], "event_count": 0},
            )

        def breaks_for_day(target_day, now):
            collector_calls.append((target_day, now))
            return list(breaks.get(target_day, []))

        with (
            patch.object(
                wrike,
                "_Wrike__vacation_result_for_date",
                side_effect=vacation_for_day,
            ),
            patch.object(
                wrike,
                "_Wrike__collect_break_intervals_for_day",
                side_effect=breaks_for_day,
            ),
        ):
            model = wrike._Wrike__build_worktime_panel_model()

        self.assertEqual(
            model.rows[0].summary,
            "Wrike 7시간 · 목표 7시간 · 딱 맞음",
        )
        self.assertEqual(
            model.rows[1].summary,
            "Wrike 7시간 · 목표 7시간 · 딱 맞음",
        )
        self.assertNotIn("초과 30분", model.rows[0].summary)
        self.assertNotIn("초과 30분", model.rows[1].summary)
        self.assertEqual(
            model.rows[4].summary,
            "목표 8시간 · 휴가 1시간 · 적용 7시간",
        )
        self.assertEqual(
            {target_day for target_day, _now in collector_calls},
            {monday + timedelta(days=index) for index in range(7)},
        )
        self.assertTrue(
            all(now == _FrozenDateTime.current for _target_day, now in collector_calls)
        )

    def test_partial_vacation_pauses_expected_progress_and_moves_quit_time(self) -> None:
        wrike = self._new_wrike()
        _FrozenDateTime.current = datetime(2026, 4, 6, 15, 0)
        wrike.update_workday_plan(date(2026, 4, 6), 8 * 60, "08:00")
        snapshot = self._fresh_snapshot(
            (5 * 60, 0, 0, 0, 0, 0, 0),
            generation=8,
            fetched_at=_FrozenDateTime.current,
        )
        self._install_snapshot(wrike, snapshot)
        vacation = {
            "all_day": False,
            "intervals": [
                (datetime(2026, 4, 6, 14, 0), datetime(2026, 4, 6, 16, 0)),
            ],
            "event_count": 1,
        }

        with patch.object(
            wrike,
            "_Wrike__vacation_result_for_date",
            return_value=vacation,
        ):
            during_vacation = wrike._Wrike__today_overview(
                _FrozenDateTime.current,
                snapshot,
            )
            after_vacation = wrike._Wrike__today_overview(
                datetime(2026, 4, 6, 16, 30),
                snapshot,
            )

        self.assertEqual(during_vacation.vacation_minutes, 120)
        self.assertEqual(during_vacation.effective_target_minutes, 360)
        self.assertEqual(during_vacation.expected_now_minutes, 300)
        self.assertEqual(during_vacation.realtime_delta_minutes, 0)
        self.assertEqual(during_vacation.break_total_minutes, 120)
        self.assertIn("휴가 1시간", during_vacation.break_labels)
        self.assertEqual(during_vacation.projected_quit, datetime(2026, 4, 6, 17, 0))
        self.assertEqual(after_vacation.expected_now_minutes, 330)
        self.assertEqual(after_vacation.realtime_delta_minutes, -30)
        self.assertEqual(after_vacation.break_total_minutes, 180)
        self.assertIn("휴가 2시간", after_vacation.break_labels)

    def test_timed_vacation_overlapping_lunch_is_credited_only_once(self) -> None:
        wrike = self._new_wrike()
        _FrozenDateTime.current = datetime(2026, 4, 6, 14, 0)
        wrike.update_workday_plan(date(2026, 4, 6), 8 * 60, "08:00")
        snapshot = self._fresh_snapshot(
            (4 * 60, 0, 0, 0, 0, 0, 0),
            generation=9,
            fetched_at=_FrozenDateTime.current,
        )
        self._install_snapshot(wrike, snapshot)
        vacation = {
            "all_day": False,
            "intervals": [
                (datetime(2026, 4, 6, 12, 30), datetime(2026, 4, 6, 14, 0)),
            ],
            "event_count": 1,
        }

        with patch.object(
            wrike,
            "_Wrike__vacation_result_for_date",
            return_value=vacation,
        ):
            overview = wrike._Wrike__today_overview(
                _FrozenDateTime.current,
                snapshot,
            )

        self.assertEqual(overview.vacation_minutes, 60)
        self.assertEqual(overview.effective_target_minutes, 7 * 60)
        self.assertEqual(overview.break_total_minutes, 2 * 60)
        self.assertEqual(overview.expected_now_minutes, 4 * 60)
        self.assertEqual(overview.realtime_delta_minutes, 0)
        self.assertEqual(overview.projected_quit, datetime(2026, 4, 6, 17, 0))
        self.assertIn("점심/휴가 2시간", overview.break_labels)

    def test_visible_provider_updates_dynamic_expected_and_requests_only_one_stale_refresh(self) -> None:
        wrike = self._new_wrike()
        root = _FakeRoot()
        panel = _FakePanel()
        panel.visible = True
        wrike._Wrike__root = root
        wrike._Wrike__background_active = True
        wrike._Wrike__worktime_panel = panel
        wrike._Wrike__worktime_panel_root = root
        wrike._Wrike__wrike_api_token_session = "token"
        wrike.update_workday_plan(date(2026, 4, 6), 9 * 60, "08:00")
        old_snapshot = self._fresh_snapshot(
            (60, 0, 0, 0, 0, 0, 0),
            generation=3,
            fetched_at=datetime(2026, 4, 6, 8, 0),
        )
        self._install_snapshot(wrike, old_snapshot)
        _FrozenDateTime.current = datetime(2026, 4, 6, 10, 0)

        with patch("src.apps.Wrike.threading.Thread", _FakeThread):
            first = wrike._Wrike__build_worktime_panel_model()
            _FrozenDateTime.current = datetime(2026, 4, 6, 10, 1)
            second = wrike._Wrike__build_worktime_panel_model()

        first_text = "\n".join(line.text for line in first.today_lines)
        second_text = "\n".join(line.text for line in second.today_lines)
        self.assertIn("현재 기대 2시간", first_text)
        self.assertIn("현재 기대 2시간 1분", second_text)
        self.assertEqual(len(_FakeThread.created), 1)
        self.assertTrue(wrike._Wrike__timelog_refresh_running)

    def test_first_activity_conditions_snooze_accept_edit_skip_and_explicit_weekend(self) -> None:
        wrike = self._new_wrike()
        wrike._Wrike__background_active = True
        root = _FakeRoot()
        panel = _FakePanel()
        wrike._Wrike__root = root
        wrike._Wrike__worktime_panel = panel
        wrike._Wrike__worktime_panel_root = root

        wrike._Wrike__on_worktime_activity(datetime(2026, 4, 6, 7, 59))
        self.assertIsNone(wrike._Wrike__worktime_state_store.get_activity_prompt(date(2026, 4, 6)))

        wrike._Wrike__on_worktime_activity(datetime(2026, 4, 6, 8, 5))
        prompt = wrike._Wrike__worktime_state_store.get_activity_prompt(date(2026, 4, 6))
        self.assertEqual(prompt["status"], "pending")
        self.assertEqual(panel.show_calls, [False])
        wrike._Wrike__on_worktime_activity(datetime(2026, 4, 6, 8, 6))
        self.assertEqual(panel.show_calls, [False])

        _FrozenDateTime.current = datetime(2026, 4, 6, 8, 6)
        with patch.object(
            wrike._Wrike__worktime_state_store,
            "clear_activity_prompt",
            side_effect=AssertionError("clock-in must use one state transaction"),
        ) as clear_prompt:
            self.assertTrue(wrike._Wrike__save_clock_in("08:05"))
        clear_prompt.assert_not_called()
        plan = wrike.get_workday_plan(date(2026, 4, 6))
        self.assertEqual(plan["clock_in"], "08:05")
        self.assertEqual(plan["target_net_minutes"], 480)
        self.assertIsNone(wrike._Wrike__worktime_state_store.get_activity_prompt(date(2026, 4, 6)))
        with patch.object(
            wrike._Wrike__worktime_state_store,
            "get_activity_prompt",
            return_value={
                "status": "pending",
                "detected_at": "2026-04-06T08:05:00",
            },
        ):
            self.assertIsNone(
                wrike._Wrike__visible_activity_prompt(
                    _FrozenDateTime.current,
                    plan,
                )
            )

        wrike.clear_workday_plan(date(2026, 4, 6))
        wrike._Wrike__worktime_state_store.record_activity_prompt_pending(
            date(2026, 4, 6), datetime(2026, 4, 6, 9, 0)
        )
        _FrozenDateTime.current = datetime(2026, 4, 6, 9, 1)
        wrike._Wrike__panel_prompt_snooze()
        self.assertEqual(
            wrike._Wrike__worktime_state_store.get_activity_prompt(date(2026, 4, 6))["status"],
            "snoozed",
        )
        shown_before = len(panel.show_calls)
        wrike._Wrike__on_worktime_activity(datetime(2026, 4, 6, 9, 20))
        self.assertEqual(len(panel.show_calls), shown_before)
        wrike._Wrike__on_worktime_activity(datetime(2026, 4, 6, 9, 32))
        self.assertEqual(len(panel.show_calls), shown_before + 1)
        wrike._Wrike__on_worktime_activity(datetime(2026, 4, 6, 9, 33))
        self.assertEqual(len(panel.show_calls), shown_before + 1)
        self.assertEqual(
            wrike._Wrike__worktime_state_store.get_activity_prompt(date(2026, 4, 6))["status"],
            "pending",
        )

        _FrozenDateTime.current = datetime(2026, 4, 6, 9, 33)
        self.assertTrue(
            wrike._Wrike__panel_prompt_edit("09:32", "09:30")
        )
        self.assertEqual(wrike.get_workday_plan(date(2026, 4, 6))["clock_in"], "09:30")
        self.assertIsNone(wrike._Wrike__worktime_state_store.get_activity_prompt(date(2026, 4, 6)))

        saturday = date(2026, 4, 11)
        shown_before = len(panel.show_calls)
        wrike._Wrike__on_worktime_activity(datetime(2026, 4, 11, 9, 0))
        self.assertEqual(len(panel.show_calls), shown_before)
        wrike.update_workday_plan(saturday, 60, None)
        wrike._Wrike__on_worktime_activity(datetime(2026, 4, 11, 9, 1))
        self.assertEqual(len(panel.show_calls), shown_before + 1)
        _FrozenDateTime.current = datetime(2026, 4, 11, 9, 1)
        wrike._Wrike__panel_prompt_skip()
        wrike._Wrike__on_worktime_activity(datetime(2026, 4, 11, 9, 2))
        self.assertEqual(len(panel.show_calls), shown_before + 1)

        wrike.clear_workday_plan(saturday)
        wrike._Wrike__worktime_state_store.clear_activity_prompt(saturday)
        with patch.object(
            wrike,
            "_Wrike__vacation_result_for_date",
            return_value={"all_day": True},
        ):
            wrike._Wrike__on_worktime_activity(datetime(2026, 4, 7, 9, 0))
        self.assertIsNone(wrike._Wrike__worktime_state_store.get_activity_prompt(date(2026, 4, 7)))

    def test_pending_activity_prompt_rechecks_live_vacation_gate_and_identity(self) -> None:
        wrike = self._new_wrike()
        target_day = date(2026, 4, 6)
        detected_at = datetime(2026, 4, 6, 8, 5)
        _FrozenDateTime.current = datetime(2026, 4, 6, 8, 6)
        wrike._Wrike__worktime_state_store.record_activity_prompt_pending(
            target_day,
            detected_at,
        )
        self.assertIsNotNone(
            wrike._Wrike__visible_activity_prompt(_FrozenDateTime.current)
        )

        wrike._Wrike__vacation_ical_url_session = (
            "https://calendar.google.com/calendar/ical/prompt/basic.ics"
        )
        wrike._Wrike__vacation_ical_calendar = self._empty_compiled_vacation()
        for state in ("loading", "stale", "error"):
            with self.subTest(state=state):
                wrike._Wrike__vacation_ical_state = state
                wrike._Wrike__vacation_ical_last_error = (
                    "calendar_fetch_failed" if state == "error" else ""
                )
                self.assertIsNone(
                    wrike._Wrike__visible_activity_prompt(
                        _FrozenDateTime.current
                    )
                )
                wrike._Wrike__panel_prompt_accept("08:05")
                self.assertFalse(
                    wrike._Wrike__panel_prompt_edit("08:05", "08:00")
                )
                wrike._Wrike__panel_prompt_snooze()
                wrike._Wrike__panel_prompt_skip()
                self.assertIsNone(wrike.get_workday_plan(target_day)["clock_in"])
                self.assertEqual(
                    wrike._Wrike__worktime_state_store.get_activity_prompt(
                        target_day
                    )["status"],
                    "pending",
                )

        wrike._Wrike__vacation_ical_url_session = ""
        wrike._Wrike__vacation_ical_calendar = {}
        wrike._Wrike__vacation_ical_state = "unconfigured"
        wrike._Wrike__panel_prompt_accept("08:06")
        self.assertIsNone(wrike.get_workday_plan(target_day)["clock_in"])

        wrike._Wrike__vacation_ical_url_session = (
            "https://calendar.google.com/calendar/ical/prompt/basic.ics"
        )
        wrike._Wrike__vacation_ical_state = "loading"
        self.assertFalse(
            wrike._Wrike__panel_prompt_edit("08:05", "08:00")
        )
        self.assertIsNone(wrike.get_workday_plan(target_day)["clock_in"])
        self.assertEqual(
            wrike._Wrike__worktime_state_store.get_activity_prompt(target_day)[
                "status"
            ],
            "pending",
        )

        missing_gate_day = date(2026, 4, 7)
        with patch.object(
            wrike,
            "_Wrike__vacation_result_for_date",
            return_value={"all_day": False},
        ):
            wrike._Wrike__on_worktime_activity(
                datetime(2026, 4, 7, 9, 0)
            )
        self.assertIsNone(
            wrike._Wrike__worktime_state_store.get_activity_prompt(
                missing_gate_day
            )
        )

    def test_panel_model_exposes_clock_in_time_for_inline_prefill(self) -> None:
        wrike = self._new_wrike()
        target_day = date(2026, 4, 6)
        _FrozenDateTime.current = datetime(2026, 4, 6, 9, 0)
        wrike.update_workday_plan(target_day, 480, "08:00")
        self._install_snapshot(
            wrike,
            self._fresh_snapshot(
                (0, 0, 0, 0, 0, 0, 0),
                fetched_at=_FrozenDateTime.current,
            ),
        )

        with patch.object(
            wrike,
            "_Wrike__vacation_result_for_date",
            return_value={},
        ):
            model = wrike._Wrike__build_worktime_panel_model()

        self.assertEqual(model.clock_in_time, "08:00")
        self.assertTrue(model.has_clock_in)

    def test_panel_prompt_inline_save_rechecks_identity_and_live_gate(self) -> None:
        target_day = date(2026, 4, 6)
        detected_at = datetime(2026, 4, 6, 8, 5)
        _FrozenDateTime.current = datetime(2026, 4, 6, 8, 6)
        wrike = self._new_wrike()
        wrike._Wrike__worktime_state_store.record_activity_prompt_pending(
            target_day,
            detected_at,
        )

        self.assertFalse(
            wrike._Wrike__panel_prompt_edit("08:06", "08:10")
        )
        self.assertTrue(
            wrike._Wrike__panel_prompt_edit("08:05", "08:10")
        )
        self.assertEqual(
            wrike.get_workday_plan(target_day)["clock_in"],
            "08:10",
        )

        gated = self._new_wrike()
        gated.clear_workday_plan(target_day)
        gated._Wrike__worktime_state_store.record_activity_prompt_pending(
            target_day,
            detected_at,
        )
        gated._Wrike__vacation_ical_url_session = (
            "https://calendar.google.com/calendar/ical/prompt/basic.ics"
        )
        gated._Wrike__vacation_ical_calendar = self._empty_compiled_vacation()
        gated._Wrike__vacation_ical_state = "loading"
        self.assertFalse(
            gated._Wrike__panel_prompt_edit("08:05", "08:10")
        )
        self.assertIsNone(gated.get_workday_plan(target_day)["clock_in"])

    def test_activity_panel_surface_retries_until_show_is_mapped(self) -> None:
        wrike = self._new_wrike()
        wrike._Wrike__background_active = True
        root = _FakeRoot()
        panel = _FakePanel()
        wrike._Wrike__root = root
        wrike._Wrike__worktime_panel = panel
        wrike._Wrike__worktime_panel_root = root
        detected_day = date(2026, 4, 6)

        panel.show_result = False
        wrike._Wrike__on_worktime_activity(datetime(2026, 4, 6, 8, 5))
        self.assertEqual(panel.show_calls, [False])
        self.assertEqual(wrike._Wrike__activity_prompt_surfaced_day, "")

        panel.show_result = True
        panel.show_maps = False
        wrike._Wrike__on_worktime_activity(datetime(2026, 4, 6, 8, 6))
        self.assertEqual(panel.show_calls, [False, False])
        self.assertEqual(wrike._Wrike__activity_prompt_surfaced_day, "")

        panel.show_maps = True
        wrike._Wrike__on_worktime_activity(datetime(2026, 4, 6, 8, 7))
        self.assertEqual(panel.show_calls, [False, False, False])
        self.assertEqual(
            wrike._Wrike__activity_prompt_surfaced_day,
            detected_day.isoformat(),
        )

    def test_existing_clock_in_inline_save_preserves_target(self) -> None:
        wrike = self._new_wrike()
        target_day = date(2026, 4, 6)
        wrike.update_workday_plan(target_day, 480, "08:00")
        _FrozenDateTime.current = datetime(2026, 4, 6, 15, 0)

        self.assertFalse(wrike._Wrike__panel_edit_clock_in("24:00"))
        self.assertEqual(
            wrike.get_workday_plan(target_day)["clock_in"],
            "08:00",
        )
        self.assertTrue(wrike._Wrike__panel_edit_clock_in("815"))
        plan = wrike.get_workday_plan(target_day)
        self.assertEqual(plan["clock_in"], "08:15")
        self.assertEqual(plan["target_net_minutes"], 480)

    def test_settings_workday_clock_accepts_compact_input_and_saves_canonical_value(self) -> None:
        backend = Mock()
        backend.update_workday_plan.return_value = (True, None)
        backend.get_workday_plan.return_value = {
            "date": "2026-04-06",
            "target_net_minutes": 480,
            "clock_in": "09:30",
        }
        view = WrikeSettingsView(None, backend)
        view._workday_date_var = _FakeVar("2026-04-06")
        view._workday_target_var = _FakeVar("8")
        view._workday_clock_in_var = _FakeVar("930")
        statuses = []
        view._set_status = lambda text, level="info": statuses.append((text, level))

        view._on_save_workday_plan()

        backend.update_workday_plan.assert_called_once_with("2026-04-06", 480, "09:30")
        self.assertEqual(view._workday_clock_in_var.get(), "09:30")
        self.assertEqual(statuses[-1], ("근무 계획 저장 완료", "ok"))

    def test_clock_in_now_preserves_implicit_weekend_zero_target(self) -> None:
        wrike = self._new_wrike()
        _FrozenDateTime.current = datetime(2026, 4, 11, 10, 15)

        wrike._Wrike__panel_clock_in_now()

        plan = wrike.get_workday_plan(date(2026, 4, 11))
        self.assertTrue(plan["explicit"])
        self.assertEqual(plan["target_net_minutes"], 0)
        self.assertEqual(plan["clock_in"], "10:15")

    def test_panel_target_edit_uses_selected_date_preserves_clock_and_is_local_only(self) -> None:
        wrike = self._new_wrike()
        _FrozenDateTime.current = datetime(2026, 4, 8, 15, 0)
        today = date(2026, 4, 8)
        selected_day = date(2026, 4, 7)
        untouched_day = date(2026, 4, 9)
        wrike.update_workday_plan(today, 480, "08:15")
        wrike.update_workday_plan(selected_day, 420, "09:00")
        wrike.update_workday_plan(untouched_day, 360, None)
        self._install_snapshot(
            wrike,
            self._fresh_snapshot(
                (0, 450, 0, 0, 0, 0, 0),
                fetched_at=_FrozenDateTime.current,
            ),
        )
        available_vacation = {
            "available": True,
            "availability_state": "fresh",
            "automatic_prompt_allowed": True,
            "all_day": False,
            "intervals": [],
            "event_count": 0,
        }

        with (
            patch.object(
                wrike,
                "_Wrike__show_panel_action_error",
            ) as show_error,
            patch.object(
                wrike,
                "_Wrike__request_timelog_snapshot_refresh",
            ) as request_refresh,
            patch.object(
                wrike,
                "_Wrike__resolve_contact_identity",
            ) as resolve_contact,
            patch.object(
                wrike,
                "_Wrike__query_authoritative_timelogs_week",
            ) as query_timelogs,
            patch.object(
                wrike,
                "_Wrike__vacation_result_for_date",
                return_value=available_vacation,
            ),
            patch("src.apps.Wrike.urllib.request.urlopen") as urlopen,
        ):
            for target_minutes in (0, 1440):
                with self.subTest(target_minutes=target_minutes):
                    self.assertTrue(
                        wrike._Wrike__panel_save_target_minutes(
                            selected_day.isoformat(),
                            target_minutes,
                        )
                    )
                    plan = wrike.get_workday_plan(selected_day)
                    self.assertEqual(plan["target_net_minutes"], target_minutes)
                    self.assertEqual(plan["clock_in"], "09:00")

            for invalid_date in (
                "2026-4-7",
                "20260407",
                "2026-02-30",
                " 2026-04-07",
            ):
                with self.subTest(invalid_date=invalid_date):
                    self.assertFalse(
                        wrike._Wrike__panel_save_target_minutes(
                            invalid_date,
                            480,
                        )
                    )
            for invalid_target in (True, -1, 1441):
                with self.subTest(invalid_target=invalid_target):
                    self.assertFalse(
                        wrike._Wrike__panel_save_target_minutes(
                            selected_day.isoformat(),
                            invalid_target,
                        )
                    )

            self.assertTrue(
                wrike._Wrike__panel_save_target_minutes(
                    selected_day.isoformat(),
                    450,
                )
            )
            recalculated_model = wrike._Wrike__build_worktime_panel_model()

        selected_row = next(
            row
            for row in recalculated_model.rows
            if row.date_key == selected_day.isoformat()
        )
        self.assertEqual(selected_row.target_minutes, 450)
        self.assertEqual(
            selected_row.summary,
            "Wrike 7시간 30분 · 목표 7시간 30분 · 딱 맞음",
        )
        show_error.assert_not_called()
        request_refresh.assert_not_called()
        resolve_contact.assert_not_called()
        query_timelogs.assert_not_called()
        urlopen.assert_not_called()
        self.assertEqual(
            wrike.get_workday_plan(today),
            {
                "date": today.isoformat(),
                "target_net_minutes": 480,
                "clock_in": "08:15",
                "explicit": True,
            },
        )
        self.assertEqual(
            wrike.get_workday_plan(selected_day),
            {
                "date": selected_day.isoformat(),
                "target_net_minutes": 450,
                "clock_in": "09:00",
                "explicit": True,
            },
        )
        self.assertEqual(
            wrike.get_workday_plan(untouched_day)["target_net_minutes"],
            360,
        )

    def test_retry_vacation_ical_restarts_generation_and_worker_privately(self) -> None:
        wrike = self._new_wrike()
        root = _FakeRoot()
        wrike._Wrike__root = root
        wrike._Wrike__background_active = True
        wrike._Wrike__vacation_ical_url_session = (
            "https://calendar.google.com/calendar/ical/retry/basic.ics"
        )
        wrike._Wrike__vacation_ical_calendar = self._empty_compiled_vacation()
        wrike._Wrike__vacation_ical_state = "error"
        wrike._Wrike__vacation_ical_last_error = "timeout"
        wrike._Wrike__vacation_ical_generation = 7
        wrike._Wrike__vacation_ical_after_id = "after-existing"

        with patch("src.apps.Wrike.threading.Thread", _FakeThread):
            ok, error = wrike.retry_vacation_ical()

        self.assertTrue(ok, error)
        self.assertIsNone(error)
        self.assertEqual(wrike._Wrike__vacation_ical_generation, 8)
        self.assertEqual(root.cancelled, ["after-existing"])
        self.assertEqual(len(_FakeThread.created), 1)
        self.assertTrue(_FakeThread.created[0].started)
        status = wrike.get_vacation_ical_status_snapshot()
        self.assertEqual(status["state"], "stale")
        self.assertEqual(status["error_code"], "")
        self.assertTrue(status["fetch_running"])
        self.assertTrue(status["has_last_good"])

        unconfigured = self._new_wrike()
        self.assertEqual(
            unconfigured.retry_vacation_ical(),
            (False, "secret_unavailable"),
        )

    def test_private_vacation_login_redirects_require_public_secret_ical(self) -> None:
        wrike = self._new_wrike()
        private_url = (
            "https://calendar.google.com/calendar/ical/private/basic.ics"
            "?secret=redirect-source-sentinel"
        )
        login_targets = (
            "https://accounts.google.com/signin?continue=private-google-sentinel",
            "https://login.microsoftonline.com/common/oauth2/authorize"
            "?state=private-microsoft-sentinel",
        )

        for login_target in login_targets:
            def login_opener(handler):
                class _LoginRedirectingOpener:
                    def open(self, request, timeout=None):
                        handler.redirect_request(
                            request,
                            None,
                            302,
                            "private login redirect status",
                            {"Location": login_target},
                            login_target,
                        )

                return _LoginRedirectingOpener()

            with self.subTest(host=urlparse(login_target).hostname), patch(
                "src.apps.Wrike.urllib.request.build_opener",
                side_effect=login_opener,
            ):
                result = wrike._Wrike__fetch_vacation_calendar_text(private_url)

            self.assertIsInstance(result, CalendarError)
            self.assertEqual(
                result.code,
                CalendarErrorCode.AUTHENTICATION_REQUIRED,
            )
            self.assertNotIn(private_url, repr(result))
            self.assertNotIn(login_target, repr(result))

    def test_vacation_settings_reject_wrong_provider_and_protection_failure(self) -> None:
        wrike = self._new_wrike()
        wrong_provider = (
            "https://outlook.office.com/calendar/private.ics"
            "?secret=provider-sentinel"
        )
        ok, error = wrike.update_settings(
            {"vacation_ical_url": wrong_provider}
        )
        self.assertFalse(ok)
        self.assertEqual(error, "vacation_ical_invalid_endpoint")
        self.assertNotIn(wrong_provider, str(error))

        allowed = (
            "https://calendar.google.com/calendar/ical/private/basic.ics"
            "?secret=protection-sentinel"
        )
        wrike._Wrike__vacation_secret_store.protect = Mock(return_value=None)
        ok, error = wrike.update_settings({"vacation_ical_url": allowed})
        self.assertFalse(ok)
        self.assertEqual(error, "vacation_ical_secret_protection_failed")
        self.assertNotIn(allowed, str(error))

    def test_private_vacation_fetch_classifies_failures_without_network(self) -> None:
        wrike = self._new_wrike()
        private_url = (
            "https://calendar.google.com/calendar/ical/private/basic.ics"
            "?secret=classification-sentinel"
        )

        invalid = wrike._Wrike__fetch_vacation_calendar_text(
            "https://example.invalid/private.ics"
        )
        self.assertIsInstance(invalid, CalendarError)
        self.assertEqual(invalid.code, CalendarErrorCode.INVALID_ENDPOINT)

        cases = (
            (
                "authentication_required",
                urllib.error.HTTPError(
                    private_url,
                    403,
                    "private status text",
                    {"Location": "private location marker"},
                    None,
                ),
                CalendarErrorCode.AUTHENTICATION_REQUIRED,
            ),
            (
                "http_5xx",
                urllib.error.HTTPError(
                    private_url,
                    503,
                    "private status text",
                    {"Location": "private location marker"},
                    None,
                ),
                CalendarErrorCode.HTTP_5XX,
            ),
            (
                "timeout",
                TimeoutError("private timeout exception text"),
                CalendarErrorCode.TIMEOUT,
            ),
            (
                "tls",
                ssl.SSLCertVerificationError(
                    1,
                    "private TLS exception text",
                ),
                CalendarErrorCode.TLS_VALIDATION,
            ),
            (
                "dns",
                urllib.error.URLError(
                    socket.gaierror("private DNS exception text")
                ),
                CalendarErrorCode.DNS_OR_CONNECT,
            ),
        )
        for name, failure, expected_code in cases:
            with self.subTest(name=name), patch(
                "src.apps.Wrike.urllib.request.build_opener",
                return_value=_FakeOpener(failure),
            ):
                result = wrike._Wrike__fetch_vacation_calendar_text(private_url)
            self.assertIsInstance(result, CalendarError)
            self.assertEqual(result.code, expected_code)
            self.assertNotIn(private_url, repr(result))
            self.assertNotIn(str(failure), repr(result))
            close_failure = getattr(failure, "close", None)
            if callable(close_failure):
                close_failure()

        decode_cases = (
            (
                _FakeCalendarResponse(b"\xffprivate body"),
                CalendarErrorCode.UTF8_DECODE,
            ),
            (
                _FakeCalendarResponse(
                    b"private body",
                    headers={"Content-Encoding": "br"},
                ),
                CalendarErrorCode.UNSUPPORTED_ENCODING,
            ),
        )
        for response, expected_code in decode_cases:
            opener = _FakeOpener(response)
            with patch(
                "src.apps.Wrike.urllib.request.build_opener",
                return_value=opener,
            ):
                result = wrike._Wrike__fetch_vacation_calendar_text(private_url)
            self.assertIsInstance(result, CalendarError)
            self.assertEqual(result.code, expected_code)
            request = opener.requests[0][0]
            request_headers = {
                key.lower(): value for key, value in request.header_items()
            }
            self.assertEqual(
                request_headers.get("accept-encoding"),
                "gzip, identity",
            )

        body_read_cases = (
            (
                "body-timeout",
                TimeoutError("private body timeout sentinel"),
                CalendarErrorCode.TIMEOUT,
            ),
            (
                "body-tls",
                ssl.SSLError("private body TLS sentinel"),
                CalendarErrorCode.TLS_VALIDATION,
            ),
            (
                "body-connect",
                OSError("private body connect sentinel"),
                CalendarErrorCode.DNS_OR_CONNECT,
            ),
            (
                "body-http-4xx",
                urllib.error.HTTPError(
                    private_url,
                    429,
                    "private body HTTP 4xx sentinel",
                    {},
                    None,
                ),
                CalendarErrorCode.HTTP_4XX,
            ),
            (
                "body-http-5xx",
                urllib.error.HTTPError(
                    private_url,
                    502,
                    "private body HTTP 5xx sentinel",
                    {},
                    None,
                ),
                CalendarErrorCode.HTTP_5XX,
            ),
        )
        for name, failure, expected_code in body_read_cases:
            opener = _FakeOpener(
                _FakeCalendarResponse(b"unused", read_error=failure)
            )
            with self.subTest(name=name), patch(
                "src.apps.Wrike.urllib.request.build_opener",
                return_value=opener,
            ):
                result = wrike._Wrike__fetch_vacation_calendar_text(private_url)
            self.assertIsInstance(result, CalendarError)
            self.assertEqual(result.code, expected_code)
            self.assertNotIn(private_url, repr(result))
            self.assertNotIn(str(failure), repr(result))
            close_failure = getattr(failure, "close", None)
            if callable(close_failure):
                close_failure()

        rejected_target = (
            "https://redirect.invalid/private.ics?secret=location-sentinel"
        )

        def rejecting_opener(handler):
            class _RedirectingOpener:
                def open(self, request, timeout=None):
                    handler.redirect_request(
                        request,
                        None,
                        302,
                        "private redirect status",
                        {"Location": rejected_target},
                        rejected_target,
                    )

            return _RedirectingOpener()

        with patch(
            "src.apps.Wrike.urllib.request.build_opener",
            side_effect=rejecting_opener,
        ):
            rejected = wrike._Wrike__fetch_vacation_calendar_text(private_url)
        self.assertIsInstance(rejected, CalendarError)
        self.assertEqual(rejected.code, CalendarErrorCode.REDIRECT_REJECTED)
        self.assertNotIn(rejected_target, repr(rejected))

        allowed_target = (
            "https://calendar.googleusercontent.com/calendar/ical/redirect/basic.ics"
        )
        allowed_document = "BEGIN:VCALENDAR\r\nEND:VCALENDAR"
        redirect_requests = []

        def allowing_opener(handler):
            class _RedirectingOpener:
                def open(self, request, timeout=None):
                    redirect_requests.append(request.full_url)
                    redirected = handler.redirect_request(
                        request,
                        None,
                        302,
                        "allowed redirect status",
                        {"Location": allowed_target},
                        allowed_target,
                    )
                    redirect_requests.append(redirected.full_url)
                    return _FakeCalendarResponse(
                        allowed_document.encode("utf-8"),
                        url=allowed_target,
                    )

            return _RedirectingOpener()

        with patch(
            "src.apps.Wrike.urllib.request.build_opener",
            side_effect=allowing_opener,
        ):
            allowed = wrike._Wrike__fetch_vacation_calendar_text(private_url)
        self.assertIsInstance(allowed, CalendarSuccess)
        self.assertEqual(allowed.value, allowed_document)
        self.assertEqual(redirect_requests, [private_url, allowed_target])

    def test_worker_retains_last_good_and_redacts_private_calendar_data(self) -> None:
        wrike = self._new_wrike()
        root = _FakeRoot()
        private_values = (
            "https://calendar.google.com/calendar/ical/private/basic.ics?secret=query-token",
            "Location-like private redirect marker",
            "private transport exception text",
            "private response body marker",
            "private calendar name marker",
            "private vacation event title marker",
            "김종인-ePapyrus",
        )
        wrike._Wrike__root = root
        wrike._Wrike__background_active = True
        wrike._Wrike__vacation_ical_url_session = private_values[0]
        wrike._Wrike__vacation_ical_state = "stale"
        last_good = self._empty_compiled_vacation()
        wrike._Wrike__vacation_ical_calendar = last_good
        captured_logs = []
        wrike._Wrike__log = captured_logs.append

        transport_opener = _FakeOpener(
            urllib.error.URLError(Exception(private_values[2]))
        )
        with patch(
            "src.apps.Wrike.urllib.request.build_opener",
            return_value=transport_opener,
        ):
            transport_result = wrike._Wrike__fetch_vacation_calendar_text(
                private_values[0]
            )
        self.assertIsInstance(transport_result, CalendarError)
        self.assertEqual(
            transport_result.code,
            CalendarErrorCode.DNS_OR_CONNECT,
        )

        invalid_document = "\r\n".join(private_values[1:6])
        mismatch_document = "\r\n".join(
            (
                "BEGIN:VCALENDAR",
                f"NAME:{private_values[4]}",
                f"X-PRIVATE-URL:{private_values[0]}",
                f"X-PRIVATE-LOCATION:{private_values[1]}",
                f"X-PRIVATE-ERROR:{private_values[2]}",
                f"X-PRIVATE-BODY:{private_values[3]}",
                "BEGIN:VEVENT",
                "DTSTART:20260406T090000",
                f"SUMMARY:{private_values[5]}",
                "END:VEVENT",
                "END:VCALENDAR",
            )
        )
        worker_results = (
            (transport_result, CalendarErrorCode.DNS_OR_CONNECT.value),
            (CalendarSuccess(invalid_document), CalendarErrorCode.INVALID_ICAL.value),
            (CalendarSuccess(mismatch_document), "calendar_name_mismatch"),
        )

        with patch("src.apps.Wrike.threading.Thread", _FakeThread):
            for result, expected_code in worker_results:
                wrike._Wrike__fetch_vacation_calendar_text = Mock(
                    return_value=result
                )
                wrike._Wrike__vacation_ical_tick(
                    wrike._Wrike__vacation_ical_generation
                )
                worker_thread = _FakeThread.created[-1]
                worker_thread.target()
                wrike._Wrike__drain_ui_queue()
                status = wrike.get_vacation_ical_status_snapshot()
                self.assertEqual(status["state"], "error")
                self.assertEqual(status["error_code"], expected_code)
                self.assertTrue(status["has_last_good"])
                self.assertIs(wrike._Wrike__vacation_ical_calendar, last_good)

        private_uid = "private-vacation-uid@example.invalid"
        success_document = "\r\n".join(
            (
                "BEGIN:VCALENDAR",
                f"X-WR-CALNAME:{private_values[6]}",
                "BEGIN:VEVENT",
                f"UID:{private_uid}",
                "DTSTART:20260406T090000",
                "DTEND:20260406T100000",
                f"SUMMARY:{private_values[5]} 휴가",
                "END:VEVENT",
                "END:VCALENDAR",
            )
        )
        wrike._Wrike__fetch_vacation_calendar_text = Mock(
            return_value=CalendarSuccess(success_document)
        )
        with patch("src.apps.Wrike.threading.Thread", _FakeThread):
            wrike._Wrike__vacation_ical_tick(
                wrike._Wrike__vacation_ical_generation
            )
            _FakeThread.created[-1].target()
            wrike._Wrike__drain_ui_queue()
        cached = wrike._Wrike__vacation_ical_calendar
        self.assertEqual(
            set(cached),
            {"vacation_schema_version", "calendar_matched", "events"},
        )
        self.assertTrue(cached["calendar_matched"])
        self.assertNotIn(private_uid, repr(cached))
        self.assertNotIn(private_values[5], repr(cached))
        self.assertNotIn(private_values[6], repr(cached))
        cached_day = wrike._Wrike__vacation_result_for_date(date(2026, 4, 6))
        self.assertEqual(
            set(cached_day) - {
                "availability_state",
                "available",
                "automatic_prompt_allowed",
                "using_last_good",
                "error_code",
            },
            {"calendar_matched", "all_day", "intervals", "event_count"},
        )
        self.assertEqual(cached_day["event_count"], 1)

        wrike._Wrike__vacation_ical_last_error = private_values[2]
        wrike._Wrike__vacation_ical_state = "stale"
        status = wrike.get_vacation_ical_status_snapshot()
        settings = wrike.get_settings_snapshot()
        self.assertEqual(status["error_code"], "calendar_fetch_failed")
        self.assertEqual(status["expected_calendar_name"], "")
        self.assertEqual(status["observed_calendar_name"], "")
        self.assertEqual(settings["vacation_expected_calendar_name"], "")
        self.assertEqual(settings["vacation_observed_calendar_name"], "")
        self.assertEqual(settings["vacation_calendar_name"], "")
        self.assertEqual(wrike._Wrike__vacation_ical_observed_calendar_name, "")

        view = WrikeSettingsView(None, wrike)
        view._vacation_ical_status_var = _FakeVar()
        private_status = dict(status)
        private_status["expected_calendar_name"] = private_values[4]
        private_status["observed_calendar_name"] = private_values[5]
        view._refresh_vacation_ical_status(private_status)
        ui_text = view._vacation_ical_status_var.get()
        self.assertIn("마지막 성공값으로 계산 중입니다.", ui_text)

        snapshots = json.dumps(
            {"status": status, "settings": settings},
            ensure_ascii=False,
            default=str,
        )
        rendered_logs = "\n".join(str(item) for item in captured_logs)
        for result, _expected_code in worker_results:
            for private_value in private_values:
                self.assertNotIn(private_value, repr(result))
        for private_value in private_values:
            self.assertNotIn(private_value, snapshots)
            self.assertNotIn(private_value, ui_text)
            self.assertNotIn(private_value, rendered_logs)

    def test_vacation_status_messages_are_distinct_actionable_and_private(self) -> None:
        wrike = self._new_wrike()
        wrike._Wrike__vacation_ical_url_session = (
            "https://calendar.google.com/calendar/ical/status/basic.ics"
        )
        wrike._Wrike__vacation_ical_state = "error"
        view = WrikeSettingsView(None, wrike)
        view._vacation_ical_status_var = _FakeVar()
        private_identity = "private calendar identity marker"
        codes = [code.value for code in CalendarErrorCode] + [
            "secret_unavailable",
            "calendar_name_mismatch",
            "calendar_fetch_failed",
        ]
        rendered = {}
        for code in codes:
            wrike._Wrike__vacation_ical_last_error = code
            self.assertEqual(
                wrike.get_vacation_ical_status_snapshot()["error_code"],
                code,
            )
            view._refresh_vacation_ical_status(
                {
                    "state": "error",
                    "error_code": code,
                    "has_last_good": True,
                    "expected_calendar_name": private_identity,
                    "observed_calendar_name": private_identity,
                }
            )
            text = view._vacation_ical_status_var.get()
            self.assertIn("오류", text)
            self.assertIn("주세요", text)
            self.assertIn("마지막 성공값으로 계산 중입니다.", text)
            self.assertNotIn(private_identity, text)
            rendered[code] = text
        self.assertEqual(len(set(rendered.values())), len(codes))

    def test_vacation_clear_fallback_discards_last_good_without_status_readback(
        self,
    ) -> None:
        backend = Mock(spec_set=["update_settings"])
        backend.update_settings.return_value = (True, None)
        view = WrikeSettingsView(None, backend)
        view._vacation_ical_url_var = _FakeVar("private old URL sentinel")
        view._vacation_ical_status_var = _FakeVar()
        view._vacation_ical_dirty = True
        view._vacation_ical_status = {
            "secret_present": True,
            "configured": True,
            "state": "stale",
            "last_success_ts": "2026-04-06T09:00:00",
            "error_code": "timeout",
            "fetch_running": False,
            "has_last_good": True,
        }

        view._on_clear_vacation_ical()

        backend.update_settings.assert_called_once_with(
            {"clear_vacation_ical_url": True}
        )
        self.assertEqual(view._vacation_ical_url_var.get(), "")
        self.assertFalse(view._vacation_ical_dirty)
        self.assertFalse(view._vacation_ical_status["configured"])
        self.assertEqual(view._vacation_ical_status["state"], "unconfigured")
        self.assertFalse(view._vacation_ical_status["has_last_good"])
        self.assertIsNone(view._vacation_ical_status["last_success_ts"])
        rendered = view._vacation_ical_status_var.get()
        self.assertIn("미설정", rendered)
        self.assertNotIn("마지막 성공값으로 계산 중입니다.", rendered)

    def test_vacation_replacement_fallback_discards_last_good_without_status_readback(
        self,
    ) -> None:
        backend = Mock(spec_set=["update_settings"])
        backend.update_settings.return_value = (True, None)
        view = WrikeSettingsView(None, backend)
        view._token_var = _FakeVar("")
        view._daily_var = _FakeVar("8")
        view._tooltip_var = _FakeVar("6")
        view._monitor_enabled_var = _FakeVar(False)
        view._monitor_interval_var = _FakeVar("60")
        view._lunch_enabled_var = _FakeVar(True)
        view._lunch_start_var = _FakeVar("12:00")
        view._lunch_end_var = _FakeVar("13:00")
        view._ical_keywords_var = _FakeVar("")
        view._ical_interval_var = _FakeVar("15")
        replacement_url = (
            "https://calendar.google.com/calendar/ical/replacement/basic.ics"
        )
        view._vacation_ical_url_var = _FakeVar(replacement_url)
        view._vacation_ical_status_var = _FakeVar()
        view._vacation_ical_dirty = True
        view._vacation_ical_status = {
            "secret_present": True,
            "configured": True,
            "state": "stale",
            "last_success_ts": "2026-04-06T09:00:00",
            "error_code": "timeout",
            "fetch_running": False,
            "has_last_good": True,
        }

        view._save_settings()

        payload = backend.update_settings.call_args.args[0]
        self.assertEqual(payload["vacation_ical_url"], replacement_url)
        self.assertEqual(view._vacation_ical_url_var.get(), "")
        self.assertFalse(view._vacation_ical_dirty)
        self.assertTrue(view._vacation_ical_status["configured"])
        self.assertEqual(view._vacation_ical_status["state"], "loading")
        self.assertFalse(view._vacation_ical_status["has_last_good"])
        self.assertIsNone(view._vacation_ical_status["last_success_ts"])
        rendered = view._vacation_ical_status_var.get()
        self.assertIn("확인 중", rendered)
        self.assertNotIn("마지막 성공값으로 계산 중입니다.", rendered)

    def test_panel_rows_show_provisional_targets_for_past_today_and_future(self) -> None:
        wrike = self._new_wrike()
        _FrozenDateTime.current = datetime(2026, 4, 8, 10, 0)
        wrike._Wrike__lunch_break_enabled = False
        wrike._Wrike__vacation_ical_url_session = (
            "https://calendar.google.com/calendar/ical/provisional/basic.ics"
        )
        wrike._Wrike__vacation_ical_state = "loading"
        wrike.update_workday_plan(date(2026, 4, 8), 8 * 60, "08:00")
        self._install_snapshot(
            wrike,
            make_loading_snapshot(generation=12),
        )

        model = wrike._Wrike__build_worktime_panel_model()
        today_text = "\n".join(line.text for line in model.today_lines)
        self.assertIn("Wrike 기록 조회 불가", today_text)
        self.assertIn("현재 기대 2시간 (임시)", today_text)
        self.assertIn("현재 기준 조회 불가 (임시)", today_text)
        self.assertIn("예상 퇴근 16:00 (임시)", today_text)
        self.assertIn("휴가 미확정 (loading)", today_text)
        self.assertIn("휴가 미반영 임시 목표 8시간", today_text)
        self.assertNotIn("현재 기대 조회 불가", today_text)
        self.assertNotIn("적용 목표 조회 불가", today_text)

        monday = model.rows[0].summary
        tuesday = model.rows[1].summary
        today = model.rows[2].summary
        friday = model.rows[4].summary
        self.assertIn("휴가 미반영 임시 목표 8시간", monday)
        self.assertIn("Wrike 조회 불가", monday)
        self.assertIn("휴가 미확정", monday)
        self.assertIn("Wrike 조회 불가", tuesday)
        self.assertIn("휴가 미반영 임시 목표 8시간", tuesday)
        self.assertIn("현재 기대 2시간 (임시)", today)
        self.assertIn("휴가 미확정", today)
        self.assertIn("휴가 미반영 임시 목표 8시간", friday)
        self.assertIn("휴가 미확정", friday)

    def test_configured_vacation_loading_and_error_fail_closed_with_last_good_rules(self) -> None:
        wrike = self._new_wrike()
        root = _FakeRoot()
        panel = _FakePanel()
        wrike._Wrike__root = root
        wrike._Wrike__worktime_panel = panel
        wrike._Wrike__worktime_panel_root = root
        wrike._Wrike__vacation_ical_url_session = (
            "https://calendar.google.com/calendar/ical/source-a/basic.ics"
        )
        wrike._Wrike__vacation_ical_state = "loading"

        wrike._Wrike__on_worktime_activity(datetime(2026, 4, 6, 8, 5))
        self.assertIsNone(
            wrike._Wrike__worktime_state_store.get_activity_prompt(
                date(2026, 4, 6)
            )
        )
        self.assertEqual(panel.show_calls, [])

        wrike._Wrike__lunch_break_enabled = False
        wrike.update_workday_plan(date(2026, 4, 6), 480, "08:00")
        snapshot = self._fresh_snapshot(
            (120, 0, 0, 0, 0, 0, 0),
            generation=9,
            fetched_at=datetime(2026, 4, 6, 10, 0),
        )
        self._install_snapshot(wrike, snapshot)
        loading = wrike._Wrike__today_overview(
            datetime(2026, 4, 6, 10, 0),
            snapshot,
        )
        self.assertFalse(loading.vacation_available)
        self.assertTrue(loading.expected_available)
        self.assertEqual(loading.expected_now_minutes, 120)
        self.assertEqual(loading.realtime_delta_minutes, 0)
        self.assertEqual(
            loading.projected_quit,
            datetime(2026, 4, 6, 16, 0),
        )

        wrike._Wrike__vacation_ical_state = "error"
        wrike._Wrike__vacation_ical_last_error = "calendar_fetch_failed"
        no_last_good = wrike._Wrike__vacation_result_for_date(date(2026, 4, 6))
        self.assertFalse(no_last_good["available"])
        self.assertFalse(no_last_good["automatic_prompt_allowed"])

        wrike._Wrike__vacation_ical_calendar = self._empty_compiled_vacation()
        vacation = {
            "calendar_matched": True,
            "all_day": False,
            "intervals": [],
            "event_count": 0,
        }
        with patch(
            "src.apps.Wrike.vacation_events_for_day",
            return_value=vacation,
        ):
            retained = wrike._Wrike__vacation_result_for_date(date(2026, 4, 6))
        self.assertTrue(retained["available"])
        self.assertTrue(retained["using_last_good"])
        self.assertFalse(retained["automatic_prompt_allowed"])

        wrike._Wrike__vacation_secret_store.protect = Mock(
            return_value="dpapi:new-source"
        )
        ok, error = wrike.update_settings(
            {
                "vacation_ical_url": (
                    "https://calendar.google.com/calendar/ical/source-b/basic.ics"
                )
            }
        )
        self.assertTrue(ok, error)
        self.assertEqual(wrike._Wrike__vacation_ical_calendar, {})
        self.assertEqual(wrike._Wrike__vacation_ical_state, "loading")

    def test_stale_vacation_callback_cannot_clear_new_fetch_owner(self) -> None:
        wrike = self._new_wrike()
        root = _FakeRoot()
        wrike._Wrike__root = root
        wrike._Wrike__background_active = True
        wrike._Wrike__vacation_ical_url_session = (
            "https://calendar.google.com/calendar/ical/synthetic/basic.ics"
        )
        calendar_document = "\r\n".join(
            (
                "BEGIN:VCALENDAR",
                "X-WR-CALNAME:김종인-ePapyrus",
                "END:VCALENDAR",
            )
        )
        wrike._Wrike__fetch_vacation_calendar_text = Mock(
            return_value=CalendarSuccess(calendar_document)
        )

        with patch("src.apps.Wrike.threading.Thread", _FakeThread):
            wrike._Wrike__start_vacation_ical_polling()
            first_generation = wrike._Wrike__vacation_ical_generation
            wrike._Wrike__vacation_ical_tick(first_generation)
            first_thread = _FakeThread.created[-1]
            first_owner = wrike._Wrike__vacation_ical_fetch_owner

            wrike._Wrike__start_vacation_ical_polling()
            second_generation = wrike._Wrike__vacation_ical_generation
            wrike._Wrike__vacation_ical_tick(second_generation)
            second_thread = _FakeThread.created[-1]
            second_owner = wrike._Wrike__vacation_ical_fetch_owner

            self.assertIsNot(first_owner, second_owner)
            self.assertTrue(wrike.get_vacation_ical_status_snapshot()["fetch_running"])

            first_thread.target()
            wrike._Wrike__drain_ui_queue()
            self.assertIs(wrike._Wrike__vacation_ical_fetch_owner, second_owner)
            self.assertTrue(wrike.get_vacation_ical_status_snapshot()["fetch_running"])

            second_thread.target()
            wrike._Wrike__drain_ui_queue()

        self.assertIsNone(wrike._Wrike__vacation_ical_fetch_owner)
        status = wrike.get_vacation_ical_status_snapshot()
        self.assertFalse(status["fetch_running"])
        self.assertEqual(status["state"], "fresh")
        self.assertEqual(status["expected_calendar_name"], "")
        self.assertEqual(status["observed_calendar_name"], "")
        self.assertEqual(
            wrike._Wrike__vacation_ical_calendar,
            self._empty_compiled_vacation(),
        )

    def test_weekly_vacation_results_are_cached_per_calendar_and_date(self) -> None:
        wrike = self._new_wrike()
        _FrozenDateTime.current = datetime(2026, 4, 8, 10, 0)
        self._install_snapshot(
            wrike,
            self._fresh_snapshot(
                generation=5,
                fetched_at=_FrozenDateTime.current,
            ),
        )
        wrike._Wrike__vacation_ical_url_session = (
            "https://calendar.google.com/calendar/ical/synthetic/basic.ics"
        )
        wrike._Wrike__vacation_ical_state = "fresh"
        wrike._Wrike__vacation_ical_calendar = self._empty_compiled_vacation()
        result = {
            "calendar_matched": True,
            "all_day": False,
            "intervals": [],
            "event_count": 0,
        }

        with patch(
            "src.apps.Wrike.vacation_events_for_day",
            return_value=result,
        ) as lookup:
            wrike._Wrike__build_worktime_panel_model()
            wrike._Wrike__build_worktime_panel_model()
            self.assertEqual(lookup.call_count, 7)

            wrike._Wrike__vacation_ical_calendar = (
                self._empty_compiled_vacation()
            )
            wrike._Wrike__build_worktime_panel_model()
            self.assertEqual(lookup.call_count, 14)

    def test_monitor_tooltip_uses_one_authoritative_snapshot_for_all_rows(self) -> None:
        wrike = self._new_wrike()
        _FrozenDateTime.current = datetime(2026, 4, 6, 10, 0)
        wrike.update_workday_plan(date(2026, 4, 6), 480, "08:00")
        authoritative = self._fresh_snapshot(
            (120, 0, 0, 0, 0, 0, 0),
            generation=14,
            fetched_at=_FrozenDateTime.current,
        )
        wrike._Wrike__monitor_folder_path = [
            {"id": "legacy-folder", "title": "Legacy scope"}
        ]

        rows = wrike._Wrike__compose_timelog_summary_rows(authoritative)
        text = "\n".join(row[0] for row in rows)

        self.assertIn("범위: 내 전체 타임로그 · snapshot generation 14", text)
        self.assertIn("Wrike 기록 2시간 · 현재 기대 2시간", text)
        self.assertIn("2026-04-06 (월): Wrike 기록 2시간", text)
        self.assertNotIn("폴더:", text)
        self.assertNotIn("Wrike 기록 조회 불가", text)

    def test_background_stop_blocks_panel_refresh_and_shutdown_reinvalidates(self) -> None:
        wrike = self._new_wrike()
        root = _FakeRoot()
        panel = _FakePanel()
        panel.visible = True
        watcher = _FakeWatcher()
        wrike._Wrike__root = root
        wrike._Wrike__background_active = True
        wrike._Wrike__worktime_panel = panel
        wrike._Wrike__worktime_panel_root = root
        wrike._Wrike__activity_watcher = watcher
        wrike._Wrike__wrike_api_token_session = "token"
        self._install_snapshot(
            wrike,
            self._fresh_snapshot(
                generation=4,
                fetched_at=datetime(2026, 4, 6, 8, 0),
            ),
        )
        _FrozenDateTime.current = datetime(2026, 4, 6, 10, 0)

        wrike.stop_background()
        generation_after_stop = wrike._Wrike__timelog_refresh_generation
        self.assertEqual(panel.hide_calls, 1)
        panel.visible = True
        with patch("src.apps.Wrike.threading.Thread", _FakeThread):
            wrike._Wrike__build_worktime_panel_model()
            requested = wrike._Wrike__request_timelog_snapshot_refresh(force=True)
        self.assertIsNone(requested)
        self.assertEqual(_FakeThread.created, [])

        wrike._Wrike__timelog_refresh_running = True
        wrike._Wrike__timelog_refresh_running_generation = generation_after_stop
        wrike.shutdown()
        self.assertGreater(
            wrike._Wrike__timelog_refresh_generation,
            generation_after_stop,
        )
        self.assertFalse(wrike._Wrike__timelog_refresh_running)
        self.assertIsNone(wrike._Wrike__root)

    def test_loaded_panel_timeout_is_clamped_and_compat_reuse_is_safe(self) -> None:
        config_dir = self.appdata / "windows-supporter"
        config_dir.mkdir(parents=True, exist_ok=True)
        settings_path = config_dir / "wrike_settings.json"
        settings_path.write_text(
            json.dumps(
                {
                    "settings_version": 7,
                    "tooltip_duration_ms": 100,
                }
            ),
            encoding="utf-8",
        )

        wrike = self._new_wrike()
        self.assertEqual(
            wrike.get_settings_snapshot()["tooltip_duration_ms"],
            1200,
        )
        self.assertEqual(
            json.loads(settings_path.read_text(encoding="utf-8"))[
                "tooltip_duration_ms"
            ],
            1200,
        )

        root = _FakeRoot()
        with patch("src.apps.Wrike.WorktimeQuickPanel", _FakePanel):
            panel = wrike._Wrike__ensure_worktime_panel(root)
        self.assertEqual(panel.idle_timeout_ms, 1200)

        compatibility_panel = object()
        wrike._Wrike__worktime_panel = compatibility_panel
        wrike._Wrike__worktime_panel_root = root
        self.assertIs(
            wrike._Wrike__ensure_worktime_panel(root),
            compatibility_panel,
        )

    def test_singleton_toggle_shutdown_and_session_unlock_lifecycle(self) -> None:
        wrike = self._new_wrike()
        root = _FakeRoot()
        wrike._Wrike__root = root
        wrike._Wrike__background_active = True
        watcher = _FakeWatcher()
        wrike._Wrike__activity_watcher = watcher
        gated = self._fresh_snapshot((120, 0, 0, 0, 0, 0, 0), generation=20)
        baseline = self._fresh_snapshot((60, 0, 0, 0, 0, 0, 0), generation=21)
        equal = self._fresh_snapshot((60, 0, 0, 0, 0, 0, 0), generation=22)
        decrease = self._fresh_snapshot((30, 0, 0, 0, 0, 0, 0), generation=23)
        increase = self._fresh_snapshot((45, 0, 0, 0, 0, 0, 0), generation=24)

        with (
            patch("src.apps.Wrike.WorktimeQuickPanel", _FakePanel),
            patch.object(
                wrike,
                "_Wrike__request_timelog_snapshot_refresh",
            ) as request_refresh,
            patch.object(wrike, "_Wrike__show_tooltip") as legacy_tooltip,
            patch.object(
                wrike,
                "_Wrike__build_timelog_summary_lines",
            ) as legacy_summary,
        ):
            wrike._Wrike__background_active = False
            wrike._Wrike__monitor_enabled = True
            wrike._Wrike__update_monitor_from_snapshot(gated)
            self.assertIsNone(wrike._Wrike__monitor_last_total_minutes)

            wrike._Wrike__background_active = True
            wrike._Wrike__monitor_enabled = False
            wrike._Wrike__update_monitor_from_snapshot(gated)
            self.assertIsNone(wrike._Wrike__monitor_last_total_minutes)

            wrike._Wrike__monitor_enabled = True
            wrike._Wrike__update_monitor_from_snapshot(baseline)
            wrike._Wrike__update_monitor_from_snapshot(equal)
            wrike._Wrike__update_monitor_from_snapshot(decrease)
            self.assertEqual(_FakePanel.instances, [])
            self.assertEqual(wrike._Wrike__monitor_last_total_minutes, 30)

            panel = wrike._Wrike__ensure_worktime_panel(root)
            panel.show_result = False
            wrike._Wrike__update_monitor_from_snapshot(increase)
            self.assertEqual(wrike._Wrike__monitor_last_total_minutes, 30)

            panel.show_result = True
            wrike._Wrike__update_monitor_from_snapshot(increase)
            self.assertEqual(wrike._Wrike__monitor_last_total_minutes, 45)
            wrike.show_weekly_timelog_summary(root)
            wrike.show_weekly_timelog_summary(root)

        self.assertEqual(wrike._Wrike__monitor_last_total_minutes, 45)
        self.assertEqual(len(_FakePanel.instances), 1)
        panel = _FakePanel.instances[0]
        self.assertEqual(panel.idle_timeout_ms, 6000)
        self.assertEqual(panel.idle_timeout_updates, [6000, 6000, 6000, 6000])
        self.assertEqual(panel.show_calls, [False, False])
        self.assertEqual(panel.toggle_calls, [False, False])
        self.assertEqual(request_refresh.call_count, 2)
        self.assertEqual(
            [item.kwargs.get("force") for item in request_refresh.call_args_list],
            [False, True],
        )
        legacy_tooltip.assert_not_called()
        legacy_summary.assert_not_called()

        ok, error = wrike.update_settings({"tooltip_duration_ms": 2500})
        self.assertTrue(ok, error)
        self.assertEqual(panel.idle_timeout_ms, 2500)
        self.assertEqual(panel.idle_timeout_updates[-1], 2500)

        panel.hide()
        wrike.on_session_unlock()
        self.assertEqual(watcher.reset_calls, 1)
        generation_before = wrike._Wrike__timelog_refresh_generation
        wrike.shutdown()
        wrike.shutdown()
        self.assertGreater(wrike._Wrike__timelog_refresh_generation, generation_before)
        self.assertEqual(watcher.stop_calls, 1)
        self.assertEqual(panel.destroy_calls, 1)
        self.assertIsNone(wrike._Wrike__root)

    def test_monitor_quick_panel_cold_disabled_is_noop(self) -> None:
        monitor = Monitor()
        root = _FakeRoot()
        event_queue = queue.SimpleQueue()
        monitor._Monitor__background_enabled = False
        monitor._Monitor__root = root
        monitor._Monitor__event_queue = event_queue

        with patch("src.apps.Monitor.Wrike") as wrike_type:
            monitor.show_worktime_quick_panel()

        wrike_type.assert_not_called()
        with self.assertRaises(queue.Empty):
            event_queue.get_nowait()

    def test_monitor_quick_panel_disabled_after_attach_is_noop(self) -> None:
        monitor = Monitor()
        root = _FakeRoot()
        event_queue = queue.SimpleQueue()
        wrike = MagicMock()
        monitor._Monitor__background_enabled = True
        monitor._Monitor__root = root
        monitor._Monitor__event_queue = event_queue
        monitor._Monitor__wrike = wrike
        monitor._Monitor__wrike_attached = True
        monitor._Monitor__lib.keyboard = _FakeKeyboard()

        with patch.object(monitor, "_Monitor__save_background_enabled"):
            self.assertFalse(monitor.set_background_enabled(False))
        wrike.stop_background.assert_called_once_with()
        wrike.reset_mock()

        monitor.show_worktime_quick_panel()

        wrike.attach.assert_not_called()
        wrike.start_background.assert_not_called()
        wrike.show_weekly_timelog_summary.assert_not_called()
        with self.assertRaises(queue.Empty):
            event_queue.get_nowait()

    def test_monitor_quick_panel_queued_action_rechecks_background_state(self) -> None:
        monitor = Monitor()
        root = _FakeRoot()
        event_queue = queue.SimpleQueue()
        wrike = MagicMock()
        monitor._Monitor__background_enabled = True
        monitor._Monitor__root = root
        monitor._Monitor__event_queue = event_queue
        monitor._Monitor__wrike = wrike
        monitor._Monitor__wrike_attached = False
        monitor._Monitor__lib.keyboard = _FakeKeyboard()

        monitor.show_worktime_quick_panel()
        queued = event_queue.get_nowait()
        with patch.object(monitor, "_Monitor__save_background_enabled"):
            self.assertFalse(monitor.set_background_enabled(False))
        wrike.reset_mock()

        queued()

        wrike.attach.assert_not_called()
        wrike.start_background.assert_not_called()
        wrike.show_weekly_timelog_summary.assert_not_called()

    def test_monitor_keeps_ctrl_alt_w_ui_queue_and_forwards_wrike_lifecycle(self) -> None:
        monitor = Monitor()
        root = _FakeRoot()
        event_queue = queue.SimpleQueue()
        wrike = MagicMock()
        monitor._Monitor__background_enabled = True
        monitor._Monitor__root = root
        monitor._Monitor__event_queue = event_queue
        monitor._Monitor__wrike = wrike
        monitor._Monitor__wrike_attached = True
        monitor._Monitor__lib.keyboard = _FakeKeyboard()

        monitor.show_worktime_quick_panel()
        wrike.show_weekly_timelog_summary.assert_not_called()
        queued = event_queue.get_nowait()
        queued()
        wrike.show_weekly_timelog_summary.assert_called_once_with(root)

        monitor.on_session_unlock()
        wrike.on_session_unlock.assert_called_once_with()
        monitor._Monitor__stop_background_tasks()
        self.assertGreaterEqual(wrike.stop_background.call_count, 1)
        monitor.shutdown()
        wrike.shutdown.assert_called_once_with()
        self.assertIsNone(monitor._Monitor__root)
        self.assertIsNone(monitor._Monitor__event_queue)


if __name__ == "__main__":
    unittest.main()
