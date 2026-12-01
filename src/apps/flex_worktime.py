"""Read-only Flex worktime synchronization through the employee's browser session.

The module deliberately keeps browser/session handling and schedule parsing
independent from the Tk application.  It never attempts to create or modify a
Flex work record.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import os
import re
import time
from typing import Any, Callable
from urllib.parse import SplitResult, parse_qs, urlsplit
from zoneinfo import ZoneInfo


# Flex's current "My Work" route preserves the destination through login when
# the browser session is not authenticated.  The older
# ``/time-tracking/work-record/my`` route now redirects in the UI and can make
# Playwright navigation time out before the schedule API/content is observed.
_FLEX_ORIGIN = "https://flex.team"
_FLEX_MY_WORK_PATH = "/time-tracking/my-work-record"
FLEX_WEB_URL = f"{_FLEX_ORIGIN}{_FLEX_MY_WORK_PATH}"
_FLEX_TIME_ZONE = timezone(timedelta(hours=9), "Asia/Seoul")
_FLEX_SELF_STATUS = re.compile(
    r"/api/v2/time-tracking/work-clock/users/([A-Za-z0-9_-]{1,128})/current-status"
)
_FLEX_WORK_SUMMARY = re.compile(
    r"/api/v3/time-tracking/users/([A-Za-z0-9_-]{1,128})/work-schedules/summary/by-date-range"
)
FLEX_BROWSER_PROFILE_DIR_NAME = "flex-profile"
# Flex's web session expires on the server side (observed: seven days after
# the employee's login).  These browser error codes mean the employee has to
# log in again in the app's headed Flex login window.
FLEX_LOGIN_ERROR_CODES = frozenset({"login_required", "login_timeout"})
# A background sync that found the employee's headed Flex window still open.
# The window is user-owned (``Flex 웹 열기`` or overtime registration), so the
# sync is skipped instead of closing it.
FLEX_SYNC_DEFERRED_CODE = "login_window_open"
# A background sync skipped while the app's own login window waits for the
# employee to log in.  The login is still required, so the panel keeps saying
# so instead of reporting a generic open window.
FLEX_SYNC_LOGIN_PENDING_CODE = "login_pending"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_BREAK_WORDS = ("휴게", "break", "rest")
_OVERTIME_WORDS = (
    "연장",
    "초과",
    "overtime",
    "extra",
    "야간",
    "night",
    "휴일",
    "holiday",
)
_CLOCK_TYPES = frozenset({"WORK_CLOCK", "CLOCK", "WORKCLOCK"})
_RECORD_TYPES = frozenset({"WORK_RECORD", "RECORD", "SCHEDULE"})


class FlexScheduleError(RuntimeError):
    """A safe failure while parsing a browser-captured Flex schedule."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "schedule_error",
    ) -> None:
        super().__init__(str(message))
        self.code = str(code or "schedule_error")


class FlexBrowserError(RuntimeError):
    """A safe, user-facing failure from the Flex browser session."""

    def __init__(self, message: str, *, code: str = "browser_error") -> None:
        super().__init__(str(message))
        self.code = str(code or "browser_error")


def flex_work_date(now: datetime) -> date:
    """Return the date on Flex's Seoul calendar for this instant."""
    return now.astimezone(_FLEX_TIME_ZONE).date()


def flex_work_week(now: datetime) -> tuple[date, date]:
    today = flex_work_date(now)
    monday = today - timedelta(days=today.weekday())
    return monday, monday + timedelta(days=6)


@dataclass(frozen=True, slots=True)
class FlexWeeklyWorkTotal:
    """Flex's recognized minutes for Monday through Sunday, including paid leave."""

    week_start: date
    week_end: date
    minutes: int


@dataclass(frozen=True, slots=True)
class FlexBrowserSyncResult:
    """A browser sync result plus the employee number found in Flex."""

    schedules: dict[date, "FlexDaySchedule"]
    employee_number: str = ""
    weekly_work_total: FlexWeeklyWorkTotal | None = None
    daily_schedule_available: bool = True


@dataclass(frozen=True, slots=True)
class FlexWorkBlock:
    """One planned or actual work/rest block returned by Flex."""

    form_name: str
    start: datetime
    end: datetime | None
    source_type: str

    @property
    def is_break(self) -> bool:
        value = f"{self.form_name} {self.source_type}".casefold()
        return any(word.casefold() in value for word in _BREAK_WORDS)

    @property
    def is_overtime(self) -> bool:
        value = f"{self.form_name} {self.source_type}".casefold()
        return any(word.casefold() in value for word in _OVERTIME_WORDS)

    @property
    def is_clock(self) -> bool:
        return self.source_type in _CLOCK_TYPES

    @property
    def is_record(self) -> bool:
        return self.source_type in _RECORD_TYPES


@dataclass(frozen=True, slots=True)
class FlexDaySchedule:
    """Normalized work schedule for one local calendar date."""

    date: date
    blocks: tuple[FlexWorkBlock, ...]
    break_intervals: tuple[tuple[datetime, datetime], ...]
    scheduled_start: datetime | None
    regular_quit: datetime | None
    scheduled_quit: datetime | None
    actual_start: datetime | None
    actual_quit: datetime | None
    target_minutes: int
    overtime_assigned_minutes: int
    overtime_scheduled_quit: datetime | None
    fetched_at: datetime
    leave_minutes: int = 0
    leave_all_day: bool = False
    leave_intervals: tuple[tuple[datetime, datetime], ...] = ()
    day_off_types: tuple[str, ...] = ()

    @property
    def has_data(self) -> bool:
        return bool(self.blocks)

    @property
    def regular_work_minutes(self) -> int:
        """Return net regular work without assigned overtime or leave."""

        return max(
            0,
            min(
                1440,
                int(self.target_minutes)
                - int(self.overtime_assigned_minutes)
                - int(self.leave_minutes),
            ),
        )


def _parse_datetime(value: Any) -> datetime | None:
    has_explicit_zone = False
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, dict):
        raw_timestamp = _first_value(
            value,
            "timestamp",
            "epochMillis",
            "epochMilliseconds",
            "milliseconds",
        )
        try:
            timestamp = float(raw_timestamp)
        except (TypeError, ValueError):
            return None
        if abs(timestamp) >= 100_000_000_000:
            timestamp /= 1000.0
        try:
            parsed = datetime.fromtimestamp(timestamp, tz=timezone.utc)
            zone_name = str(
                _first_value(value, "zoneId", "timezone", "timeZone") or ""
            ).strip()
            if zone_name:
                has_explicit_zone = True
                try:
                    parsed = parsed.astimezone(ZoneInfo(zone_name))
                except Exception:
                    parsed = parsed.astimezone()
            else:
                parsed = parsed.astimezone()
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(raw)
        except Exception:
            return None
    else:
        return None
    if has_explicit_zone and parsed.tzinfo is not None:
        return parsed.replace(tzinfo=None)
    if parsed.tzinfo is not None:
        return parsed.astimezone().replace(tzinfo=None)
    return parsed


def _parse_day(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value or "").strip()
    if len(raw) >= 10:
        raw = raw[:10]
    if not _DATE_RE.fullmatch(raw):
        return None
    try:
        parsed = datetime.strptime(raw, "%Y-%m-%d").date()
    except Exception:
        return None
    return parsed if parsed.isoformat() == raw else None


def _first_value(source: dict, *names: str) -> Any:
    for name in names:
        if name in source and source[name] is not None:
            return source[name]
    return None


def _as_list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, dict):
        return list(value.values())
    return []


_EMPLOYEE_NUMBER_KEYS = (
    "employeeNumber",
    "employeeNo",
    "employeeCode",
    "personnelNumber",
    "personnelNo",
    "staffNumber",
    "staffNo",
    "memberNumber",
    "userNumber",
    "employee_number",
    "employee_no",
    "employee_code",
    "personnel_number",
    "personnel_no",
    "staff_number",
    "staff_no",
    "member_number",
    "user_number",
    "사번",
    "사원번호",
    "직원번호",
)
_EMPLOYEE_ID_KEYS = ("employeeId", "employee_id")


def _normalize_employee_number(value: Any) -> str:
    raw = str(value or "").strip().strip(".,;:)]}")
    if not raw or len(raw) > 120:
        return ""
    if "@" in raw or raw.casefold().startswith(("http://", "https://")):
        return ""
    return raw


def _employee_value(value: dict, *, include_id: bool = True) -> str:
    if not isinstance(value, dict):
        return ""
    candidate = _first_value(value, *_EMPLOYEE_NUMBER_KEYS)
    if candidate is None:
        for nested_name in (
            "employee",
            "employeeInfo",
            "staff",
            "person",
            "user",
            "member",
            "profile",
        ):
            nested = value.get(nested_name)
            if isinstance(nested, dict):
                nested_value = _employee_value(nested, include_id=include_id)
                if nested_value:
                    return nested_value
    if candidate is None and include_id:
        candidate = _first_value(value, *_EMPLOYEE_ID_KEYS)
    return _normalize_employee_number(candidate)


def _employee_number_from_mapping(value: dict) -> str:
    """Extract an employee-number field without treating a generic user id as one."""

    direct = _employee_value(value, include_id=False)
    if direct:
        return direct
    candidate = _normalize_employee_number(
        _first_value(value, *_EMPLOYEE_ID_KEYS)
    )
    if not candidate or re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f-]{27,}", candidate, re.IGNORECASE
    ):
        return ""
    return candidate


def _day_entries(user_schedule: dict) -> list[tuple[date | None, dict]]:
    raw_days = _first_value(
        user_schedule,
        "days",
        "workDays",
        "workSchedules",
        "schedules",
    )
    if isinstance(raw_days, dict):
        result = []
        for key, item in raw_days.items():
            if isinstance(item, dict):
                result.append((_parse_day(key), item))
        return result
    if isinstance(raw_days, list):
        result = []
        for item in raw_days:
            if isinstance(item, dict):
                result.append(
                    (
                        _parse_day(
                            _first_value(item, "date", "workDate", "day", "workDay")
                        ),
                        item,
                    )
                )
        return result
    day = _parse_day(
        _first_value(
            user_schedule,
            "date",
            "workDate",
            "day",
            "workDay",
        )
    )
    return [(day, user_schedule)] if day is not None else []


def _block_entries(day_entry: dict) -> list[dict]:
    raw_blocks = _first_value(
        day_entry,
        "workBlocks",
        "blocks",
        "workBlock",
        "timeBlocks",
    )
    if isinstance(raw_blocks, dict):
        nested = _first_value(raw_blocks, "workBlocks", "blocks", "items")
        raw_blocks = nested if nested is not None else list(raw_blocks.values())
    return [item for item in _as_list(raw_blocks) if isinstance(item, dict)]


def _normalize_source_type(raw: dict) -> str:
    value = _first_value(raw, "type", "blockType", "sourceType", "workType")
    return str(value or "").strip().upper().replace("-", "_")


def _normalize_block(raw: dict) -> FlexWorkBlock | None:
    nested = raw.get("block")
    if isinstance(nested, dict):
        merged = dict(nested)
        merged.update({key: value for key, value in raw.items() if key != "block"})
        raw = merged
    if _normalize_source_type(raw).endswith("TIME_OFF"):
        return None
    start = _parse_datetime(
        _first_value(
            raw,
            "blockFrom",
            "from",
            "start",
            "startAt",
            "workFrom",
            "beginAt",
        )
    )
    if start is None:
        return None
    end = _parse_datetime(
        _first_value(
            raw,
            "blockTo",
            "to",
            "end",
            "endAt",
            "workTo",
            "finishAt",
        )
    )
    source_type = _normalize_source_type(raw)
    form_name = str(
        _first_value(
            raw,
            "formName",
            "workFormName",
            "name",
            "label",
            "title",
            "workTypeName",
        )
        or ""
    ).strip()
    if not form_name:
        form_name = source_type or "근무"
    return FlexWorkBlock(form_name, start, end, source_type)


def _duration_minutes(start: datetime, end: datetime | None, now: datetime) -> int:
    resolved_end = end if end is not None else now
    if resolved_end <= start:
        return 0
    return max(0, int((resolved_end - start).total_seconds() // 60))


def _overlap_minutes(
    start: datetime,
    end: datetime | None,
    intervals: tuple[tuple[datetime, datetime], ...],
    now: datetime,
) -> int:
    resolved_end = end if end is not None else now
    total = 0
    for break_start, break_end in intervals:
        left = max(start, break_start)
        right = min(resolved_end, break_end)
        if right > left:
            total += int((right - left).total_seconds() // 60)
    return total


def _normalize_time_off_entry(raw: dict) -> dict | None:
    """Normalize one approved-leave block into minutes/all-day/interval facts."""

    if not isinstance(raw, dict):
        return None
    value = raw.get("value")
    if not isinstance(value, dict):
        value = raw
    try:
        used_minutes = max(
            0,
            min(
                1440,
                int(
                    _first_value(value, "usedMinutes", "minutes", "used")
                    or _first_value(raw, "usedMinutes", "minutes", "used")
                    or 0
                ),
            ),
        )
    except (TypeError, ValueError):
        used_minutes = 0
    status = str(
        _first_value(value, "status", "approvalStatus")
        or _first_value(raw, "status", "approvalStatus")
        or ""
    ).upper()
    approval = _first_value(value, "approval") or raw.get("approval")
    approval_status = (
        str(_first_value(approval, "status") or "").upper()
        if isinstance(approval, dict)
        else ""
    )
    if not approval_status:
        approval_status = str(
            _first_value(value, "approvalStatus")
            or _first_value(raw, "approvalStatus")
            or ""
        ).upper()
    cancel_approvals = _as_list(
        _first_value(value, "cancelApprovals") or raw.get("cancelApprovals")
    )
    cancelled = any(
        isinstance(entry, dict)
        and str(entry.get("status") or "").strip().upper() == "APPROVED"
        for entry in cancel_approvals
    )
    approved = (not cancelled) and (
        status in {"APPROVAL_COMPLETED", "APPROVED"}
        or approval_status == "APPROVED"
    )
    all_day_flag = (
        _first_value(value, "allDay", "all_day")
        if _first_value(value, "allDay", "all_day") is not None
        else _first_value(raw, "allDay", "all_day")
    )
    all_day = all_day_flag is True or str(all_day_flag).strip().lower() == "true"
    start = _parse_datetime(
        _first_value(
            value, "startTimestamp", "blockFrom", "from", "start", "startAt"
        )
        or _first_value(raw, "startTimestamp", "blockFrom", "from", "start", "startAt")
    )
    end = _parse_datetime(
        _first_value(
            value,
            "endTimestampExclusive",
            "endTimestamp",
            "blockTo",
            "to",
            "end",
            "endAt",
        )
        or _first_value(
            raw,
            "endTimestampExclusive",
            "endTimestamp",
            "blockTo",
            "to",
            "end",
            "endAt",
        )
    )
    interval = None
    if (
        isinstance(start, datetime)
        and isinstance(end, datetime)
        and end > start
    ):
        interval = (start, end)
    return {
        "approved": approved,
        "all_day": all_day,
        "used_minutes": used_minutes,
        "interval": interval,
    }


def _day_off_types(raw_day: dict) -> tuple[str, ...]:
    entries = _as_list(_first_value(raw_day, "dayOffs", "day_offs", "holidays"))
    result: list[str] = []
    for entry in entries:
        raw_type = entry.get("type") if isinstance(entry, dict) else entry
        value = str(raw_type or "").strip().upper().replace("-", "_")
        if value:
            result.append(value)
    return tuple(result)


def _choose_planned_blocks(blocks: tuple[FlexWorkBlock, ...]) -> tuple[FlexWorkBlock, ...]:
    records = tuple(block for block in blocks if block.is_record)
    if records:
        return records
    non_clock = tuple(block for block in blocks if not block.is_clock)
    return non_clock or blocks


def _normalize_user_schedules(payload: dict) -> list[dict]:
    raw = payload.get("userWorkSchedules")
    if raw is None:
        raw = payload.get("userSchedules")
    if raw is None:
        raw = payload.get("data")
    if isinstance(raw, dict):
        if any(key in raw for key in ("days", "workDays", "workBlocks", "blocks")):
            return [raw]
        return [item for item in raw.values() if isinstance(item, dict)]
    return [item for item in _as_list(raw) if isinstance(item, dict)]


def parse_flex_schedule_response(
    payload: dict,
    *,
    employee_number: str = "",
    now: datetime | None = None,
) -> dict[date, FlexDaySchedule]:
    """Parse a browser-captured schedule response into local-day records.

    The parser accepts the minor envelope variations seen between Flex API
    versions while keeping the normalized model strict and deterministic.
    """

    if not isinstance(payload, dict):
        raise FlexScheduleError("Flex 근무 일정 응답 형식이 올바르지 않습니다.", code="invalid_response")
    current = now if now is not None else datetime.now()
    if current.tzinfo is not None:
        current = current.astimezone().replace(tzinfo=None)
    wanted_employee = str(employee_number or "").strip()
    result: dict[date, FlexDaySchedule] = {}
    for user_schedule in _normalize_user_schedules(payload):
        actual_employee = _employee_value(user_schedule)
        if wanted_employee and actual_employee and actual_employee != wanted_employee:
            continue
        for hinted_day, day_entry in _day_entries(user_schedule):
            raw_blocks = _block_entries(day_entry)
            blocks = tuple(
                block
                for block in (_normalize_block(item) for item in raw_blocks)
                if block is not None
            )
            raw_leave_items = list(
                _as_list(
                    _first_value(
                        day_entry,
                        "timeOffBlocks",
                        "timeOffs",
                        "leaveBlocks",
                    )
                )
            )
            if not raw_leave_items:
                for item in raw_blocks:
                    kind = _normalize_source_type(item)
                    if kind.endswith("TIME_OFF"):
                        raw_leave_items.append(item)
            leave_entries = tuple(
                entry
                for entry in (
                    _normalize_time_off_entry(item) for item in raw_leave_items
                )
                if entry is not None and entry["approved"]
            )
            leave_minutes = sum(
                int(entry["used_minutes"]) for entry in leave_entries
            )
            leave_all_day = any(entry["all_day"] for entry in leave_entries)
            leave_intervals = tuple(
                entry["interval"]
                for entry in leave_entries
                if entry["interval"] is not None
            )
            has_leave = bool(leave_minutes or leave_all_day or leave_intervals)
            day_off_types = _day_off_types(day_entry)
            if not blocks and not has_leave and not day_off_types:
                continue
            target_day = hinted_day or min(
                (block.start.date() for block in blocks),
                default=None,
            )
            if target_day is None:
                continue
            day_start = datetime.combine(target_day, datetime.min.time())
            day_end = day_start + timedelta(days=1)
            day_blocks = tuple(
                block
                for block in blocks
                if block.start < day_end
                and (block.end is None or block.end > day_start)
            )
            if not day_blocks and not has_leave and not day_off_types:
                continue
            break_blocks = tuple(block for block in day_blocks if block.is_break)
            break_intervals = tuple(
                (
                    max(day_start, block.start),
                    min(day_end, block.end if block.end is not None else current),
                )
                for block in break_blocks
                if min(day_end, block.end if block.end is not None else current)
                > max(day_start, block.start)
            )
            planned = _choose_planned_blocks(day_blocks)
            planned_work = tuple(block for block in planned if not block.is_break)
            scheduled_start = min(
                (block.start for block in planned_work),
                default=None,
            )
            regular_blocks = tuple(block for block in planned_work if not block.is_overtime)
            overtime_blocks = tuple(block for block in planned_work if block.is_overtime)
            regular_quit = max(
                (block.end for block in regular_blocks if block.end is not None),
                default=None,
            )
            scheduled_quit = max(
                (block.end for block in planned_work if block.end is not None),
                default=None,
            )
            actual_blocks = tuple(block for block in day_blocks if block.is_clock)
            actual_work = tuple(block for block in actual_blocks if not block.is_break)
            actual_start = min((block.start for block in actual_work), default=None)
            actual_quit = max(
                (block.end for block in actual_work if block.end is not None),
                default=None,
            )
            target_minutes = 0
            for block in planned_work:
                target_minutes += max(
                    0,
                    _duration_minutes(block.start, block.end, current)
                    - _overlap_minutes(
                        block.start,
                        block.end,
                        break_intervals,
                        current,
                    ),
                )
            overtime_minutes = 0
            for block in overtime_blocks:
                overtime_minutes += max(
                    0,
                    _duration_minutes(block.start, block.end, current)
                    - _overlap_minutes(
                        block.start,
                        block.end,
                        break_intervals,
                        current,
                    ),
                )
            overtime_quit = max(
                (block.end for block in overtime_blocks if block.end is not None),
                default=None,
            )
            result[target_day] = FlexDaySchedule(
                date=target_day,
                blocks=day_blocks,
                break_intervals=break_intervals,
                scheduled_start=scheduled_start,
                regular_quit=regular_quit,
                scheduled_quit=scheduled_quit,
                actual_start=actual_start,
                actual_quit=actual_quit,
                target_minutes=max(0, min(1440, int(target_minutes) + leave_minutes)),
                overtime_assigned_minutes=max(0, min(1440, int(overtime_minutes))),
                overtime_scheduled_quit=overtime_quit,
                fetched_at=current,
                leave_minutes=max(0, min(1440, leave_minutes)),
                leave_all_day=leave_all_day,
                leave_intervals=leave_intervals,
                day_off_types=day_off_types,
            )
    return result


_BROWSER_TIME_RE = re.compile(r"(?<!\d)(\d{1,2})[:.](\d{2})(?!\d)")
_BROWSER_DATE_RE = re.compile(r"(?<!\d)(\d{4})[./-](\d{1,2})[./-](\d{1,2})(?!\d)")
_BROWSER_DURATION_RE = re.compile(
    r"(?<!\d)(\d+(?:\.\d+)?)\s*(시간|hour|hours|h|분|minute|minutes|min)",
    re.IGNORECASE,
)
_BROWSER_ACTUAL_WORDS = (
    "실제",
    "기록",
    "타각",
    "clock",
    "actual",
)
_BROWSER_START_WORDS = ("출근", "시작", "근무 시작", "start", "begin")
_BROWSER_END_WORDS = ("퇴근", "종료", "근무 종료", "end", "finish")
_BROWSER_RESPONSE_WORDS = (
    "work",
    "schedule",
    "clock",
    "attendance",
    "time-tracking",
    "overtime",
    "근무",
    "출퇴근",
    "근태",
)
_BROWSER_IDENTITY_WORDS = (
    "/account",
    "/auth",
    "/employee",
    "/employees",
    "/member",
    "/members",
    "/profile",
    "/staff",
    "/user",
    "/users",
    "identity",
    "profile",
    "employee",
    "member",
    "staff",
    "account",
    "사용자",
    "계정",
    "프로필",
    "사번",
)
_BROWSER_EMPLOYEE_RE = re.compile(
    r"(?:사번|사원번호|직원번호|"
    r"employee\s*(?:number|no|id|code)|"
    r"personnel\s*(?:number|no)|staff\s*(?:number|no))"
    r"\s*(?:[:#：]\s*|\s+)([A-Za-z0-9][A-Za-z0-9._/-]{0,119})",
    re.IGNORECASE,
)


def _browser_line_has(line: str, words: tuple[str, ...]) -> bool:
    value = str(line or "").casefold()
    return any(str(word).casefold() in value for word in words)


def _browser_datetime_for_time(
    raw_line: str,
    match: re.Match[str],
    target_day: date,
) -> datetime:
    hour = int(match.group(1))
    minute = int(match.group(2))
    prefix = str(raw_line[max(0, match.start() - 5):match.start()]).casefold()
    if "오후" in prefix or "pm" in prefix:
        if hour < 12:
            hour += 12
    elif ("오전" in prefix or "am" in prefix) and hour == 12:
        hour = 0
    hour = max(0, min(23, hour))
    minute = max(0, min(59, minute))
    return datetime.combine(target_day, datetime.min.time()).replace(
        hour=hour,
        minute=minute,
    )


def _browser_line_times(line: str, target_day: date) -> list[datetime]:
    return [
        _browser_datetime_for_time(line, match, target_day)
        for match in _BROWSER_TIME_RE.finditer(str(line or ""))
    ]


def _browser_duration_minutes(line: str) -> int:
    for match in _BROWSER_DURATION_RE.finditer(str(line or "")):
        try:
            amount = float(match.group(1))
        except (TypeError, ValueError):
            continue
        unit = str(match.group(2) or "").casefold()
        if unit in {"분", "minute", "minutes", "min"}:
            return max(0, int(round(amount)))
        return max(0, int(round(amount * 60)))
    return 0


def _browser_date_from_text(text: str, fallback: date) -> date:
    match = _BROWSER_DATE_RE.search(str(text or ""))
    if match is None:
        return fallback
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except (TypeError, ValueError):
        return fallback


def extract_flex_employee_number(text: str) -> str:
    """Read an explicitly labelled employee number from visible Flex text."""

    for match in _BROWSER_EMPLOYEE_RE.finditer(str(text or "")):
        value = _normalize_employee_number(match.group(1))
        if value:
            return value
    return ""


def _browser_block_payload(
    form_name: str,
    source_type: str,
    start: datetime,
    end: datetime | None,
) -> dict[str, Any]:
    return {
        "formName": str(form_name or "근무"),
        "type": str(source_type or "WORK_RECORD"),
        "blockFrom": start.isoformat(),
        "blockTo": end.isoformat() if end is not None else None,
    }


def parse_flex_work_record_text(
    text: str,
    *,
    target_day: date,
    employee_number: str = "",
    now: datetime | None = None,
) -> dict[date, FlexDaySchedule]:
    """Parse the visible work-record page as a last-resort browser fallback.

    Flex can change its internal response shape without changing the visible
    work-record page.  Network JSON is preferred by ``FlexBrowserClient``;
    this conservative parser keeps the integration useful when the page only
    exposes accessible text.  It only creates a schedule when it can find
    labelled times or a clear start/end pair.
    """

    current = now if now is not None else datetime.now()
    if current.tzinfo is not None:
        current = current.astimezone().replace(tzinfo=None)
    day = _browser_date_from_text(text, target_day)
    blocks: list[dict[str, Any]] = []
    actual_start: datetime | None = None
    actual_end: datetime | None = None
    planned_start: datetime | None = None
    planned_end: datetime | None = None
    seen: set[tuple[str, str, str | None]] = set()

    def add_block(
        form_name: str,
        source_type: str,
        start: datetime | None,
        end: datetime | None,
    ) -> None:
        if start is None:
            return
        key = (
            str(form_name),
            start.isoformat(),
            end.isoformat() if end is not None else None,
        )
        if key in seen:
            return
        seen.add(key)
        blocks.append(_browser_block_payload(form_name, source_type, start, end))

    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    for line in lines:
        times = _browser_line_times(line, day)
        if not times:
            continue
        has_overtime = _browser_line_has(line, _OVERTIME_WORDS)
        has_break = _browser_line_has(line, _BREAK_WORDS)
        has_actual = _browser_line_has(line, _BROWSER_ACTUAL_WORDS)
        has_start = _browser_line_has(line, _BROWSER_START_WORDS)
        has_end = _browser_line_has(line, _BROWSER_END_WORDS)
        if len(times) >= 2:
            start, end = times[0], times[1]
            if has_overtime:
                add_block("연장 근무", "WORK_RECORD", start, end)
            elif has_break:
                add_block("휴게", "WORK_RECORD", start, end)
            elif has_actual or (has_start and has_end and "예정" not in line):
                add_block("출퇴근 기록", "WORK_CLOCK", start, end)
            else:
                add_block("기본 근무", "WORK_RECORD", start, end)
            continue

        point = times[0]
        if has_actual or (has_start and "예정" not in line) or (has_end and "예정" not in line):
            if has_end:
                actual_end = point
            elif has_start:
                actual_start = point
        elif has_start:
            planned_start = point
        elif has_end:
            planned_end = point

        if has_overtime:
            duration = _browser_duration_minutes(line)
            if duration > 0:
                add_block(
                    "연장 근무",
                    "WORK_RECORD",
                    point,
                    point + timedelta(minutes=duration),
                )

    if actual_start is not None:
        add_block("출퇴근 기록", "WORK_CLOCK", actual_start, actual_end)
    if planned_start is not None:
        add_block("기본 근무", "WORK_RECORD", planned_start, planned_end)

    if not blocks:
        all_times = [time_value for line in lines for time_value in _browser_line_times(line, day)]
        unique_times = sorted(set(all_times))
        if len(unique_times) >= 2:
            add_block("기본 근무", "WORK_RECORD", unique_times[0], unique_times[-1])

    if not blocks:
        return {}
    payload = {
        "userWorkSchedules": [
            {
                "employeeNumber": str(employee_number or "").strip(),
                "days": [{"date": day.isoformat(), "workBlocks": blocks}],
            }
        ]
    }
    return parse_flex_schedule_response(
        payload,
        employee_number=employee_number,
        now=current,
    )


def _iter_browser_json_dicts(value: Any, *, depth: int = 0):
    if depth > 8:
        return
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _iter_browser_json_dicts(child, depth=depth + 1)
    elif isinstance(value, list):
        for child in value:
            yield from _iter_browser_json_dicts(child, depth=depth + 1)


def _extract_employee_number_from_payloads(payloads: list[Any]) -> str:
    for payload in payloads:
        if not isinstance(payload, (dict, list)):
            continue
        for candidate in _iter_browser_json_dicts(payload):
            employee_number = _employee_number_from_mapping(candidate)
            if employee_number:
                return employee_number
    return ""


def _extract_work_form_names_from_payloads(payloads: list[Any]) -> dict[str, str]:
    """Build the Flex work-form id to display-name map from browser responses."""

    result: dict[str, str] = {}
    for payload in payloads:
        if not isinstance(payload, (dict, list)):
            continue
        for candidate in _iter_browser_json_dicts(payload):
            raw_forms = candidate.get("workForms")
            for work_form in _as_list(raw_forms):
                if not isinstance(work_form, dict):
                    continue
                form_id = _first_value(
                    work_form,
                    "customerWorkFormId",
                    "workFormId",
                    "formId",
                    "idHash",
                    "id",
                )
                if form_id is None:
                    continue
                display = work_form.get("display")
                form_name = _first_value(
                    work_form,
                    "formName",
                    "workFormName",
                    "name",
                    "label",
                    "title",
                )
                if form_name is None and isinstance(display, dict):
                    form_name = _first_value(display, "name", "label", "title")
                if form_name is not None:
                    result[str(form_id).strip()] = str(form_name).strip()
    return {key: value for key, value in result.items() if key and value}


def _modern_flex_schedule_payload(
    payload: dict,
    *,
    work_form_names: dict[str, str],
) -> dict | None:
    """Translate Flex's current ``dailySchedules`` envelope to our parser model."""

    raw_days = payload.get("dailySchedules")
    if not isinstance(raw_days, list):
        return None
    normalized_days: list[dict[str, Any]] = []
    for raw_day in raw_days:
        if not isinstance(raw_day, dict):
            continue
        target_day = _parse_day(_first_value(raw_day, "date", "workDate", "day"))
        if target_day is None:
            continue
        normalized_blocks: list[dict[str, Any]] = []
        normalized_leave: list[dict[str, Any]] = []
        raw_blocks = _first_value(raw_day, "timeBlocks", "blocks")
        for raw_block in _as_list(raw_blocks):
            if not isinstance(raw_block, dict):
                continue
            value = raw_block.get("value")
            if not isinstance(value, dict):
                value = raw_block
            block_kind = str(
                _first_value(raw_block, "type", "blockType", "sourceType", "workType")
                or _first_value(value, "type", "blockType", "sourceType", "workType")
                or ""
            ).strip().upper().replace("-", "_")
            if block_kind.endswith("TIME_OFF"):
                normalized_leave.append({"type": "TIME_OFF", "value": value})
                continue
            start = _first_value(
                value,
                "startTimestamp",
                "blockFrom",
                "from",
                "start",
                "startAt",
            )
            end = _first_value(
                value,
                "endTimestampExclusive",
                "blockTo",
                "to",
                "end",
                "endAt",
            )
            if _parse_datetime(start) is None:
                continue
            raw_type = block_kind
            form_id = _first_value(
                value,
                "workFormId",
                "customerWorkFormId",
                "formId",
            )
            form_name = work_form_names.get(str(form_id or "").strip(), "")
            if not form_name:
                if raw_type == "REST":
                    form_name = "휴게"
                elif raw_type in {"WORK", "WORK_RECORD", "SCHEDULE"}:
                    form_name = "근무"
                else:
                    form_name = raw_type or "근무"
            normalized_blocks.append(
                {
                    "type": "WORK_RECORD",
                    "formName": form_name,
                    "blockFrom": start,
                    "blockTo": end,
                }
            )
        day_off_types = _day_off_types(raw_day)
        if normalized_blocks or normalized_leave or day_off_types:
            normalized_days.append(
                {
                    "date": target_day.isoformat(),
                    "workBlocks": normalized_blocks,
                    "timeOffBlocks": normalized_leave,
                    "dayOffs": day_off_types,
                }
            )
    if not normalized_days:
        return None
    return {
        "userWorkSchedules": [
            {
                "employeeNumber": "",
                "days": normalized_days,
            }
        ]
    }


def _parse_browser_response_payloads(
    payloads: list[Any],
    *,
    employee_number: str,
    now: datetime,
) -> tuple[dict[date, FlexDaySchedule], str]:
    detected_employee_number = _extract_employee_number_from_payloads(payloads)
    work_form_names = _extract_work_form_names_from_payloads(payloads)
    wanted_employee_number = (
        str(employee_number or "").strip() or detected_employee_number
    )
    for payload in payloads:
        if not isinstance(payload, (dict, list)):
            continue
        candidates = list(_iter_browser_json_dicts(payload))
        if isinstance(payload, dict):
            modern_payload = _modern_flex_schedule_payload(
                payload,
                work_form_names=work_form_names,
            )
            if modern_payload is not None:
                candidates.insert(0, modern_payload)
            candidates.insert(0, payload)
        for candidate in candidates:
            try:
                parsed = parse_flex_schedule_response(
                    candidate,
                    employee_number=wanted_employee_number,
                    now=now,
                )
            except FlexScheduleError:
                continue
            if parsed:
                return (
                    parsed,
                    _employee_number_from_mapping(candidate)
                    or detected_employee_number,
                )
    return {}, detected_employee_number


def _flex_url_parts(url: str) -> SplitResult | None:
    try:
        parts = urlsplit(url)
    except (AttributeError, TypeError, ValueError):
        return None
    if parts.scheme == "https" and parts.netloc == "flex.team" and not parts.fragment:
        return parts
    return None


def _is_flex_my_work(url: str) -> bool:
    parts = _flex_url_parts(url)
    return parts is not None and parts.path.rstrip("/") == _FLEX_MY_WORK_PATH


def _is_flex_self_status(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    target_date = payload.get("targetDate")
    category = payload.get("category")
    if not isinstance(target_date, str) or not isinstance(category, str) or not category.strip():
        return False
    try:
        return date.fromisoformat(target_date).isoformat() == target_date
    except ValueError:
        return False


class _FlexWeeklyLookup:
    """Collect the own-page identity and read the exact Flex week when needed."""

    def __init__(self, now: datetime) -> None:
        self.week_start, self.week_end = flex_work_week(now)
        self.params = {
            "from": self.week_start.isoformat(),
            "to": self.week_end.isoformat(),
            "timezone": "Asia/Seoul",
        }
        self.principals: set[str] = set()
        self.captured: dict[str, FlexWeeklyWorkTotal] = {}
        self.requested = False
        self.navigation_generation = 0

    def leave_work_page(self) -> None:
        self.navigation_generation += 1
        self.principals.clear()
        self.captured.clear()

    def _parse(self, payload: Any) -> FlexWeeklyWorkTotal | None:
        if not isinstance(payload, dict) or payload.get("timezone") != self.params["timezone"]:
            return None
        values = payload.get("range")
        # This total already includes scheduled work, overtime and recognized leave.
        minutes = payload.get("totalRecognizedWorkingMinutes")
        if not isinstance(values, dict) or type(minutes) is not int or minutes < 0:
            return None

        for field, day in (("from", self.week_start), ("to", self.week_end + timedelta(days=1))):
            bound = values.get(field)
            midnight = datetime.combine(day, datetime.min.time(), tzinfo=_FLEX_TIME_ZONE)
            if type(bound) is not int or bound != int(midnight.timestamp()) * 1000:
                return None
        return FlexWeeklyWorkTotal(self.week_start, self.week_end, minutes)

    def observe(self, page, response, payload: Any) -> None:
        parts = _flex_url_parts(response.url)
        if parts is None:
            return
        self_status = _FLEX_SELF_STATUS.fullmatch(parts.path)
        summary = _FLEX_WORK_SUMMARY.fullmatch(parts.path)
        if self_status is None and summary is None:
            return
        request = response.request
        if not response.ok or request.method != "GET":
            return
        frame = request.frame
        if frame is not page.main_frame or not _is_flex_my_work(frame.url):
            return
        if self_status is not None:
            if _is_flex_self_status(payload):
                self.principals.add(self_status[1])
        elif summary is not None and parse_qs(parts.query, keep_blank_values=True) == {
            key: [value] for key, value in self.params.items()
        }:
            total = self._parse(payload)
            if total is not None:
                self.captured[summary[1]] = total

    def reuse(self) -> FlexWeeklyWorkTotal | None:
        if len(self.principals) == 1:
            return self.captured.get(next(iter(self.principals)))
        return None

    def fetch(self, page, timeout_ms: int) -> FlexWeeklyWorkTotal | None:
        if self.requested or len(self.principals) != 1 or not _is_flex_my_work(page.url):
            return None
        self.requested = True
        principal = next(iter(self.principals))
        navigation_generation = self.navigation_generation
        url = f"{_FLEX_ORIGIN}/api/v3/time-tracking/users/{principal}/work-schedules/summary/by-date-range"
        response = None
        try:
            response = page.request.get(
                url,
                params=self.params,
                headers={"Accept": "application/json"},
                max_redirects=0,
                timeout=timeout_ms,
            )
            if response.ok:
                total = self._parse(response.json())
                if navigation_generation != self.navigation_generation:
                    return None
                if total is not None:
                    self.captured[principal] = total
                return self.reuse() if _is_flex_my_work(page.url) else None
        except Exception:
            return None
        finally:
            if response is not None:
                try:
                    response.dispose()
                except Exception:
                    pass
        return None


_TARGET_CLOSED_MARKERS = (
    "has been closed",
    "target closed",
    "browser has disconnected",
    "connection closed",
)


def _is_target_closed_error(exc: BaseException) -> bool:
    """Return whether a Playwright error means the page/browser is gone."""

    if type(exc).__name__ == "TargetClosedError":
        return True
    message = str(exc or "").casefold()
    return any(marker in message for marker in _TARGET_CLOSED_MARKERS)


class FlexBrowserClient:
    """Read-only Flex client backed by a persistent Playwright session.

    Schedule reads are headless by default so a sync cannot steal focus or
    surface a browser window.  A headed client is created for ``Flex 웹 열기``
    and for the login window the app opens when the saved session expired, so
    a normal employee can complete the organisation's login/SSO flow.  The app
    never receives or stores the password, refresh token, client secret, or
    browser cookies outside the Chromium profile created for this purpose.
    """

    def __init__(
        self,
        profile_dir: str,
        *,
        timeout_ms: int = 20_000,
        login_timeout_sec: float = 180.0,
        content_timeout_sec: float | None = None,
        work_url: str = FLEX_WEB_URL,
        headless: bool = True,
        stop_event: Any = None,
    ) -> None:
        self._profile_dir = os.path.abspath(str(profile_dir or "").strip())
        self._timeout_ms = max(5_000, int(timeout_ms))
        self._login_timeout_sec = max(10.0, float(login_timeout_sec))
        default_content_timeout = max(
            15.0,
            min(self._login_timeout_sec, 90.0),
        )
        self._content_timeout_sec = max(
            5.0,
            float(
                default_content_timeout
                if content_timeout_sec is None
                else content_timeout_sec
            ),
        )
        self._work_url = str(work_url or FLEX_WEB_URL).strip() or FLEX_WEB_URL
        self._headless = bool(headless)
        self._stop_event = stop_event
        self._playwright = None
        self._context = None
        self._page = None

    def _ensure_context(self):
        if self._context is not None:
            return self._context
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:
            raise FlexBrowserError(
                "Flex 브라우저 자동화 모듈을 사용할 수 없습니다.",
                code="playwright_unavailable",
            ) from exc
        try:
            os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "0")
            os.makedirs(self._profile_dir, exist_ok=True)
            self._playwright = sync_playwright().start()
            self._context = self._playwright.chromium.launch_persistent_context(
                self._profile_dir,
                headless=self._headless,
            )
        except Exception as exc:
            self.close()
            raise FlexBrowserError(
                "Flex 로그인 브라우저를 열지 못했습니다.",
                code="browser_launch_failed",
            ) from exc
        return self._context

    def _page_is_open(self, page) -> bool:
        if page is None:
            return False
        try:
            return not bool(page.is_closed())
        except Exception:
            return True

    def has_open_page(self) -> bool:
        """Return whether a page of this browser context is still alive.

        The sync API only dispatches the browser's page/close events while a
        call is in flight, so ``is_closed()`` alone can still report a window
        the employee already closed.  A cheap ``title()`` round trip flushes
        those events and fails for a page whose window or browser is gone.
        """

        context = self._context
        if context is None:
            return False
        try:
            pages = list(getattr(context, "pages", []) or [])
        except Exception:
            return False
        for page in pages:
            if not self._page_is_open(page):
                continue
            try:
                page.title()
            except Exception as exc:
                # A navigation committing during the call (SSO redirects)
                # fails with "Execution context was destroyed" on a live page.
                # Only a flushed close event or a target-closed error means
                # the employee's window is really gone.
                if self._page_is_open(page) and not _is_target_closed_error(exc):
                    return True
                continue
            if self._page_is_open(page):
                return True
        return False

    def _get_page(self):
        context = self._ensure_context()
        if self._page_is_open(self._page):
            return self._page
        try:
            pages = list(getattr(context, "pages", []) or [])
        except Exception:
            pages = []
        for page in pages:
            if self._page_is_open(page):
                self._page = page
                break
        if not self._page_is_open(self._page):
            try:
                self._page = context.new_page()
            except Exception as exc:
                raise FlexBrowserError(
                    "Flex 브라우저 탭을 열지 못했습니다.",
                    code="page_create_failed",
                ) from exc
        try:
            self._page.set_default_timeout(self._timeout_ms)
        except Exception:
            pass
        return self._page

    def _body_text(self, page) -> str:
        try:
            return str(page.locator("body").inner_text(timeout=1000) or "")
        except Exception:
            return ""

    def _ready_schedule_content(
        self,
        page,
        payloads: list[Any],
        *,
        begin_date: date,
        end_date: date,
        employee_number: str,
        now: datetime,
    ) -> tuple[dict[date, FlexDaySchedule], str] | None:
        parsed, detected_employee_number = _parse_browser_response_payloads(
            payloads,
            employee_number=employee_number,
            now=now,
        )
        parsed = {
            target_day: schedule
            for target_day, schedule in parsed.items()
            if begin_date <= target_day <= end_date
        }
        visible_text = self._body_text(page)
        detected_employee_number = (
            detected_employee_number
            or extract_flex_employee_number(visible_text)
            or str(employee_number or "").strip()
        )
        if parsed:
            return parsed, detected_employee_number

        visible = parse_flex_work_record_text(
            visible_text,
            target_day=now.date(),
            employee_number=employee_number,
            now=now,
        )
        if visible:
            return visible, detected_employee_number
        return None

    def _wait_for_schedule_content(
        self,
        page,
        payloads: list[Any],
        *,
        begin_date: date,
        end_date: date,
        employee_number: str,
        now: datetime,
        deadline: float | None = None,
        on_wait: Callable[[], Any] | None = None,
    ) -> tuple[dict[date, FlexDaySchedule], str] | None:
        """Wait until Flex's actual schedule content is parseable.

        DOMContentLoaded only means that the SPA shell exists.  Flex loads the
        work record asynchronously, so readiness is determined by a parsed
        schedule response or parsed visible work-record text.  The deadline is
        only a fail-safe; a successful content check returns immediately.
        """

        if deadline is None:
            deadline = time.monotonic() + self._content_timeout_sec
        while True:
            if self._is_stop_requested():
                raise FlexBrowserError(
                    "Flex 브라우저 작업이 종료되었습니다.",
                    code="cancelled",
                )
            if on_wait is not None:
                on_wait()
            ready = self._ready_schedule_content(
                page,
                payloads,
                begin_date=begin_date,
                end_date=end_date,
                employee_number=employee_number,
                now=now,
            )
            if ready is not None:
                return ready
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            wait_ms = max(50, min(250, int(remaining * 1000)))
            try:
                page.wait_for_timeout(wait_ms)
            except Exception:
                time.sleep(wait_ms / 1000.0)

    def _read_weekly_work_total(
        self, page, lookup: _FlexWeeklyLookup, deadline: float, capture_deadline: float,
        *, wait: bool,
    ) -> FlexWeeklyWorkTotal | None:
        while len(lookup.principals) <= 1 and not self._is_stop_requested():
            if not _is_flex_my_work(getattr(page, "url", "")):
                return None
            captured = lookup.reuse()
            if captured is not None:
                return captured
            if lookup.requested:
                return None
            wait_until = capture_deadline if lookup.principals else deadline
            remaining = wait_until - time.monotonic()
            if remaining <= 0:
                break
            if not wait:
                return None
            try:
                page.wait_for_timeout(max(1, min(100, int(remaining * 1000))))
            except Exception:
                break

        timeout_ms = min(5000, self._timeout_ms, int((deadline - time.monotonic()) * 1000))
        if timeout_ms > 0 and not self._is_stop_requested():
            return lookup.fetch(page, timeout_ms)
        return None

    def _requires_login(self, page) -> bool:
        url = str(getattr(page, "url", "") or "").casefold()
        if "/auth/login" in url or "/login" in url or "/signin" in url:
            return True
        text = self._body_text(page).casefold()
        if "email address" in text and ("sign in" in text or "google" in text):
            return True
        if "로그인" in text and "flex" in text:
            return True
        try:
            if page.locator("input[type='password']").count() > 0:
                return True
        except Exception:
            pass
        return False

    def _wait_for_login(self, page) -> None:
        if not self._requires_login(page):
            return
        if self._headless:
            # The app decides how to recover (its login window or the
            # settings guidance), so the message only states the fact.
            raise FlexBrowserError(
                "Flex 로그인이 필요합니다.",
                code="login_required",
            )
        try:
            page.bring_to_front()
        except Exception:
            pass
        deadline = time.monotonic() + self._login_timeout_sec
        while time.monotonic() < deadline:
            if self._is_stop_requested():
                raise FlexBrowserError(
                    "Flex 브라우저 작업이 종료되었습니다.",
                    code="cancelled",
                )
            if not self._requires_login(page):
                return
            try:
                page.wait_for_timeout(500)
            except Exception:
                time.sleep(0.5)
        raise FlexBrowserError(
            "Flex 로그인 시간이 초과되었습니다. 열린 Flex 브라우저에서 로그인한 뒤 다시 시도해 주세요.",
            code="login_timeout",
        )

    def _is_stop_requested(self) -> bool:
        event = self._stop_event
        try:
            return bool(event is not None and event.is_set())
        except Exception:
            return False

    def _goto_work_page(
        self,
        page,
        *,
        wait_for_login: bool,
        activate: bool = True,
    ) -> None:
        try:
            page.goto(
                self._work_url,
                wait_until="domcontentloaded",
                timeout=self._timeout_ms,
            )
        except Exception as exc:
            raise FlexBrowserError(
                "Flex 근무 기록 페이지를 열지 못했습니다.",
                code="navigation_failed",
            ) from exc
        if wait_for_login:
            self._wait_for_login(page)
        elif activate and self._requires_login(page):
            try:
                page.bring_to_front()
            except Exception:
                pass
        try:
            page.wait_for_load_state("domcontentloaded", timeout=3000)
        except Exception:
            pass

    def open_work_record_page(self) -> None:
        page = self._get_page()
        self._goto_work_page(page, wait_for_login=False)
        try:
            page.bring_to_front()
        except Exception:
            pass

    def open_login_page(self, *, activate: bool = False) -> None:
        """Open the work record in the headed login window.

        Flex sends an expired session to its login screen and returns to the
        work record afterwards.  For a background sync the app does not bring
        the window to the front (Windows focus rules decide activation); an
        explicit request brings it forward once.
        """

        page = self._get_page()
        self._goto_work_page(page, wait_for_login=False, activate=False)
        if activate:
            try:
                page.bring_to_front()
            except Exception:
                pass

    def focus_window(self) -> None:
        """Bring the first open page of this headed browser to the front."""

        context = self._context
        if context is None:
            return
        try:
            pages = list(getattr(context, "pages", []) or [])
        except Exception:
            return
        for page in pages:
            if not self._page_is_open(page):
                continue
            try:
                page.bring_to_front()
            except Exception:
                continue
            return

    def login_in_progress(self) -> bool:
        """Return whether a page still shows a login step.

        True for a page on another host (SSO), on a login/auth route, or with
        a password field, and for a page that is navigating.  False means the
        employee finished the login somewhere other than the work record.
        """

        context = self._context
        if context is None:
            return False
        work_host = str(urlsplit(self._work_url).hostname or "").casefold()
        try:
            pages = list(getattr(context, "pages", []) or [])
        except Exception:
            return True
        for page in pages:
            if not self._page_is_open(page):
                continue
            try:
                page.title()
                parts = urlsplit(str(getattr(page, "url", "") or ""))
            except Exception:
                return True
            host = str(parts.hostname or "").casefold()
            path = str(parts.path or "/").casefold()
            if host != work_host:
                return True
            if path.startswith("/auth") or "/login" in path or "/signin" in path:
                return True
            try:
                if page.locator("input[type='password']").count() > 0:
                    return True
            except Exception:
                return True
        return False

    def login_completed(self) -> bool:
        """Return whether a page of this context shows the logged-in work record.

        The login window starts at the work record and Flex returns there
        after the login (``nextUrl``); the work record itself answers an
        unauthenticated request with a redirect to the login screen.  So a
        page counts only on the work record's exact host and path, without a
        password field.  SSO hosts, subdomains, callbacks, interstitials and
        any other Flex page leave the window to the employee, whose close
        still triggers a sync.
        """

        context = self._context
        if context is None:
            return False
        work = urlsplit(self._work_url)
        work_host = str(work.hostname or "").casefold()
        work_path = str(work.path or "/").casefold().rstrip("/") or "/"
        if not work_host:
            return False
        try:
            pages = list(getattr(context, "pages", []) or [])
        except Exception:
            return False
        for page in pages:
            if not self._page_is_open(page):
                continue
            try:
                # ``page.url`` is only refreshed while a call is in flight; the
                # round trip delivers pending navigations (the post-login
                # redirect).  A page mid-navigation is not finished yet.
                page.title()
                parts = urlsplit(str(getattr(page, "url", "") or ""))
            except Exception:
                continue
            if str(parts.hostname or "").casefold() != work_host:
                continue
            if (str(parts.path or "/").casefold().rstrip("/") or "/") != work_path:
                continue
            try:
                if page.locator("input[type='password']").count() > 0:
                    continue
            except Exception:
                continue
            return True
        return False

    def fetch_schedule_period(
        self,
        begin_date: date,
        end_date: date,
        *,
        employee_number: str = "",
        now: datetime | None = None,
        return_metadata: bool = False,
    ) -> dict[date, FlexDaySchedule] | FlexBrowserSyncResult:
        if self._is_stop_requested():
            raise FlexBrowserError("Flex 브라우저 작업이 종료되었습니다.", code="cancelled")
        if not isinstance(begin_date, date) or not isinstance(end_date, date):
            raise FlexBrowserError("Flex 조회 기간이 올바르지 않습니다.", code="invalid_period")
        if end_date < begin_date or (end_date - begin_date).days >= 31:
            raise FlexBrowserError("Flex 근무 조회 기간은 31일 이내여야 합니다.", code="invalid_period")
        current = now if now is not None else datetime.now()
        if current.tzinfo is not None:
            current = current.astimezone().replace(tzinfo=None)
        page = self._get_page()
        payloads: list[Any] = []
        weekly_lookup = _FlexWeeklyLookup(current) if return_metadata else None
        weekly_work_total = None

        def clear_weekly_navigation(frame) -> None:
            if weekly_lookup is not None and frame is page.main_frame and not _is_flex_my_work(frame.url):
                weekly_lookup.leave_work_page()

        def collect_response(response) -> None:
            try:
                navigation_generation = weekly_lookup.navigation_generation if weekly_lookup is not None else None
                resource_type = str(response.request.resource_type or "")
                url = str(response.url or "").casefold()
                if resource_type not in {"xhr", "fetch"}:
                    return
                if not (
                    any(word in url for word in _BROWSER_RESPONSE_WORDS)
                    or any(word in url for word in _BROWSER_IDENTITY_WORDS)
                ):
                    return
                try:
                    payload = response.json()
                except Exception:
                    payload = None
                if isinstance(payload, (dict, list)):
                    payloads.append(payload)
                if weekly_lookup is not None and navigation_generation == weekly_lookup.navigation_generation:
                    weekly_lookup.observe(page, response, payload)
            except Exception:
                return

        listeners = [("response", collect_response)]
        if weekly_lookup is not None:
            listeners.insert(0, ("framenavigated", clear_weekly_navigation))
        try:
            for event, callback in listeners:
                page.on(event, callback)
            self._goto_work_page(page, wait_for_login=True)
            schedule_options = {}
            if weekly_lookup is not None:
                started = time.monotonic()
                content_deadline = started + self._content_timeout_sec
                capture_deadline = min(content_deadline, started + 0.75)
                schedule_options = {
                    "deadline": content_deadline,
                    "on_wait": lambda: self._read_weekly_work_total(
                        page, weekly_lookup, content_deadline, capture_deadline, wait=False,
                    ),
                }
            ready = self._wait_for_schedule_content(
                page,
                payloads,
                begin_date=begin_date,
                end_date=end_date,
                employee_number=employee_number,
                now=current,
                **schedule_options,
            )
            if weekly_lookup is not None:
                weekly_work_total = self._read_weekly_work_total(
                    page, weekly_lookup, content_deadline, capture_deadline, wait=True,
                )
        finally:
            for event, callback in listeners:
                try:
                    page.remove_listener(event, callback)
                except Exception:
                    pass

        if ready is None:
            if weekly_work_total is not None:
                return FlexBrowserSyncResult(
                    schedules={}, weekly_work_total=weekly_work_total, daily_schedule_available=False,
                )
            raise FlexBrowserError(
                "Flex 근무 기록 화면에서 근무 정보 콘텐츠를 확인하지 못했습니다. Flex의 본인 근무 기록 페이지가 완전히 로드된 뒤 다시 시도해 주세요.",
                code="schedule_not_found",
            )
        parsed, detected_employee_number = ready
        if return_metadata:
            return FlexBrowserSyncResult(
                schedules=parsed,
                employee_number=detected_employee_number,
                weekly_work_total=weekly_work_total,
            )
        return parsed

    def close(self) -> None:
        context = self._context
        playwright_obj = self._playwright
        self._page = None
        self._context = None
        self._playwright = None
        try:
            if context is not None:
                context.close()
        except Exception:
            pass
        try:
            if playwright_obj is not None:
                playwright_obj.stop()
        except Exception:
            pass
