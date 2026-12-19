from datetime import date, datetime, timedelta
import copy
import hashlib
import json
import math
import os
import queue
import secrets
import shutil
import socket
import ssl
import tempfile
import threading
import traceback
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

from src.utils.LibConnector import LibConnector
from src.utils.runtime_lifecycle import rotate_log_file
from src.utils.secret_store import SecretStore
from src.utils.subprocess_utils import build_python_module_command, is_frozen_runtime
from src.utils.ToolTip import ToolTip
from src.apps.google_calendar_oauth import (
    GoogleCalendarError,
    GoogleCalendarErrorCode,
    GoogleCalendarSuccess,
    authorize_desktop,
    bind_calendar_role,
    clear_calendar_role,
    deserialize_envelope,
    fetch_break_calendar,
    fetch_vacation_calendar,
    list_calendar_catalog,
    load_bundled_desktop_client_config,
    revoke_refresh_token,
    serialize_envelope,
)
from src.apps.wrike_ical import (
    DEFAULT_POLL_TIMEOUT_SEC,
    CalendarError,
    CalendarErrorCode,
    CalendarSuccess,
    compile_vacation_calendar,
    decode_calendar_response,
    fetch_calendar_text,
    matching_break_events,
    parse_calendar_document,
    parse_ics,
    vacation_events_for_day,
)
from src.apps.wrike_worktime import (
    BreakInterval,
    DEFAULT_LUNCH_END_MIN,
    DEFAULT_LUNCH_START_MIN,
    RefreshableLines,
    build_lunch_interval,
    build_workday_overview,
    clock_in_candidate,
    composed_vacation_credit_minutes,
    normalize_hhmm_input,
    project_quit_at,
)
from src.apps.wrike_worktime_state import WorktimeStateStore
from src.apps.flex_worktime import (
    FLEX_BROWSER_PROFILE_DIR_NAME,
    FLEX_LOGIN_ERROR_CODES,
    FLEX_SYNC_DEFERRED_CODE,
    FLEX_SYNC_LOGIN_PENDING_CODE,
    FLEX_WEB_URL,
    FlexBrowserClient,
    FlexBrowserError,
    FlexBrowserSyncResult,
    FlexDaySchedule,
    FlexWeeklyWorkTotal,
    flex_work_week,
)
from src.apps.overtime_state import (
    OvertimeStateStore,
    net_elapsed_seconds,
    paused_total_seconds,
)
from src.apps.wrike_timelog_snapshot import (
    TimelogDay,
    TimelogSnapshotState,
    WeeklyTimelogSnapshot,
    WrikeTimelogSnapshotStore,
    apply_stale_threshold,
    error_from_last_good,
    loading_from_last_good,
    make_error_snapshot,
    make_fresh_snapshot,
    make_loading_snapshot,
    make_unconfigured_snapshot,
)
from src.apps.wrike_timelog_details import TimelogDayDetails, TimelogDetailRow
from src.apps.wrike_worktime_panel import (
    WorktimeActivityPrompt,
    WorktimeBreakReturnPrompt,
    WorktimeFlexPendingRecord,
    WorktimePanelDayRow,
    WorktimePanelLine,
    WorktimePanelManualBreak,
    WorktimePanelModel,
    WorktimeOvertimePrompt,
    WorktimeOvertimeState,
    WorktimeQuickPanel,
)
from src.apps.worktime_activity import (
    LastInputUnavailableError,
    WorktimeActivityWatcher,
)


# While a headed Flex window is open the browser worker checks it this often:
# a closed window or a finished login in the app's login window triggers an
# immediate sync instead of waiting for the next poll.
FLEX_WINDOW_WATCH_INTERVAL_SEC = 1.0
# Consecutive logged-in observations before the app closes its login window.
# One observation can be a page that redirects to the login screen a moment
# later.
FLEX_LOGIN_STABLE_PROBES = 2

WEEKLY_WORK_LIMIT_MINUTES = 52 * 60
DEFAULT_OVERTIME_NOTICE_INTERVAL_SEC = 600
DEFAULT_OVERTIME_IDLE_PAUSE_SEC = 30
MIN_OVERTIME_INTERVAL_SEC = 30
MAX_OVERTIME_INTERVAL_SEC = 120 * 60
OVERTIME_NOTICE_INTERVAL_DEFAULT_CHANGE_SETTINGS_VERSION = 11
# Who asked for a Flex sync.  It decides whether the result is announced and
# whether a login expiry opens the login window.
FLEX_SYNC_SOURCE_PERIODIC = "periodic"
FLEX_SYNC_SOURCE_MANUAL = "manual"
FLEX_SYNC_SOURCE_AFTER_LOGIN = "after_login"
FLEX_SYNC_SOURCE_WINDOW_CLOSED = "window_closed"
FLEX_SYNC_ANNOUNCED_SOURCES = frozenset(
    {FLEX_SYNC_SOURCE_MANUAL, FLEX_SYNC_SOURCE_AFTER_LOGIN}
)
FLEX_SYNC_DEFERRED_CODES = frozenset(
    {FLEX_SYNC_DEFERRED_CODE, FLEX_SYNC_LOGIN_PENDING_CODE}
)

# The automatic worktime panel closes itself after the tooltip duration, so a
# break-return question that was not answered must not depend on that single
# display. It is shown again on later input, but not more often than this.
BREAK_RETURN_RESURFACE_SECONDS = 120
# The input watcher and a hotkey answer the same key chord. The first manual
# open that arrives this soon after the question was raised keeps the panel
# instead of toggling it away; later opens toggle as usual.
BREAK_RETURN_HOTKEY_GRACE_SECONDS = 1.5
# The monitor reads the authoritative timelogs on every tick. A result that did
# not change is written to wrike.log again only after this long, so the line
# does not push the break-return trail out of the rotated log. A changed result
# and the first result after a failed refresh are written at once.
AUTHORITATIVE_TIMELOG_LOG_REPEAT_SECONDS = 300


VACATION_EXPECTED_CALENDAR_NAME = "김종인-ePapyrus"
VACATION_ERROR_FETCH_FAILED = "calendar_fetch_failed"
VACATION_ERROR_NAME_MISMATCH = "calendar_name_mismatch"
VACATION_ERROR_SECRET_UNAVAILABLE = "secret_unavailable"
VACATION_CALENDAR_PROVIDERS = frozenset({"private_ical", "google_oauth"})
VACATION_STATES = frozenset(
    {
        "unconfigured",
        "authorizing",
        "disconnecting",
        "loading",
        "fresh",
        "stale",
        "error",
    }
)
VACATION_STATUS_ERROR_CODES = frozenset(
    {
        *(code.value for code in CalendarErrorCode),
        *(code.value for code in GoogleCalendarErrorCode),
        VACATION_ERROR_FETCH_FAILED,
        VACATION_ERROR_NAME_MISMATCH,
        VACATION_ERROR_SECRET_UNAVAILABLE,
    }
)


class _VacationRedirectRejected(Exception):
    """Target-free marker for a rejected private-calendar redirect."""


class _VacationAuthenticationRequired(Exception):
    """Target-free marker for a redirect to an interactive login surface."""


# A rotation renames files, so threads that write wrike.log take turns.
_WRIKE_LOG_LOCK = threading.Lock()


class Wrike:
    def __init__(self) -> None:
        self.__lib = LibConnector()
        self.__form_url = 'https://www.wrike.com/workspace.htm?acc=469516#/forms?formid=2239448'
        self.__clipboard_timeout_sec = 0.7
        self.__clipboard_copy_retry = 6
        self.__form_nav_timeout_ms = 20000
        self.__form_title_timeout_ms = 7000
        self.__form_settle_timeout_ms = 1200
        self.__form_title_locator_wait_ms = 800
        self.__is_running = False
        self.__open_tab_running = False
        self.__time_log_running = False
        self.__form_playwright = None
        self.__form_context = None
        self.__form_page = None
        self.__form_browser_queue = queue.Queue()
        self.__form_browser_worker_thread = None
        self.__form_browser_worker_lock = threading.Lock()
        self.__form_browser_prewarm_requested = False
        self.__time_log_root_url = (
            'https://www.wrike.com/workspace.htm?acc=469516'
            '#/folder/1593118419/tableV2?showInfo=0&spaceId=1590111212&viewId=336617617'
        )
        self.__time_log_year_prefix = 'CS: '
        self.__time_log_month_prefix = 'CS: Kanban-'
        self.__time_log_month_names = [
            "January",
            "February",
            "March",
            "April",
            "May",
            "June",
            "July",
            "August",
            "September",
            "October",
            "November",
            "December",
        ]
        self.__time_log_view_label = 'Timelog'
        self.__time_log_default_daily_minutes = 8 * 60
        self.__time_log_login_timeout_sec = 180.0
        self.__time_log_nav_timeout_ms = 20000
        self.__wrike_api_base = "https://www.wrike.com/api/v4"
        self.__wrike_api_token_env = "WRIKE_ACCESS_TOKEN"
        self.__wrike_api_timeout_sec = 15.0
        self.__wrike_api_page_size = 100
        self.__wrike_api_max_pages = 10
        self.__wrike_api_token_session = ""
        self.__wrike_api_last_error_code = 0
        self.__wrike_api_contact_id = ""
        self.__wrike_api_contact_name = ""
        self.__wrike_api_contact_token = ""
        self.__daily_target_minutes = int(self.__time_log_default_daily_minutes)
        self.__tooltip_duration_ms = 6000
        self.__monitor_enabled = True
        self.__monitor_interval_sec = 5.0
        self.__monitor_after_id = None
        self.__monitor_running = False
        self.__monitor_last_total_minutes = None
        self.__monitor_weekdays = [0, 1, 2, 3, 4]
        self.__monitor_folder_path: list[dict] = []
        self.__folder_cache: dict[str, list[dict]] = {}
        self.__root = None
        self.__ui_queue = queue.SimpleQueue()
        self.__ui_pump_started = False
        self.__ui_after_id = None
        self.__background_active = False
        self.__lifecycle_generation = 0
        self.__automatic_ui_generation = 0
        self.__active_tooltip = None
        self.__active_tooltip_automatic = False
        self.__worktime_panel = None
        self.__worktime_panel_root = None
        self.__activity_watcher = None
        self.__activity_prompt_surfaced_day = ""
        self.__overtime_prompt_surfaced_day = ""
        self.__activity_prompt_save_detected_at = None
        self.__activity_prompt_save_retry_not_before = None
        self.__activity_prompt_save_last_failure_key = None
        # Latest input observed by the activity watcher, and the first
        # unanswered return from an idle manual break:
        # {"started_at": <break start>, "detected_at": <return time>,
        #  "surfaced_at": <last display attempt or None>}.
        # ``surfaced_at`` paces the repeated display of an unanswered question
        # (BREAK_RETURN_RESURFACE_SECONDS).
        self.__last_worktime_activity_at = None
        self.__break_return_prompt = None
        # Input time at which the question last brought up a hidden panel; the
        # first manual open right after it keeps the panel
        # (BREAK_RETURN_HOTKEY_GRACE_SECONDS). That open and the end of the
        # question both drop it.
        self.__break_return_raised_at = None
        # Why the latest automatic panel request did or did not show a panel.
        self.__last_panel_surface_reason = ""
        # Lifecycle generation whose dropped activity callbacks were already
        # noted in the log, so a dead watcher is visible without log spam.
        self.__stale_activity_logged_generation = None
        # v10 replaces the unusable administrator-only Open API credential
        # flow with an interactive employee browser session. v11 changes the
        # default overtime reminder cadence to ten minutes.
        self.__settings_version = 11
        self.__playwright_checked = False
        self.__playwright_ready = False
        self.__time_log_weekday_labels = ['월', '화', '수', '목', '금', '토', '일']
        base_dir = self.__lib.os.getenv("APPDATA")
        if not base_dir:
            base_dir = self.__lib.os.getenv("LOCALAPPDATA")
        if not base_dir:
            base_dir = self.__lib.os.path.expanduser("~")
        self.__time_log_config_dir = self.__lib.os.path.join(base_dir, "windows-supporter")
        self.__time_log_log_path = self.__lib.os.path.join(self.__time_log_config_dir, "wrike.log")
        self.__time_log_token_path = self.__lib.os.path.join(self.__time_log_config_dir, "wrike_token.txt")
        self.__settings_path = self.__lib.os.path.join(self.__time_log_config_dir, "wrike_settings.json")
        self.__timelog_cache_path = self.__lib.os.path.join(
            self.__time_log_config_dir,
            "wrike_timelog_cache.json",
        )
        self.__timelog_snapshot_store = WrikeTimelogSnapshotStore(
            self.__timelog_cache_path
        )
        self.__timelog_snapshot_lock = threading.RLock()
        self.__timelog_refresh_generation = 0
        self.__timelog_refresh_running = False
        self.__timelog_refresh_running_generation = None
        self.__timelog_last_refresh_requested_at = None
        # (line, time written) of the latest "authoritative contact timelogs"
        # line: the same line is not repeated on every refresh
        # (AUTHORITATIVE_TIMELOG_LOG_REPEAT_SECONDS).
        self.__authoritative_timelog_logged = None
        self.__timelog_snapshot = make_unconfigured_snapshot(generation=0)
        self.__timelog_last_good = None
        # Comments and task titles are session-only details.  The persisted
        # snapshot remains a daily aggregate by design.
        self.__timelog_day_details: tuple[TimelogDayDetails, ...] = ()
        self.__timelog_day_details_generation = 0
        self.__timelog_title_cache: dict[str, tuple[str, str, datetime]] = {}
        self.__timelog_title_lookup_sequence = 0
        self.__timelog_title_lookup_inflight: dict[str, int] = {}
        self.__secret_store = SecretStore("windows-supporter:wrike-api-token")
        self.__vacation_secret_store = SecretStore("windows-supporter:vacation-ical-url")
        self.__google_calendar_oauth_secret_store = SecretStore(
            "windows-supporter:google-calendar-oauth"
        )
        self.__wrike_api_token_secret_scope = "windows-supporter:wrike-api-token"
        self.__lunch_break_enabled = True
        self.__lunch_start_min = int(DEFAULT_LUNCH_START_MIN)
        self.__lunch_end_min = int(DEFAULT_LUNCH_END_MIN)
        self.__ical_url_protected = ""
        self.__ical_url_session = ""
        self.__ical_keywords = ["헬스", "운동", "gym", "fitness", "pt"]
        self.__ical_poll_interval_sec = 900.0
        self.__ical_after_id = None
        self.__ical_fetch_running = False
        self.__ical_last_success_ts = None
        self.__ical_last_error = ""
        self.__ical_events_for_date = ""
        self.__ical_parsed_events: list[dict] = []
        self.__ical_matched: list[dict] = []
        self.__vacation_calendar_provider = "private_ical"
        self.__vacation_ical_url_protected = ""
        self.__vacation_ical_url_session = ""
        self.__google_calendar_oauth_protected = ""
        self.__google_calendar_oauth_session = ""
        self.__google_calendar_oauth_week_start = ""
        self.__google_calendar_oauth_cancel_event = None
        self.__google_calendar_oauth_delete_pending = False
        self.__google_calendar_catalog: dict[str, object] = {}
        self.__google_calendar_catalog_error = ""
        self.__google_calendar_catalog_loading = False
        self.__google_calendar_catalog_owner = None
        self.__google_calendar_disconnect_owner = None
        self.__vacation_ical_poll_interval_sec = 900.0
        self.__vacation_ical_after_id = None
        self.__vacation_ical_fetch_owner = None
        self.__vacation_ical_last_success_ts = None
        self.__vacation_ical_last_error = ""
        self.__vacation_ical_state = "unconfigured"
        self.__vacation_ical_observed_calendar_name = ""
        self.__vacation_ical_generation = 0
        self.__vacation_ical_lock = threading.RLock()
        self.__vacation_ical_calendar: dict = {}
        self.__vacation_ical_events_for_date = ""
        self.__vacation_ical_day_result: dict = {}
        self.__vacation_ical_week_cache_calendar = None
        self.__vacation_ical_week_cache: dict[str, dict] = {}
        self.__flex_enabled = False
        self.__flex_employee_number = ""
        self.__flex_detected_employee_number = ""
        self.__flex_poll_interval_sec = 300.0
        self.__overtime_notice_interval_sec = DEFAULT_OVERTIME_NOTICE_INTERVAL_SEC
        self.__overtime_idle_pause_enabled = True
        self.__overtime_idle_pause_sec = DEFAULT_OVERTIME_IDLE_PAUSE_SEC
        self.__flex_browser_profile_dir = self.__lib.os.path.join(
            self.__time_log_config_dir,
            FLEX_BROWSER_PROFILE_DIR_NAME,
        )
        self.__flex_browser_queue = queue.Queue()
        self.__flex_browser_worker_thread = None
        self.__flex_browser_worker_lock = threading.Lock()
        self.__flex_browser_stop_event = threading.Event()
        self.__flex_after_id = None
        self.__flex_sync_generation = 0
        self.__flex_sync_running = False
        self.__flex_last_success_ts = None
        self.__flex_last_error = ""
        self.__flex_last_error_code = ""
        self.__flex_state = "unconfigured"
        # (state, error, error_code) before the in-flight sync switched the
        # state to "loading"; used to log each failure/recovery only once.
        self.__flex_status_before_sync = ("unconfigured", "", "")
        # Set when a login expiry opened (or asked to open) the login window;
        # cleared by the next successful sync.  One window per expiry.
        self.__flex_login_notice_shown = False
        # The deferral code already logged in the current deferral streak.
        self.__flex_sync_deferral_logged = ""
        # True between the worker's "opened" event for a login (its own login
        # window or an already open Flex window) and the event that ends it
        # ("closed", "logged_in", "replaced", "open_failed") or a successful
        # sync.
        self.__flex_login_window_open = False
        self.__flex_login_window_automatic = False
        self.__flex_login_window_automatic_generation = None
        # A sync requested by a window event while another sync was running;
        # it runs as soon as that one finishes.
        self.__flex_resync_pending = ""
        self.__flex_resync_pending_automatic_generation = None
        self.__flex_schedule_lock = threading.RLock()
        self.__flex_schedule_by_date: dict = {}
        self.__flex_weekly_work_total: FlexWeeklyWorkTotal | None = None
        self.__flex_weekly_synced_at: datetime | None = None
        self.__overtime_notice_after_id = None
        self.__overtime_notice_generation = 0
        self.__worktime_state_path = self.__lib.os.path.join(
            self.__time_log_config_dir,
            "wrike_worktime_state.json",
        )
        self.__overtime_state_path = self.__lib.os.path.join(
            self.__time_log_config_dir,
            "wrike_overtime_state.json",
        )

        self.__re_brackets = self.__lib.re.compile(r'\[([^\]]*)\]')
        self.__re_internal = self.__lib.re.compile(r'^없음\s*\((.+?)\)\s*$')
        self.__re_time_h = self.__lib.re.compile(r'(\d+(?:\.\d+)?)\s*h')
        self.__re_time_m = self.__lib.re.compile(r'(\d+(?:\.\d+)?)\s*m')
        self.__re_time_hhmm = self.__lib.re.compile(r'^\s*(\d+)\s*:\s*(\d{1,2})\s*$')
        self.__re_time_number = self.__lib.re.compile(r'^\s*\d+(?:\.\d+)?\s*$')
        self.__re_weekday_en = self.__lib.re.compile(r'\b(mon|tue|wed|thu|fri|sat|sun)\b', self.__lib.re.I)
        self.__re_date_num = self.__lib.re.compile(r'\b(\d{1,2})[./-](\d{1,2})\b')
        self.__load_settings()
        try:
            store_default_target = max(0, min(1440, int(self.__daily_target_minutes)))
        except Exception:
            store_default_target = int(self.__time_log_default_daily_minutes)
        self.__worktime_state_store = WorktimeStateStore(
            self.__worktime_state_path,
            default_target_minutes=store_default_target,
            now_provider=self.__lib.datetime.now,
        )
        self.__overtime_state_store = OvertimeStateStore(
            self.__overtime_state_path,
            now_provider=self.__lib.datetime.now,
        )
        configured_token = str(self.__wrike_api_token_session or "").strip()
        expected_cache_fingerprint = self.__timelog_token_fingerprint(
            configured_token
        )
        try:
            cached_snapshot = (
                self.__timelog_snapshot_store.load(
                    expected_account_fingerprint=expected_cache_fingerprint,
                    generation=int(self.__timelog_refresh_generation),
                )
                if expected_cache_fingerprint
                else None
            )
        except Exception as exc:
            cached_snapshot = None
            self.__log_exception("timelog cache load failed", exc)
        if cached_snapshot is not None:
            try:
                cached_snapshot = apply_stale_threshold(
                    cached_snapshot,
                    now=self.__lib.datetime.now(),
                    stale_after=timedelta(0),
                )
                self.__timelog_snapshot = cached_snapshot
                self.__timelog_last_good = cached_snapshot
            except Exception as exc:
                self.__log_exception("timelog cache classify failed", exc)
        elif str(self.__wrike_api_token_session or "").strip():
            self.__timelog_snapshot = make_loading_snapshot(
                generation=int(self.__timelog_refresh_generation)
            )
        return

    def is_wrike_active(self) -> bool:
        wrike_windows = [win for win in self.__lib.gw.getWindowsWithTitle('Wrike') if win.isActive]
        return bool(wrike_windows)

    def __show_tooltip(
        self,
        root,
        text: str,
        lines: list[tuple[str, str | None]] | None = None,
        duration_ms: int | None = None,
        *,
        automatic: bool = False,
        automatic_generation: int | None = None,
    ) -> None:
        if automatic and not self.__automatic_ui_allowed(automatic_generation):
            return
        duration = int(duration_ms) if duration_ms is not None else int(self.__tooltip_duration_ms)
        if duration < 1200:
            duration = 1200
        try:
            current = self.__active_tooltip
        except Exception:
            current = None
        if current is not None:
            try:
                current.hide_tooltip()
            except Exception:
                pass
        tooltip = ToolTip(
            root,
            text,
            bind_events=False,
            auto_hide_ms=duration,
            keep_on_hover=True,
            lines=lines,
        )
        self.__active_tooltip = tooltip
        self.__active_tooltip_automatic = bool(automatic)
        tooltip.show_tooltip()
        return

    def __safe_clipboard_paste(self) -> str:
        try:
            value = self.__lib.pyperclip.paste()
        except Exception:
            return ''
        if value is None:
            return ''
        return str(value)

    def __safe_clipboard_copy(self, text: str) -> bool:
        if text is None:
            return False
        value = str(text)
        for _ in range(self.__clipboard_copy_retry):
            try:
                self.__lib.pyperclip.copy(value)
                return True
            except Exception:
                self.__lib.time.sleep(0.02)
        return False

    def __wait_for_clipboard_update(self, before: str) -> str:
        deadline = self.__lib.time.monotonic() + self.__clipboard_timeout_sec
        while self.__lib.time.monotonic() < deadline:
            current = self.__safe_clipboard_paste()
            if current and current != before:
                return current
            self.__lib.time.sleep(0.02)
        return ''

    def __format_bracket_tokens(self, tokens: list[str]) -> str:
        formatted = ' '.join(('[]' if not t else f'[{t}]') for t in tokens)
        if formatted.endswith('[]'):
            return formatted + ' - '
        return formatted

    def __strip_leading_title_separator(self, text: str) -> str:
        value = str(text or '').strip()
        while value.startswith('-'):
            value = value[1:].strip()
        return value

    def transform_text(self, clipboard_content: str) -> str | None:
        if clipboard_content is None:
            return None

        text = str(clipboard_content).strip()
        if not text:
            return None

        text = ' '.join(text.split())

        bracket_matches = list(self.__re_brackets.finditer(text))
        if bracket_matches:
            tokens = [m.group(1).strip() for m in bracket_matches]
            remainder = text[bracket_matches[-1].end():].strip()
            if remainder:
                remainder = self.__strip_leading_title_separator(remainder)
            if remainder:
                tokens.append(remainder)
            while tokens and tokens[-1] == '':
                tokens.pop()
            tokens.append('')
            return self.__format_bracket_tokens(tokens)

        raw_parts = [p.strip() for p in text.split(' - ')]
        parts = [p for p in raw_parts if p]
        if not parts:
            return None

        payload = parts[2:] if len(parts) >= 4 else parts
        if not payload:
            return None

        company = payload[0]
        internal_match = self.__re_internal.match(company)
        if internal_match:
            company = internal_match.group(1).strip()

        if len(payload) == 1:
            return self.__format_bracket_tokens([company, ''])

        if len(payload) == 2:
            return self.__format_bracket_tokens([company, payload[1], ''])

        project = payload[1]
        description = ' - '.join(payload[2:])
        if project == description:
            return self.__format_bracket_tokens([company, project, ''])
        return self.__format_bracket_tokens([company, project, description, ''])

    def action(self, root) -> None:
        if self.__is_running:
            return

        self.__is_running = True
        try:
            threading.Thread(target=lambda: self.__action_worker(root), daemon=True).start()
        except Exception:
            self.__is_running = False
        return

    def __action_worker(self, root) -> None:
        def show_message(message: str) -> None:
            self.__ui_safe(root, lambda: self.__show_tooltip(root, message))

        try:
            self.__lib.pyautogui.click()
            self.__lib.time.sleep(0.02)
            self.__lib.pyautogui.hotkey('ctrl', 'a')
            self.__lib.time.sleep(0.02)
            before_clipboard = self.__safe_clipboard_paste()
            self.__lib.pyautogui.hotkey('ctrl', 'c')

            copied_text = self.__wait_for_clipboard_update(before_clipboard)
            if not copied_text:
                copied_text = self.__safe_clipboard_paste()

            if not copied_text:
                show_message("클립보드 복사 실패: 텍스트를 선택한 뒤 다시 시도하세요")
                return

            transformed_text = self.transform_text(copied_text)
            if not transformed_text:
                show_message("치환 실패: 텍스트 형식을 확인하세요")
                return

            error = self.__fill_wrike_form_on_browser_worker(root, transformed_text)
            if error:
                show_message(error)
                return
            show_message("Wrike Form 입력 완료")
            return
        finally:
            self.__is_running = False

    def run_action_async(self, root) -> None:
        self.action(root)
        return

    def open_in_separate_tab(self, root) -> None:
        if self.__open_tab_running:
            return
        self.__open_tab_running = True
        try:
            threading.Thread(target=lambda: self.__open_in_separate_tab_worker(root), daemon=True).start()
        except Exception:
            self.__open_tab_running = False
            return
        return

    def open_in_separate_tab_async(self, root) -> None:
        self.open_in_separate_tab(root)
        return

    def __open_in_separate_tab_worker(self, root) -> None:
        try:
            self.__lib.pyautogui.rightClick()
            self.__lib.pyautogui.moveRel(-20, 0, duration=0.1)
            self.__lib.pyautogui.hotkey('o')
            self.__lib.pyautogui.hotkey('enter')
        finally:
            self.__open_tab_running = False

        def show_done() -> None:
            tooltip = ToolTip(root, f"새로운 탭에서 열림", bind_events=False)
            tooltip.show_tooltip()
            root.after(1500, tooltip.hide_tooltip)

        self.__ui_safe(root, show_done)
        return

    def show_weekly_timelog_summary(self, root) -> None:
        if root is None:
            return
        if not self.__monitor_enabled:
            # The worktime window belongs to the feature that is switched off:
            # a direct request neither opens it nor reads Wrike, and it gets no
            # answer on screen either. Re-enabling restores it.
            return
        if self.__root is None:
            self.attach(root)
        panel = self.__ensure_worktime_panel(root)
        if panel is None:
            return
        if self.__break_return_panel_just_raised(panel):
            # The grace belongs to the one open that answers the chord which
            # raised the question; the next open is a plain toggle.
            self.__break_return_raised_at = None
        else:
            panel.toggle(activate=False)
        if panel.is_visible():
            pending = self.__break_return_prompt
            if isinstance(pending, dict):
                # Opened by hand: the question was in front of the user.
                pending["surfaced_at"] = self.__lib.datetime.now()
            self.__request_timelog_snapshot_refresh(force=True)
        return

    def __compose_live_worktime_rows(self) -> list[tuple[str, str | None]]:
        rows = self.__build_overview_rows([], int(self.__daily_target_minutes))
        if len(rows) != 5:
            raise ValueError("live worktime overview must contain exactly five rows")
        weekly = self.__weekly_limit_line(self.__lib.datetime.now())
        rows.append((weekly.text, weekly.color))
        return rows

    def __build_live_worktime_lines(self) -> RefreshableLines:
        rows = self.__compose_live_worktime_rows()
        return RefreshableLines(rows, self.__compose_live_worktime_rows)

    def __show_live_worktime_summary(self, root) -> None:
        self.__show_tooltip(
            root,
            "근무시간 (실시간)",
            lines=self.__build_live_worktime_lines(),
        )
        return

    def __automatic_ui_allowed(self, generation: int | None = None) -> bool:
        return bool(
            self.__root is not None
            and self.__background_active
            and self.__monitor_enabled
            and (
                generation is None
                or generation == self.__automatic_ui_generation
            )
        )

    def __stop_automatic_ui(self) -> None:
        # Invalidate work queued before disable, including an off/on cycle.
        # Read-only calendar/Flex/timelog work retains its own lifecycle.
        previous_generation = self.__automatic_ui_generation
        self.__automatic_ui_generation += 1
        self.__cancel_monitor_after()
        self.__monitor_running = False
        self.__cancel_overtime_notice_timer()
        self.__activity_prompt_surfaced_day = ""
        self.__overtime_prompt_surfaced_day = ""
        self.__clear_activity_prompt_save_retry()
        self.__last_worktime_activity_at = None
        self.__clear_break_return_prompt("automatic UI stopped")
        watcher = self.__activity_watcher
        self.__activity_watcher = None
        if watcher is not None:
            try:
                watcher.stop()
            except Exception:
                pass
        panel = self.__worktime_panel
        if panel is not None:
            try:
                panel.hide()
            except Exception:
                pass
        if self.__active_tooltip_automatic:
            tooltip = self.__active_tooltip
            self.__active_tooltip = None
            self.__active_tooltip_automatic = False
            if tooltip is not None:
                try:
                    tooltip.hide_tooltip()
                except Exception:
                    pass
        self.__close_flex_login_window(
            automatic_only=True, automatic_generation=previous_generation,
        )
        with self.__flex_schedule_lock:
            self.__flex_login_notice_shown = False

    def __apply_monitor_enabled_lifecycle(self, previous_enabled: bool) -> None:
        if bool(previous_enabled) == bool(self.__monitor_enabled):
            return
        if not self.__monitor_enabled:
            self.__stop_automatic_ui()
            return
        self.__automatic_ui_generation += 1
        self.__start_activity_watcher()
        state = self.__overtime_active_state()
        if isinstance(state, dict) and state.get("status") == "active" and not state.get("paused_at"):
            self.__start_overtime_notice_timer(show_now=False)

    def __ui_safe(self, root, fn) -> bool:
        _ = root
        if fn is None:
            return False
        try:
            self.__ui_queue.put(fn)
            return True
        except Exception:
            return False

    def __start_ui_pump(self, root) -> None:
        if root is None or self.__ui_pump_started:
            return
        self.__ui_pump_started = True
        try:
            self.__ui_after_id = root.after(30, self.__drain_ui_queue)
        except Exception:
            self.__ui_after_id = None
            self.__ui_pump_started = False
        return

    def __drain_ui_queue(self) -> None:
        self.__ui_after_id = None
        root = self.__root
        processed = 0
        while processed < 16:
            try:
                fn = self.__ui_queue.get_nowait()
            except queue.Empty:
                break
            except Exception:
                break
            try:
                fn()
            except Exception:
                pass
            processed += 1
        if root is None:
            self.__ui_pump_started = False
            return
        try:
            self.__ui_after_id = root.after(
                1 if processed >= 16 else 30,
                self.__drain_ui_queue,
            )
        except Exception:
            self.__ui_after_id = None
            self.__ui_pump_started = False
        return

    def __open_settings_tab(self) -> None:
        root = self.__root
        if root is None:
            return
        try:
            ui = getattr(root, "_ws_main_ui", None)
        except Exception:
            ui = None
        if ui is None:
            return
        try:
            ui.show("wrike")
        except Exception:
            return
        return

    def attach(self, root) -> None:
        if root is None:
            return
        self.__root = root
        self.__start_ui_pump(root)
        self.start_background()
        self.__prewarm_wrike_form_browser_async()
        return

    def start_background(self) -> None:
        root = self.__root
        if root is None:
            return
        if not self.__background_active:
            self.__background_active = True
            self.__lifecycle_generation += 1
            self.__automatic_ui_generation += 1
        self.__restart_monitor()
        self.__start_ical_polling()
        self.__start_vacation_ical_polling()
        self.__start_flex_polling()
        self.__start_activity_watcher()
        return

    def __start_activity_watcher(self) -> None:
        root = self.__root
        if root is None or not self.__automatic_ui_allowed():
            return
        watcher = self.__activity_watcher
        if watcher is None:
            generation = self.__automatic_ui_generation

            def on_activity(detected_at) -> None:
                if self.__automatic_ui_allowed(generation):
                    self.__on_worktime_activity(detected_at)
                else:
                    self.__note_dropped_activity(generation)

            def on_idle(detected_at) -> None:
                if self.__automatic_ui_allowed(generation):
                    self.__on_overtime_idle_input(detected_at)

            try:
                watcher = WorktimeActivityWatcher(
                    root,
                    on_activity,
                    now_provider=self.__lib.datetime.now,
                    idle_callback=on_idle,
                    idle_threshold_seconds=self.__overtime_idle_threshold_seconds,
                )
            except (LastInputUnavailableError, OSError, ValueError) as exc:
                self.__log_exception("activity watcher unavailable", exc)
                return
            except Exception as exc:
                self.__log_exception("activity watcher creation failed", exc)
                return
            self.__activity_watcher = watcher
            self.__log(f"activity watcher created: generation={generation}")
        try:
            watcher.start()
        except Exception as exc:
            self.__log_exception("activity watcher start failed", exc)
            return
        if getattr(watcher, "is_running", True) is False:
            # start() swallows a polling schedule that Tk refused.
            self.__log(
                "activity watcher start failed: not running after start, "
                f"generation={self.__automatic_ui_generation}"
            )
        if self.__last_worktime_activity_at is None:
            # Measure an absence from the moment input could first be
            # observed. A manual break still running at start (e.g. left on
            # over a shutdown) counts from its start, so the first input after
            # login asks; an app restart during a present break may ask once.
            now = self.__lib.datetime.now()
            started_at = self.__active_manual_break_started_at(now)
            self.__last_worktime_activity_at = (
                started_at if started_at is not None and started_at <= now else now
            )
        return

    def __note_dropped_activity(self, generation) -> None:
        # A callback of an outdated lifecycle is dropped without effect. Say so
        # once per generation, so a watcher that stopped reacting is visible.
        if self.__stale_activity_logged_generation == generation:
            return
        self.__stale_activity_logged_generation = generation
        self.__log(
            "activity callback dropped: "
            f"callback_generation={generation} "
            f"current_generation={self.__automatic_ui_generation} "
            f"background_active={self.__background_active} "
            f"monitor_enabled={self.__monitor_enabled}"
        )

    # ------------------------------------------------------------------
    # Flex browser session (read-only schedule synchronization)
    # ------------------------------------------------------------------

    def __flex_configured(self) -> bool:
        return bool(self.__flex_enabled)

    def __ensure_flex_browser_worker_started(self) -> bool:
        with self.__flex_browser_worker_lock:
            thread = self.__flex_browser_worker_thread
            if thread is not None and thread.is_alive():
                return True
            self.__flex_browser_stop_event.clear()
            self.__flex_browser_queue = queue.Queue()
            try:
                thread = threading.Thread(
                    target=self.__flex_browser_worker_loop,
                    daemon=True,
                )
                self.__flex_browser_worker_thread = thread
                thread.start()
                return True
            except Exception as exc:
                self.__flex_browser_worker_thread = None
                self.__log_exception("flex browser worker start failed", exc)
                return False

    def __flex_browser_worker_loop(self) -> None:
        client = None
        client_headless = None
        # What the open headed window is watched for: ``"window"`` is a window
        # the employee opened (report when it closes); ``"login"`` is the
        # app's login window (also report when the login finished).
        watch_mode = None
        watch_source = ""
        watch_automatic_generation = None
        login_stable = 0
        while True:
            watching = (
                client is not None
                and client_headless is False
                and watch_mode is not None
            )
            try:
                if watching:
                    item = self.__flex_browser_queue.get(
                        timeout=max(0.01, float(FLEX_WINDOW_WATCH_INTERVAL_SEC))
                    )
                else:
                    item = self.__flex_browser_queue.get()
            except queue.Empty:
                outcome, login_stable = self.__watch_flex_window(
                    client,
                    watch_mode,
                    login_stable,
                )
                if outcome:
                    finished_mode = watch_mode
                    try:
                        client.close()
                    except Exception:
                        pass
                    client = None
                    client_headless = None
                    watch_mode = None
                    login_stable = 0
                    self.__notify_flex_window_event(
                        outcome, finished_mode,
                        {"source": watch_source, "automatic_generation": watch_automatic_generation},
                    )
                continue
            except Exception:
                return
            kind, payload, response_queue = item
            if kind == "close":
                if client is not None:
                    try:
                        client.close()
                    except Exception:
                        pass
                client = None
                client_headless = None
                try:
                    response_queue.put((True, None))
                except Exception:
                    pass
                return
            if kind == "close_login":
                # Background stopped or Flex disabled: nothing will sync after
                # the login, so the app's own login window goes away.  An
                # employee window stays.
                closed = False
                if (
                    client is not None
                    and client_headless is False
                    and watch_mode == "login"
                    and (
                        not isinstance(payload, dict)
                        or not payload.get("automatic_only")
                        or watch_source != FLEX_SYNC_SOURCE_MANUAL
                    )
                    and (
                        not isinstance(payload, dict)
                        or payload.get("automatic_generation") is None
                        or payload.get("automatic_generation") == watch_automatic_generation
                    )
                ):
                    try:
                        client.close()
                    except Exception:
                        pass
                    client = None
                    client_headless = None
                    watch_mode = None
                    login_stable = 0
                    closed = True
                try:
                    response_queue.put((True, closed))
                except Exception:
                    pass
                continue
            sync_job = kind == "sync"
            login_job = kind == "login"
            login_source = ""
            login_activate = False
            login_automatic_generation = None
            if login_job and isinstance(payload, dict):
                login_source = str(payload.get("source") or "")
                login_activate = bool(payload.get("activate"))
                login_automatic_generation = payload.get("automatic_generation")
                if login_activate:
                    login_source = FLEX_SYNC_SOURCE_MANUAL
            if (
                login_job and login_source != FLEX_SYNC_SOURCE_MANUAL
                and not self.__automatic_ui_allowed(login_automatic_generation)
            ):
                response_queue.put((False, ("자동 Wrike UI가 꺼져 있습니다.", "automatic_ui_disabled")))
                continue
            # A sync is always a background read.  Headed browsers are only
            # the employee's ``open`` window and the app's ``login`` window.
            desired_headless = bool(sync_job)
            deferred = False
            background_sync = sync_job and self.__flex_sync_payload_is_background(
                payload
            )
            try:
                defer_sync = False
                if sync_job and client is not None and client_headless is False:
                    if background_sync:
                        defer_sync = client.has_open_page()
                    elif watch_mode == "login":
                        # An explicit sync replaces an employee window, but the
                        # app's login window may hold a login step in progress
                        # on a session known to be expired: surface it.  With
                        # no login step left on screen the click confirms a
                        # finished login, so the window is replaced and read.
                        defer_sync = (
                            client.has_open_page() and client.login_in_progress()
                        )
                if defer_sync:
                    # The headed window is in use (login/SSO or overtime
                    # registration).  A periodic sync must not close it; the
                    # watch below syncs as soon as it closes or logs in.
                    deferred = True
                    if not background_sync:
                        # The employee has taken over this existing window.
                        # A queued monitor-disable close no longer owns it.
                        watch_source = FLEX_SYNC_SOURCE_MANUAL
                        watch_automatic_generation = None
                        try:
                            client.focus_window()
                        except Exception:
                            pass
                        self.__notify_flex_window_event(
                            "adopted", watch_mode, {"source": FLEX_SYNC_SOURCE_MANUAL},
                        )
                    if watch_mode == "login":
                        deferral = (
                            "Flex 로그인 창에서 로그인을 기다리고 있어 백그라운드 동기화를 미뤘습니다. "
                            "로그인 뒤에도 창이 남아 있으면 창을 닫아 주세요.",
                            FLEX_SYNC_LOGIN_PENDING_CODE,
                        )
                    else:
                        deferral = (
                            "Flex 창이 열려 있어 백그라운드 동기화를 미뤘습니다.",
                            FLEX_SYNC_DEFERRED_CODE,
                        )
                    response_queue.put((False, deferral))
                    continue
                if (
                    kind in ("open", "login")
                    and client is not None
                    and client_headless is False
                    and not client.has_open_page()
                ):
                    # The previous Flex window was closed; reopening must
                    # start a new headed browser instead of failing on the
                    # closed one and falling back to the system browser.
                    try:
                        client.close()
                    except Exception:
                        pass
                    client = None
                    client_headless = None
                    watch_mode = None
                    login_stable = 0
                if login_job and client is not None and client_headless is False:
                    # The employee already has a Flex window open.  Do not
                    # take it over or navigate it; closing it syncs.
                    if watch_mode is None:
                        watch_mode = "window"
                    if login_source == FLEX_SYNC_SOURCE_MANUAL:
                        watch_source = FLEX_SYNC_SOURCE_MANUAL
                        watch_automatic_generation = None
                    if login_activate:
                        try:
                            client.focus_window()
                        except Exception:
                            pass
                    response_queue.put((True, "already_open"))
                    self.__notify_flex_window_event(
                        "opened",
                        "login",
                        {"result": "already_open", "source": login_source, "automatic_generation": login_automatic_generation},
                    )
                    continue
                if client is not None and client_headless != desired_headless:
                    replaced_mode = watch_mode
                    try:
                        client.close()
                    except Exception:
                        pass
                    client = None
                    client_headless = None
                    watch_mode = None
                    login_stable = 0
                    if replaced_mode is not None:
                        # Either an explicit sync closed an employee window or
                        # a background sync found the window already closed
                        # before the watch saw it.  The running sync is the
                        # follow-up in both cases, so this is not a "closed".
                        self.__notify_flex_window_event(
                            "replaced",
                            replaced_mode,
                            {
                                "reason": (
                                    "window_closed"
                                    if background_sync
                                    else "explicit_sync"
                                )
                            },
                        )
                if client is None:
                    if not self.__ensure_playwright_ready():
                        raise FlexBrowserError(
                            "Flex 로그인 브라우저 구성요소를 사용할 수 없습니다.",
                            code="playwright_unavailable",
                        )
                    if (
                        login_job and login_source != FLEX_SYNC_SOURCE_MANUAL
                        and not self.__automatic_ui_allowed(login_automatic_generation)
                    ):
                        response_queue.put((False, ("자동 Wrike UI가 꺼져 있습니다.", "automatic_ui_disabled")))
                        continue
                    client = FlexBrowserClient(
                        self.__flex_browser_profile_dir,
                        login_timeout_sec=self.__time_log_login_timeout_sec,
                        headless=desired_headless,
                        stop_event=self.__flex_browser_stop_event,
                    )
                    client_headless = desired_headless
                if kind == "open":
                    if watch_mode == "login":
                        self.__notify_flex_window_event(
                            "adopted", watch_mode, {"source": FLEX_SYNC_SOURCE_MANUAL},
                        )
                    watch_source = FLEX_SYNC_SOURCE_MANUAL
                    watch_automatic_generation = None
                    client.open_work_record_page()
                    result = None
                    # An explicit open is the employee's window: it stays
                    # open after a login, even if the app opened it first.
                    watch_mode = "window"
                    watch_source = FLEX_SYNC_SOURCE_MANUAL
                    watch_automatic_generation = None
                    login_stable = 0
                elif login_job:
                    if (
                        login_source != FLEX_SYNC_SOURCE_MANUAL
                        and not self.__automatic_ui_allowed(login_automatic_generation)
                    ):
                        client.close()
                        client = None
                        client_headless = None
                        response_queue.put((False, ("자동 Wrike UI가 꺼져 있습니다.", "automatic_ui_disabled")))
                        continue
                    client.open_login_page(activate=login_activate)
                    result = "opened"
                    watch_mode = "login"
                    watch_source = login_source
                    watch_automatic_generation = login_automatic_generation
                    login_stable = 0
                elif kind == "sync":
                    begin_date, end_date, employee_number, now = payload[:4]
                    result = client.fetch_schedule_period(
                        begin_date,
                        end_date,
                        employee_number=employee_number,
                        now=now,
                        return_metadata=True,
                    )
                else:
                    raise FlexBrowserError("알 수 없는 Flex 브라우저 작업입니다.", code="invalid_command")
                response_queue.put((True, result))
                if login_job:
                    self.__notify_flex_window_event(
                        "opened",
                        "login",
                        {"result": result, "source": login_source, "automatic_generation": login_automatic_generation},
                    )
            except FlexBrowserError as exc:
                code = str(exc.code or "browser_error")
                try:
                    response_queue.put((False, (str(exc), code)))
                except Exception:
                    pass
                client, client_headless, watch_mode = self.__watch_failed_flex_open(
                    kind, client, client_headless, watch_mode
                )
                if login_job:
                    client, client_headless, watch_mode, login_stable = (
                        self.__discard_failed_flex_login_client(
                            client, client_headless, watch_mode
                        )
                    )
                    self.__notify_flex_window_event(
                        "open_failed",
                        "login",
                        {"code": code, "source": login_source, "automatic_generation": login_automatic_generation},
                    )
            except Exception as exc:
                self.__log_exception("flex browser worker failed", exc)
                try:
                    response_queue.put((False, ("Flex 브라우저 동기화에 실패했습니다.", "unexpected_error")))
                except Exception:
                    pass
                client, client_headless, watch_mode = self.__watch_failed_flex_open(
                    kind, client, client_headless, watch_mode
                )
                if login_job:
                    client, client_headless, watch_mode, login_stable = (
                        self.__discard_failed_flex_login_client(
                            client, client_headless, watch_mode
                        )
                    )
                    self.__notify_flex_window_event(
                        "open_failed",
                        "login",
                        {"code": "unexpected_error", "source": login_source, "automatic_generation": login_automatic_generation},
                    )
            finally:
                # Sync contexts are bounded and never visible.  Close them on
                # both success and failure so a retry always starts from a
                # clean background context.  Only ``open``/``login`` keep a
                # headed page, and a deferred sync leaves it untouched.
                if sync_job and client is not None and not deferred:
                    try:
                        client.close()
                    except Exception:
                        pass
                    client = None
                    client_headless = None
                    watch_mode = None
                    login_stable = 0
        return

    @staticmethod
    def __watch_failed_flex_open(kind, client, client_headless, watch_mode):
        """Return ``(client, client_headless, watch_mode)`` after a failed open.

        A page left up (for example after a navigation timeout) is watched
        like any employee window, so its close syncs and ends the deferral.
        A client without a page (the browser never launched) is dropped
        instead of being reported as a window the employee closed.
        """

        if (
            kind != "open"
            or client is None
            or client_headless is not False
            or watch_mode is not None
        ):
            return client, client_headless, watch_mode
        try:
            has_page = bool(client.has_open_page())
        except Exception:
            has_page = False
        if has_page:
            return client, client_headless, "window"
        try:
            client.close()
        except Exception:
            pass
        return None, None, None

    @staticmethod
    def __discard_failed_flex_login_client(client, client_headless, watch_mode):
        """Close a login window that failed to open; keep an employee window."""

        if client is not None and client_headless is False and watch_mode != "window":
            try:
                client.close()
            except Exception:
                pass
            return None, None, None, 0
        return client, client_headless, watch_mode, 0

    def __watch_flex_window(self, client, watch_mode, login_stable: int):
        """Return ``(outcome, login_stable)`` for one check of a headed window.

        ``outcome`` is ``"closed"`` when no page is left, ``"logged_in"`` when
        the app's login window showed a logged-in Flex page on consecutive
        checks, and ``""`` otherwise.  Runs on the browser worker thread.
        """

        try:
            if not client.has_open_page():
                return "closed", 0
            if watch_mode != "login":
                return "", 0
            if not client.login_completed():
                return "", 0
        except Exception as exc:
            self.__log_exception("flex window watch failed", exc)
            return "closed", 0
        login_stable = int(login_stable) + 1
        if login_stable >= max(1, int(FLEX_LOGIN_STABLE_PROBES)):
            return "logged_in", 0
        return "", login_stable

    def __notify_flex_window_event(self, event: str, mode, detail=None) -> None:
        """Hand a worker-side window event to the Tk thread (worker thread)."""

        root = getattr(self, "_Wrike__root", None)
        if root is None:
            return
        automatic_generation = self.__automatic_ui_generation

        def apply_event() -> None:
            self.__apply_flex_window_event(
                event, mode, detail, automatic_generation=automatic_generation,
            )

        try:
            self.__ui_safe(root, apply_event)
        except Exception:
            pass

    @staticmethod
    def __flex_sync_payload_is_background(payload) -> bool:
        # ``(begin, end, employee_number, now[, background])``; payloads
        # without the flag come from an explicit user request.
        try:
            return len(payload) > 4 and bool(payload[4])
        except Exception:
            return False

    def __submit_flex_browser_job(
        self,
        kind: str,
        payload=None,
        *,
        wait: bool,
        timeout_sec: float,
    ):
        if not self.__ensure_flex_browser_worker_started():
            return False, ("Flex 로그인 브라우저를 시작하지 못했습니다.", "worker_start_failed")
        response_queue = queue.Queue(maxsize=1)
        try:
            self.__flex_browser_queue.put((kind, payload, response_queue))
        except Exception as exc:
            self.__log_exception("flex browser job enqueue failed", exc)
            return False, ("Flex 브라우저 작업을 시작하지 못했습니다.", "enqueue_failed")
        if not wait:
            return True, None
        try:
            return response_queue.get(timeout=max(1.0, float(timeout_sec)))
        except queue.Empty:
            return False, ("Flex 브라우저 응답 시간이 초과되었습니다.", "browser_timeout")

    def __close_flex_login_window(
        self, *, automatic_only: bool = False, automatic_generation: int | None = None,
    ) -> None:
        """Close the app's own login window when nothing will sync after it.

        Background stop and Flex disable close every app login window.
        Monitor disable closes only the matching automatic login window;
        queued closes cannot affect a newer or manually requested window.
        Never starts a worker just for this.
        """

        with self.__flex_schedule_lock:
            if automatic_only and (
                not self.__flex_login_window_automatic
                or (
                    automatic_generation is not None
                    and automatic_generation != self.__flex_login_window_automatic_generation
                )
            ):
                # Still enqueue cancellation: an automatic login may be
                # pending in the worker before its opened event reaches Tk.
                update_status = False
            else:
                update_status = True
            if update_status:
                self.__flex_login_window_automatic = False
                self.__flex_login_window_automatic_generation = None
                self.__flex_login_window_open = False
            if update_status and ((
                self.__flex_state == "error"
                and self.__flex_last_error_code in FLEX_LOGIN_ERROR_CODES
            ) or (
                self.__flex_state == "deferred"
                and self.__flex_last_error_code == FLEX_SYNC_LOGIN_PENDING_CODE
            )):
                # The stored text must not promise a window that is gone.
                self.__flex_last_error = (
                    "Flex 로그인이 필요합니다. 설정 > Wrike의 "
                    "'Flex 로그인 · 지금 동기화'를 누르면 로그인 창을 엽니다."
                )
        thread = self.__flex_browser_worker_thread
        if thread is None or not thread.is_alive():
            return
        try:
            self.__flex_browser_queue.put(
                (
                    "close_login",
                    {"automatic_only": True, "automatic_generation": automatic_generation}
                    if automatic_only else None,
                    queue.Queue(maxsize=1),
                )
            )
        except Exception as exc:
            self.__log_exception("flex login window close request failed", exc)

    def __promote_flex_login_window(self) -> None:
        """Keep a window the employee explicitly chose to use on disable."""
        with self.__flex_schedule_lock:
            if self.__flex_login_window_open:
                self.__flex_login_window_automatic = False
                self.__flex_login_window_automatic_generation = None

    def __close_flex_browser_worker(self) -> None:
        thread = self.__flex_browser_worker_thread
        if thread is None or not thread.is_alive():
            self.__flex_browser_worker_thread = None
            return
        self.__flex_browser_stop_event.set()
        response_queue = queue.Queue(maxsize=1)
        try:
            self.__flex_browser_queue.put(("close", None, response_queue))
            response_queue.get(timeout=8.0)
        except Exception:
            pass
        try:
            thread.join(timeout=8.0)
        except Exception:
            pass
        if not thread.is_alive():
            self.__flex_browser_worker_thread = None

    def __cancel_flex_after(self) -> None:
        root = self.__root
        after_id = self.__flex_after_id
        self.__flex_after_id = None
        if root is None or after_id is None:
            return
        try:
            root.after_cancel(after_id)
        except Exception:
            pass

    def __start_flex_polling(self) -> None:
        root = self.__root
        self.__cancel_flex_after()
        if root is None or not self.__background_active:
            return
        if not self.__flex_enabled:
            self.__flex_state = "disabled"
            self.__flex_last_error_code = ""
            return
        if not str(self.__flex_employee_number or "").strip():
            self.__flex_state = "unconfigured"
            self.__flex_last_error = (
                "Flex 로그인 · 지금 동기화를 눌러 사번과 근무정보를 감지하세요."
            )
            self.__flex_last_error_code = ""
            return
        self.__request_flex_sync(force=True)
        self.__schedule_flex_poll(root)

    def __schedule_flex_poll(self, root=None) -> None:
        self.__cancel_flex_after()
        target_root = root if root is not None else self.__root
        if (
            target_root is None
            or not self.__background_active
            or not self.__flex_configured()
            or not str(self.__flex_employee_number or "").strip()
        ):
            return
        try:
            delay_ms = int(
                max(60.0, float(self.__flex_poll_interval_sec)) * 1000
            )
        except Exception:
            delay_ms = 300_000
        try:
            self.__flex_after_id = target_root.after(
                delay_ms,
                self.__flex_poll_tick,
            )
        except Exception:
            self.__flex_after_id = None

    def __flex_poll_tick(self) -> None:
        self.__flex_after_id = None
        if not self.__background_active or not self.__flex_configured():
            return
        if not str(self.__flex_employee_number or "").strip():
            return
        self.__request_flex_sync(force=True)
        self.__schedule_flex_poll()

    @staticmethod
    def __flex_sync_source(source, announce: bool) -> str:
        value = str(source or "").strip()
        if value in {
            FLEX_SYNC_SOURCE_PERIODIC,
            FLEX_SYNC_SOURCE_MANUAL,
            FLEX_SYNC_SOURCE_AFTER_LOGIN,
            FLEX_SYNC_SOURCE_WINDOW_CLOSED,
        }:
            return value
        return FLEX_SYNC_SOURCE_MANUAL if announce else FLEX_SYNC_SOURCE_PERIODIC

    def __request_flex_sync(
        self,
        *,
        force: bool = False,
        announce: bool = False,
        source: str | None = None,
        automatic_generation: int | None = None,
    ) -> bool:
        _ = force
        source = self.__flex_sync_source(source, announce)
        announce = source in FLEX_SYNC_ANNOUNCED_SOURCES
        if automatic_generation is None:
            automatic_generation = self.__automatic_ui_generation
        root = self.__root
        if root is None or not self.__background_active or not self.__flex_configured():
            return False
        with self.__flex_schedule_lock:
            if self.__flex_sync_running:
                return False
            if source == FLEX_SYNC_SOURCE_MANUAL:
                self.__promote_flex_login_window()
            self.__flex_sync_generation += 1
            generation = int(self.__flex_sync_generation)
            self.__flex_sync_running = True
            # A deferral read nothing: keep the status from before the window
            # opened, so the failure/recovery lines compare with a real read.
            if self.__flex_state not in {"loading", "deferred"}:
                self.__flex_status_before_sync = (
                    str(self.__flex_state),
                    str(self.__flex_last_error or ""),
                    str(self.__flex_last_error_code or ""),
                )
            self.__flex_state = "loading"
        try:
            threading.Thread(
                target=self.__run_flex_sync,
                args=(generation, root, bool(announce), source, automatic_generation),
                daemon=True,
            ).start()
        except Exception:
            with self.__flex_schedule_lock:
                self.__flex_sync_running = False
                self.__flex_weekly_work_total = None
            self.__flex_state = "error"
            self.__flex_last_error = "Flex 동기화를 시작하지 못했습니다."
            self.__flex_last_error_code = "sync_start_failed"
            return False
        return True

    def __run_flex_sync(
        self,
        generation: int,
        root,
        announce: bool = False,
        source: str | None = None,
        automatic_generation: int | None = None,
    ) -> None:
        source = self.__flex_sync_source(source, announce)
        if automatic_generation is None:
            automatic_generation = self.__automatic_ui_generation
        schedules = None
        weekly_work_total = None
        detected_employee_number = ""
        error = None
        try:
            now = self.__lib.datetime.now()
            week_start = now.date() - timedelta(days=now.weekday())
            week_end = week_start + timedelta(days=6)
            ok, result = self.__submit_flex_browser_job(
                "sync",
                (
                    week_start,
                    week_end,
                    self.__flex_employee_number,
                    now,
                    # Only an explicit "지금 동기화" closes an open headed
                    # window; every other sync yields to it.
                    source != FLEX_SYNC_SOURCE_MANUAL,
                ),
                wait=True,
                timeout_sec=self.__time_log_login_timeout_sec + 30.0,
            )
            if ok:
                if isinstance(result, FlexBrowserSyncResult):
                    schedules = result.schedules
                    weekly_work_total = result.weekly_work_total
                    if not result.daily_schedule_available:
                        error = ("Flex 일별 근무 정보를 확인하지 못했습니다.", "schedule_not_found")
                    detected_employee_number = str(
                        result.employee_number or ""
                    ).strip()
                else:
                    schedules = result
            else:
                error = result
        except Exception as exc:
            self.__log_exception("flex sync failed", exc)
            error = ("Flex 동기화에 실패했습니다.", "unexpected_error")

        def apply_result() -> None:
            self.__apply_flex_sync_result(
                generation,
                schedules,
                detected_employee_number,
                error,
                weekly_work_total=weekly_work_total,
                announce=bool(announce),
                source=source,
                automatic_generation=automatic_generation,
            )

        with self.__flex_schedule_lock:
            if generation != int(self.__flex_sync_generation):
                self.__flex_sync_running = False
                return
        if self.__root is not root or not self.__background_active:
            with self.__flex_schedule_lock:
                if generation == int(self.__flex_sync_generation):
                    self.__flex_sync_running = False
            return
        if not self.__ui_safe(root, apply_result):
            apply_result()

    def __apply_flex_sync_result(
        self,
        generation: int,
        schedules: dict | None,
        detected_employee_number: str,
        error: tuple[str, str] | None,
        *,
        weekly_work_total: FlexWeeklyWorkTotal | None = None,
        announce: bool = False,
        source: str | None = None,
        automatic_generation: int | None = None,
    ) -> None:
        source = self.__flex_sync_source(source, announce)
        announce = source in FLEX_SYNC_ANNOUNCED_SOURCES
        login_ui_allowed = (
            source == FLEX_SYNC_SOURCE_MANUAL
            or self.__automatic_ui_allowed(automatic_generation)
        )
        error_message = ""
        error_code = ""
        deferred = False
        log_line = ""
        open_login_window = False
        login_not_confirmed = False
        resync_source = ""
        resync_automatic_generation = None
        with self.__flex_schedule_lock:
            if generation != int(self.__flex_sync_generation):
                return
            self.__flex_sync_running = False
            resync_source = str(self.__flex_resync_pending or "")
            self.__flex_resync_pending = ""
            resync_automatic_generation = self.__flex_resync_pending_automatic_generation
            self.__flex_resync_pending_automatic_generation = None
            previous_state, _previous_error, previous_code = (
                self.__flex_status_before_sync
            )
            self.__flex_weekly_work_total = weekly_work_total
            self.__flex_weekly_synced_at = (
                self.__lib.datetime.now() if weekly_work_total is not None else None
            )
            if error is not None:
                error_code = self.__safe_flex_error_code(error[1] if len(error) > 1 else "")
            if error is not None and error_code in FLEX_SYNC_DEFERRED_CODES:
                # Nothing was read.  Say so explicitly instead of replaying an
                # older status that may belong to another configuration or
                # hide that the schedule is ageing while the window is open.
                deferred = True
                self.__flex_state = "deferred"
                self.__flex_last_error = str(error[0] or "")
                self.__flex_last_error_code = error_code
                if self.__flex_sync_deferral_logged != error_code:
                    self.__flex_sync_deferral_logged = error_code
                    log_line = (
                        "flex sync deferred: waiting for Flex login"
                        if error_code == FLEX_SYNC_LOGIN_PENDING_CODE
                        else "flex sync deferred: headed Flex window is open"
                    )
            elif error is not None:
                self.__flex_sync_deferral_logged = ""
                self.__flex_state = "error"
                error_message = str(error[0] or "Flex 동기화 실패")
                self.__flex_last_error_code = error_code
                # One line per distinct failure, not one per 5-minute retry.
                if previous_state != "error" or previous_code != error_code:
                    log_line = f"flex sync failed: code={error_code or 'unknown'}"
                if error_code in FLEX_LOGIN_ERROR_CODES:
                    if source == FLEX_SYNC_SOURCE_MANUAL:
                        # "Flex 로그인 · 지금 동기화" asks to log in now.
                        open_login_window = True
                    elif source == FLEX_SYNC_SOURCE_AFTER_LOGIN and login_ui_allowed:
                        # The window looked logged in but the session is not.
                        # Reopening here could loop; leave it to the employee.
                        login_not_confirmed = True
                    elif login_ui_allowed and not self.__flex_login_notice_shown:
                        # First expiry of this episode: one login window.
                        open_login_window = True
                    if login_ui_allowed:
                        self.__flex_login_notice_shown = True
                    if open_login_window:
                        # The worker reports "opened"/"open_failed" seconds
                        # later; watchers (the settings view) must already
                        # see a login window on its way.
                        self.__flex_login_window_open = True
                        self.__flex_login_window_automatic = source != FLEX_SYNC_SOURCE_MANUAL
                        self.__flex_login_window_automatic_generation = (
                            automatic_generation if self.__flex_login_window_automatic else None
                        )
                        error_message = "Flex 로그인이 필요합니다. 로그인 창을 여는 중입니다."
                    elif login_not_confirmed:
                        error_message = (
                            "Flex 로그인이 필요합니다. 설정 > Wrike의 'Flex 웹 열기'로 "
                            "로그인한 뒤 창을 닫으면 바로 동기화합니다."
                        )
                    else:
                        error_message = (
                            "Flex 로그인이 필요합니다. 설정 > Wrike의 "
                            "'Flex 로그인 · 지금 동기화'를 누르면 로그인 창을 엽니다."
                        )
                self.__flex_last_error = error_message
            else:
                self.__flex_sync_deferral_logged = ""
                detected_employee_number = str(
                    detected_employee_number or ""
                ).strip()[:120]
                if detected_employee_number:
                    if detected_employee_number == str(
                        self.__flex_employee_number or ""
                    ).strip():
                        self.__flex_detected_employee_number = ""
                    else:
                        self.__flex_detected_employee_number = detected_employee_number
                self.__flex_schedule_by_date = dict(schedules or {})
                self.__flex_last_success_ts = self.__lib.datetime.now()
                self.__flex_last_error = ""
                self.__flex_last_error_code = ""
                self.__flex_state = "fresh"
                self.__flex_login_notice_shown = False
                # A read succeeded, so no login window is waiting any more.
                self.__flex_login_window_open = False
                self.__flex_login_window_automatic = False
                self.__flex_login_window_automatic_generation = None
                if previous_state == "error":
                    log_line = (
                        "flex sync recovered after "
                        f"code={previous_code or 'unknown'}"
                    )
        if log_line:
            self.__log(log_line)
        panel = self.__worktime_panel
        if panel is not None:
            try:
                panel.refresh_now()
            except Exception:
                pass
        if not deferred:
            self.__announce_flex_sync_result(
                source,
                schedules,
                detected_employee_number,
                error_message if error is not None else "",
                open_login_window=open_login_window,
                login_not_confirmed=login_not_confirmed,
                announce=announce,
                automatic_generation=automatic_generation,
            )
        elif source == FLEX_SYNC_SOURCE_MANUAL and error_code == FLEX_SYNC_LOGIN_PENDING_CODE:
            self.__promote_flex_login_window()
            # "Flex 로그인 · 지금 동기화" while the login window is waiting:
            # the worker brought that window to the front instead of
            # replacing it.
            self.__show_tooltip(
                self.__root,
                "Flex 로그인 필요",
                lines=[
                    ("열려 있는 Flex 로그인 창에서 로그인해 주세요.", "#B91C1C"),
                    (
                        "로그인하면 창이 닫히고 근무 일정을 바로 가져옵니다. "
                        "창이 그대로면 닫아 주세요.",
                        "#6B7280",
                    ),
                ],
            )
        if resync_source:
            # A window event arrived while this sync ran; it may have read the
            # profile before the login finished or the window closed.
            self.__request_flex_sync(
                force=True, source=resync_source,
                automatic_generation=resync_automatic_generation,
            )

    def __announce_flex_sync_result(
        self,
        source: str,
        schedules: dict | None,
        detected_employee_number: str,
        error_message: str,
        *,
        open_login_window: bool,
        login_not_confirmed: bool,
        announce: bool,
        automatic_generation: int | None = None,
    ) -> None:
        automatic = source != FLEX_SYNC_SOURCE_MANUAL
        if automatic and not self.__automatic_ui_allowed(automatic_generation):
            return
        if open_login_window:
            # The window's own "opened"/"open_failed" event carries the notice.
            self.__request_flex_login_window(source)
            return
        if login_not_confirmed:
            # "Flex 웹 열기" is never closed by the app, so a misjudged login
            # cannot cut it short again; closing it syncs.
            self.__show_tooltip(
                self.__root,
                "Flex 로그인 확인 실패",
                lines=[
                    (
                        "로그인 창은 닫혔지만 Flex 로그인이 아직 필요합니다.",
                        "#B91C1C",
                    ),
                    (
                        "설정 > Wrike 탭의 'Flex 웹 열기'로 로그인한 뒤 창을 닫으면 바로 동기화합니다.",
                        "#6B7280",
                    ),
                ],
                duration_ms=max(12000, int(self.__tooltip_duration_ms)),
                automatic=automatic,
                automatic_generation=automatic_generation,
            )
            return
        if not announce:
            return
        if error_message:
            self.__show_tooltip(
                self.__root,
                "Flex 동기화 실패",
                lines=[(error_message, "#B91C1C")],
                automatic=automatic,
                automatic_generation=automatic_generation,
            )
            return
        after_login = source == FLEX_SYNC_SOURCE_AFTER_LOGIN
        lines = [
            (
                f"근무 일정 {len(dict(schedules or {}))}일 반영",
                "#166534",
            ),
            (
                "로그인 창을 닫고 백그라운드에서 반영했습니다."
                if after_login
                else "백그라운드에서 반영했습니다.",
                "#6B7280",
            ),
        ]
        if detected_employee_number:
            lines.insert(
                1,
                (
                    f"사번 {detected_employee_number} 감지 · 확인 후 저장",
                    "#2563EB",
                ),
            )
        self.__show_tooltip(
            self.__root,
            "Flex 로그인 완료" if after_login else "Flex 동기화 완료",
            lines=lines,
            automatic=automatic,
            automatic_generation=automatic_generation,
        )

    def __request_flex_login_window(self, source: str) -> None:
        """Ask the browser worker to open the app's Flex login window (Tk thread).

        The job is not awaited: opening Chromium takes seconds.  The worker
        reports ``opened``/``open_failed`` through the UI queue.
        """

        if source != FLEX_SYNC_SOURCE_MANUAL and not self.__automatic_ui_allowed():
            return
        if source == FLEX_SYNC_SOURCE_MANUAL:
            self.__promote_flex_login_window()
        automatic_generation = self.__automatic_ui_generation
        ok, detail = self.__submit_flex_browser_job(
            "login",
            {
                "source": str(source or ""),
                # Only an explicit request may take the foreground.
                "activate": source == FLEX_SYNC_SOURCE_MANUAL,
                "automatic_generation": automatic_generation,
            },
            wait=False,
            timeout_sec=1.0,
        )
        if ok:
            return
        code = ""
        if isinstance(detail, tuple) and len(detail) > 1:
            code = str(detail[1] or "")
        self.__apply_flex_window_event(
            "open_failed",
            "login",
            {"code": code, "source": str(source or ""), "automatic_generation": automatic_generation},
        )

    def __apply_flex_window_event(
        self, event: str, mode, detail=None, *, automatic_generation: int | None = None,
    ) -> None:
        """React to the browser worker's window events (Tk thread)."""

        detail = detail if isinstance(detail, dict) else {}
        source = str(detail.get("source") or "")
        event_generation = detail.get("automatic_generation")
        if event_generation is not None:
            automatic_generation = event_generation
        automatic = source != FLEX_SYNC_SOURCE_MANUAL
        automatic_allowed = self.__automatic_ui_allowed(automatic_generation)
        if event == "adopted":
            if self.__background_active and self.__flex_configured():
                with self.__flex_schedule_lock:
                    self.__flex_login_window_open = True
                    self.__promote_flex_login_window()
            return
        if event == "opened":
            already_open = str(detail.get("result") or "") == "already_open"
            if (
                not self.__background_active or not self.__flex_configured()
                or (automatic and not automatic_allowed)
            ):
                # A queued automatic login must not escape disable, or close
                # a newer window if the user has since enabled Wrike again.
                reason = (
                    "background stopped" if not self.__background_active
                    else "Flex disabled" if not self.__flex_configured()
                    else "automatic Wrike UI disabled"
                )
                self.__log(
                    f"flex login window opened after {reason}; closing: "
                    f"source={source or 'unknown'}"
                )
                if not already_open:
                    self.__close_flex_login_window(
                        automatic_only=automatic, automatic_generation=automatic_generation,
                    )
                return
            with self.__flex_schedule_lock:
                manual_owned = (
                    self.__flex_login_window_open
                    and not self.__flex_login_window_automatic
                )
                # Either way a Flex window is waiting for the login, and its
                # close (or finished login) is what triggers the next sync.
                self.__flex_login_window_open = True
                self.__flex_login_window_automatic = automatic and not already_open and not manual_owned
                self.__flex_login_window_automatic_generation = (
                    automatic_generation if self.__flex_login_window_automatic else None
                )
                if (
                    self.__flex_state == "error"
                    and self.__flex_last_error_code in FLEX_LOGIN_ERROR_CODES
                ):
                    self.__flex_last_error = (
                        "Flex 로그인이 필요합니다. 열려 있는 Flex 창에서 로그인한 뒤 창을 닫으면 바로 동기화합니다."
                        if already_open
                        else (
                            "Flex 로그인이 필요합니다. 열린 Flex 로그인 창에서 로그인하면 바로 동기화합니다. "
                            "로그인 뒤에도 창이 남아 있으면 창을 닫아 주세요."
                        )
                    )
            self.__log(
                "flex login window "
                + ("already open" if already_open else "opened")
                + f": source={source or 'unknown'}"
            )
            self.__refresh_worktime_panel_quietly()
            self.__show_tooltip(
                self.__root,
                "Flex 로그인 필요",
                lines=[
                    (
                        "Flex 로그인이 만료되었습니다. 열려 있는 Flex 창에서 로그인해 주세요."
                        if already_open
                        else "Flex 로그인이 만료되어 로그인 창을 열었습니다.",
                        "#B91C1C",
                    ),
                    (
                        "로그인한 뒤 창을 닫으면 근무 일정을 바로 가져옵니다."
                        if already_open
                        else "로그인하면 창이 닫히고 근무 일정을 바로 가져옵니다. "
                        "창이 그대로면 닫아 주세요.",
                        "#6B7280",
                    ),
                ],
                duration_ms=max(12000, int(self.__tooltip_duration_ms)),
                automatic=automatic,
                automatic_generation=automatic_generation,
            )
            return
        if event == "open_failed":
            if automatic and not automatic_allowed:
                return
            code = self.__safe_flex_error_code(detail.get("code"))
            guidance = self.__flex_login_open_failure_guidance(code)
            with self.__flex_schedule_lock:
                self.__flex_login_window_open = False
                self.__flex_login_window_automatic = False
                self.__flex_login_window_automatic_generation = None
                if (
                    self.__flex_state == "error"
                    and self.__flex_last_error_code in FLEX_LOGIN_ERROR_CODES
                ):
                    self.__flex_last_error = (
                        "Flex 로그인이 필요합니다. 로그인 창을 열지 못했습니다. " + guidance
                    )
            self.__log(
                "flex login window open failed: "
                f"code={code or 'unknown'} source={source or 'unknown'}"
            )
            self.__refresh_worktime_panel_quietly()
            self.__show_tooltip(
                self.__root,
                "Flex 로그인 필요",
                lines=[
                    (
                        "Flex 로그인이 만료되었지만 로그인 창을 열지 못했습니다.",
                        "#B91C1C",
                    ),
                    (guidance, "#6B7280"),
                ],
                duration_ms=max(12000, int(self.__tooltip_duration_ms)),
                automatic=automatic,
                automatic_generation=automatic_generation,
            )
            return
        if event == "replaced":
            # The worker keeps one headed window at a time, so any of these
            # events means no Flex window is waiting for a login any more.
            with self.__flex_schedule_lock:
                if not automatic or automatic_allowed:
                    self.__flex_login_window_open = False
                    self.__flex_login_window_automatic = False
                    self.__flex_login_window_automatic_generation = None
            if str(detail.get("reason") or "") == "window_closed":
                self.__log(
                    f"flex window closed before a background sync: mode={mode or 'unknown'}"
                )
            else:
                self.__log(
                    f"flex window replaced by an explicit sync: mode={mode or 'unknown'}"
                )
            return
        if event not in {"logged_in", "closed"}:
            return
        with self.__flex_schedule_lock:
            if not automatic or automatic_allowed:
                self.__flex_login_window_open = False
                self.__flex_login_window_automatic = False
                self.__flex_login_window_automatic_generation = None
        if event == "logged_in":
            self.__log("flex login finished in the app login window")
            follow_up = FLEX_SYNC_SOURCE_AFTER_LOGIN
        else:
            self.__log(f"flex window closed: mode={mode or 'unknown'}")
            follow_up = FLEX_SYNC_SOURCE_WINDOW_CLOSED
        if self.__request_flex_sync(
            force=True, source=follow_up, automatic_generation=automatic_generation,
        ):
            return
        with self.__flex_schedule_lock:
            if not self.__flex_sync_running:
                return
            # Keep the login follow-up if both events race: it announces the
            # result the employee is waiting for.
            if (
                follow_up == FLEX_SYNC_SOURCE_AFTER_LOGIN
                or not self.__flex_resync_pending
            ):
                self.__flex_resync_pending = follow_up
                self.__flex_resync_pending_automatic_generation = automatic_generation

    @staticmethod
    def __flex_login_open_failure_guidance(code: str) -> str:
        """Recovery text for a login window that could not be opened."""

        if code in {"navigation_failed", "browser_timeout"}:
            # The browser works; Flex did not answer in time.
            return (
                "네트워크를 확인한 뒤 설정 > Wrike 탭의 "
                "'Flex 로그인 · 지금 동기화'를 눌러 주세요."
            )
        # The app's browser could not start.  'Flex 웹 열기' would fail the
        # same way and fall back to the system browser, whose login does not
        # reach the app profile.
        return (
            "앱을 다시 시작한 뒤 설정 > Wrike 탭의 "
            "'Flex 로그인 · 지금 동기화'를 눌러 주세요."
        )

    def __refresh_worktime_panel_quietly(self) -> None:
        panel = self.__worktime_panel
        if panel is None:
            return
        try:
            panel.refresh_now()
        except Exception:
            pass

    def __flex_schedule_for_day(self, target_day) -> FlexDaySchedule | None:
        try:
            key = target_day
            if isinstance(target_day, datetime):
                key = target_day.date()
        except Exception:
            return None
        with self.__flex_schedule_lock:
            value = self.__flex_schedule_by_date.get(key)
        return value if isinstance(value, FlexDaySchedule) else None

    def __wrike_week_total_line(
        self, snapshot: WeeklyTimelogSnapshot, week_start: date
    ) -> WorktimePanelLine:
        label = "이번 주 Wrike 합계"
        # A refresh can retain the previous week's Monday-to-Sunday snapshot.
        total = snapshot.total_recorded_minutes
        if total is None or snapshot.partial or snapshot.days[0].date != week_start:
            status = "조회 중" if snapshot.state is TimelogSnapshotState.LOADING else "조회 불가"
            return WorktimePanelLine(f"{label} {status}", "#6B7280")
        text = f"{label} {self.__format_minutes(total)}"
        if snapshot.state is not TimelogSnapshotState.FRESH:
            return WorktimePanelLine(f"{text} (마지막 동기화 기준)", "#6B7280")
        return WorktimePanelLine(text, "#2563EB")

    def __weekly_limit_line(self, now: datetime) -> WorktimePanelLine:
        if not self.__flex_enabled:
            return WorktimePanelLine("이번 주 52시간 · Flex 연동 꺼짐", "#6B7280")
        label = "이번 주 Flex 인정시간(연차 포함)"
        with self.__flex_schedule_lock:
            total = self.__flex_weekly_work_total
            synced_at = self.__flex_weekly_synced_at
        max_age = timedelta(seconds=2 * self.__flex_poll_interval_sec)
        if (
            total is None
            or (total.week_start, total.week_end) != flex_work_week(now)
            or synced_at is None
            or not timedelta(0) <= now - synced_at <= max_age
        ):
            return WorktimePanelLine(f"{label} · 52시간 기준 확인 불가", "#6B7280")
        remaining = WEEKLY_WORK_LIMIT_MINUTES - total.minutes
        if remaining < 0:
            balance, color = f"52시간보다 {self.__format_minutes(-remaining)} 초과", "#B91C1C"
        elif remaining == 0:
            balance, color = "52시간 도달 (잔여 0분)", "#92400E"
        else:
            balance, color = f"52시간까지 {self.__format_minutes(remaining)} 남음", "#111827"
        return WorktimePanelLine(
            f"{label} {self.__format_minutes(total.minutes)} · {balance}", color
        )

    @staticmethod
    def __safe_flex_error_code(value) -> str:
        code = str(value or "").strip().lower()
        if not code:
            return ""
        if len(code) > 40 or any(
            char not in "abcdefghijklmnopqrstuvwxyz0123456789_" for char in code
        ):
            return "unexpected_error"
        return code

    def __flex_panel_sync_piece(self, flex_status: dict) -> tuple[str, bool]:
        """Return the panel sync-line text for Flex and whether it needs attention."""

        state = str(flex_status.get("state") or "").strip()
        code = self.__safe_flex_error_code(flex_status.get("error_code"))
        if state == "error" and code in FLEX_LOGIN_ERROR_CODES:
            return "Flex 로그인 필요", True
        if state == "deferred" and code == FLEX_SYNC_LOGIN_PENDING_CODE:
            # The app's login window is open: the login is still required.
            return "Flex 로그인 필요", True
        if state == "error":
            return (f"Flex error · {code}" if code else "Flex error"), True
        if state == "deferred":
            return "Flex 창 열림 · 동기화 대기", False
        return f"Flex {state}", False

    def __flex_status_snapshot(self) -> dict:
        with self.__flex_schedule_lock:
            return {
                "state": str(self.__flex_state),
                "last_success_ts": (
                    self.__flex_last_success_ts.isoformat(timespec="seconds")
                    if isinstance(self.__flex_last_success_ts, datetime)
                    else None
                ),
                "error": str(self.__flex_last_error or ""),
                "error_code": str(self.__flex_last_error_code or ""),
                "login_window_open": bool(self.__flex_login_window_open),
                "schedule_days": len(self.__flex_schedule_by_date),
                "employee_number": str(self.__flex_employee_number or ""),
                "detected_employee_number": str(
                    self.__flex_detected_employee_number or ""
                ),
            }

    def __open_flex_worktime_page(self) -> bool:
        self.__promote_flex_login_window()
        ok, _result = self.__submit_flex_browser_job(
            "open",
            wait=True,
            timeout_sec=15.0,
        )
        if ok:
            return True
        try:
            return bool(webbrowser.open(FLEX_WEB_URL, new=2))
        except Exception as exc:
            self.__log_exception("flex web open failed", exc)
            return False

    def sync_flex_now(self) -> tuple[bool, str | None]:
        """Request one background Flex schedule refresh for the settings UI."""

        if not self.__flex_enabled:
            return False, "Flex 일정 자동 반영을 먼저 켜 주세요."
        if not self.__background_active or self.__root is None:
            return False, "근무시간 백그라운드가 아직 시작되지 않았습니다."
        if not self.__request_flex_sync(
            force=True,
            announce=True,
        ):
            return False, "Flex 동기화가 이미 진행 중입니다."
        return True, None

    def open_flex_worktime_page(self) -> bool:
        return self.__open_flex_worktime_page()

    def confirm_flex_employee_number(
        self,
        employee_number: str,
    ) -> tuple[bool, str | None]:
        """Persist the employee number found in the authenticated Flex session."""

        candidate = str(employee_number or "").strip()[:120]
        if not candidate:
            return False, "Flex 사번이 비어 있습니다."
        with self.__flex_schedule_lock:
            detected = str(self.__flex_detected_employee_number or "").strip()
            if detected and candidate != detected:
                return False, "현재 Flex 로그인 계정에서 감지한 사번과 다릅니다."
            previous = str(self.__flex_employee_number or "").strip()
            self.__flex_employee_number = candidate
            self.__flex_detected_employee_number = ""
        if not self.__save_settings():
            with self.__flex_schedule_lock:
                self.__flex_employee_number = previous
                self.__flex_detected_employee_number = candidate
            return False, "Flex 사번 저장에 실패했습니다."
        self.__cancel_flex_after()
        self.__schedule_flex_poll()
        return True, None

    # ------------------------------------------------------------------
    # Local overtime prompt, timer, and Flex handoff
    # ------------------------------------------------------------------

    def __cancel_overtime_notice_timer(self) -> None:
        root = self.__root
        after_id = self.__overtime_notice_after_id
        self.__overtime_notice_after_id = None
        self.__overtime_notice_generation += 1
        if root is None or after_id is None:
            return
        try:
            root.after_cancel(after_id)
        except Exception:
            pass

    def __overtime_active_state(self, target_day=None) -> dict | None:
        try:
            if target_day is not None:
                candidates = (target_day,)
            else:
                today = self.__lib.datetime.now().date()
                # A late shift may cross midnight. Keep the previous day's
                # active record visible until the user explicitly ends it.
                candidates = (today, today - timedelta(days=1))
            for candidate in candidates:
                value = self.__overtime_state_store.get(candidate)
                if not isinstance(value, dict):
                    continue
                if target_day is None and value.get("status") != "active":
                    continue
                return value
        except Exception:
            return None
        return None

    def __overtime_scheduled_quit(self, target_day, overview=None, now=None):
        schedule = self.__flex_schedule_for_day(target_day)
        arrival = None
        if overview is not None and overview.clock_in is not None:
            arrival = overview.clock_in
        elif schedule is not None and isinstance(schedule.actual_start, datetime):
            arrival = schedule.actual_start
        if arrival is not None:
            at = now if isinstance(now, datetime) else self.__lib.datetime.now()
            try:
                intervals = self.__collect_break_intervals_for_day(target_day, at)
                # Use the actual arrival and Flex's regular work duration,
                # not its planned clock range.  Assigned Flex overtime remains
                # a separate local overtime flow and must not move this point.
                regular_minutes = (
                    schedule.regular_work_minutes
                    if schedule is not None
                    else None
                )
                if regular_minutes is None:
                    return getattr(overview, "projected_quit", None)
                return project_quit_at(
                    at,
                    arrival,
                    regular_minutes,
                    intervals,
                )
            except Exception:
                return None
        if overview is None:
            return None
        # If no clock record exists, retain the local plan's common
        # projection.  Never fall back to a Flex planned quit time.
        return getattr(overview, "projected_quit", None)

    def __maybe_record_overtime_activity(self, detected_at, plan) -> None:
        if not isinstance(detected_at, datetime) or not isinstance(plan, dict):
            return
        if not plan.get("clock_in"):
            return
        try:
            overview = self.__today_overview(detected_at)
        except Exception:
            overview = None
        scheduled_quit = self.__overtime_scheduled_quit(
            detected_at.date(),
            overview,
            now=detected_at,
        )
        if not isinstance(scheduled_quit, datetime) or detected_at < scheduled_quit:
            return
        state = self.__overtime_active_state(detected_at.date())
        status = str(state.get("status") or "") if state else ""
        if status in {"skipped", "completed"}:
            return
        if status == "active":
            if not state.get("paused_at"):
                self.__start_overtime_notice_timer(show_now=False)
            self.__surface_overtime_panel(detected_at.date())
            return
        if status == "pending":
            self.__surface_overtime_panel(detected_at.date())
            return
        schedule = self.__flex_schedule_for_day(detected_at.date())
        assigned_minutes = (
            int(schedule.overtime_assigned_minutes)
            if schedule is not None
            else 0
        )
        try:
            ok, error = self.__overtime_state_store.set_pending(
                detected_at.date(),
                detected_at,
                scheduled_quit,
                assigned_minutes,
            )
        except Exception:
            ok, error = False, "state_write_exception"
        if ok:
            self.__surface_overtime_panel(detected_at.date())
        elif error:
            self.__show_panel_action_error(
                "초과근무 알림을 저장하지 못했습니다. " + str(error)
            )

    def __visible_overtime_prompt(self, now, plan=None):
        try:
            state = self.__overtime_active_state(now.date())
        except Exception:
            return None
        if not isinstance(state, dict) or state.get("status") != "pending":
            return None
        detected = str(state.get("detected_at") or "")
        scheduled = str(state.get("scheduled_quit") or "")
        try:
            detected_dt = datetime.fromisoformat(detected)
            scheduled_dt = datetime.fromisoformat(scheduled)
        except Exception:
            return None
        if detected_dt.date() != now.date():
            return None
        return WorktimeOvertimePrompt(
            detected_dt.strftime("%H:%M"),
            scheduled_dt.strftime("%H:%M"),
            int(state.get("assigned_minutes", 0)),
        )

    def __visible_overtime_state(self, now, schedule=None):
        _ = schedule
        state = self.__overtime_active_state()
        if not isinstance(state, dict) or state.get("status") != "active":
            return None
        try:
            started = datetime.fromisoformat(str(state.get("started_at") or ""))
            scheduled = datetime.fromisoformat(
                str(state.get("scheduled_quit") or "")
            )
        except Exception:
            return None
        if started.tzinfo is not None or scheduled.tzinfo is not None:
            return None
        paused = bool(state.get("paused_at"))
        elapsed = net_elapsed_seconds(state, now) // 60
        paused_minutes = paused_total_seconds(state, now) // 60
        if self.__root is not None and not paused:
            self.__start_overtime_notice_timer(show_now=False)
        return WorktimeOvertimeState(
            status="active",
            start_time=started.strftime("%H:%M"),
            elapsed_minutes=elapsed,
            scheduled_quit_time=scheduled.strftime("%H:%M"),
            assigned_minutes=int(state.get("assigned_minutes", 0)),
            paused=paused,
            paused_minutes=paused_minutes,
            auto_paused=paused and bool(state.get("pause_auto")),
            idle_autopause_enabled=bool(self.__overtime_idle_pause_enabled),
        )

    def __overtime_tooltip_lines(self) -> list[tuple[str, str | None]]:
        now = self.__lib.datetime.now()
        state = self.__overtime_active_state()
        if not isinstance(state, dict) or state.get("status") != "active":
            return []
        try:
            started = datetime.fromisoformat(str(state.get("started_at") or ""))
        except Exception:
            return []
        paused = bool(state.get("paused_at"))
        auto_paused = paused and bool(state.get("pause_auto"))
        elapsed = net_elapsed_seconds(state, now) // 60
        elapsed_text = self.__format_minutes(elapsed)
        assigned = int(state.get("assigned_minutes", 0))
        if auto_paused:
            heading = (
                f"초과근무 자동 일시정지 · 경과 {elapsed_text} · "
                f"시작 {started.strftime('%H:%M')}"
            )
        elif paused:
            heading = (
                f"초과근무 일시정지 · 경과 {elapsed_text} · "
                f"시작 {started.strftime('%H:%M')}"
            )
        else:
            heading = f"초과근무 {elapsed_text} · 시작 {started.strftime('%H:%M')}"
        lines = [
            (heading, "#166534"),
            (
                f"퇴근 예정 {str(state.get('scheduled_quit') or '')[11:16]}",
                "#6B7280",
            ),
        ]
        if assigned > 0:
            lines.append(
                (f"Flex 연장 배정 {self.__format_minutes(assigned)}", "#2563EB")
            )
        weekly = self.__weekly_limit_line(now)
        lines.append((weekly.text, weekly.color))
        if auto_paused:
            hint = "입력이 감지되면 자동으로 다시 시작합니다."
        elif paused:
            hint = "근무시간 패널에서 다시 시작을 누르세요."
        else:
            hint = "근무시간 패널에서 초과근무 종료를 누르세요."
        lines.append((hint, "#6B7280"))
        return lines

    def __start_overtime_notice_timer(self, *, show_now: bool) -> None:
        root = self.__root
        if root is None or not self.__automatic_ui_allowed():
            return
        if show_now:
            lines = self.__overtime_tooltip_lines()
            if lines:
                self.__show_tooltip(root, "초과근무 (실시간)", lines=lines, automatic=True)
        if self.__overtime_notice_after_id is not None:
            return
        generation = int(self.__overtime_notice_generation)
        automatic_generation = self.__automatic_ui_generation
        try:
            delay_ms = max(
                MIN_OVERTIME_INTERVAL_SEC * 1000,
                min(
                    MAX_OVERTIME_INTERVAL_SEC * 1000,
                    int(self.__overtime_notice_interval_sec) * 1000,
                ),
            )
        except Exception:
            delay_ms = DEFAULT_OVERTIME_NOTICE_INTERVAL_SEC * 1000

        def tick() -> None:
            if (
                generation != int(self.__overtime_notice_generation)
                or not self.__automatic_ui_allowed(automatic_generation)
            ):
                return
            self.__overtime_notice_after_id = None
            active_state = self.__overtime_active_state()
            if not isinstance(active_state, dict) or active_state.get("status") != "active":
                return
            if active_state.get("paused_at"):
                return
            lines = self.__overtime_tooltip_lines()
            if lines:
                self.__show_tooltip(root, "초과근무 (실시간)", lines=lines, automatic=True)
            self.__start_overtime_notice_timer(show_now=False)

        try:
            self.__overtime_notice_after_id = root.after(delay_ms, tick)
        except Exception:
            self.__overtime_notice_after_id = None

    def __panel_overtime_prompt_accept(self, detected_time: str) -> None:
        now = self.__lib.datetime.now()
        state = self.__overtime_active_state(now.date())
        if not isinstance(state, dict) or state.get("status") != "pending":
            return
        try:
            started = datetime.strptime(
                f"{now.date().isoformat()} {str(detected_time).strip()}",
                "%Y-%m-%d %H:%M",
            )
        except Exception:
            return
        ok, error = self.__overtime_state_store.start(now.date(), started)
        if not ok:
            self.__show_panel_action_error(str(error or "초과근무를 시작하지 못했습니다."))
            return
        self.__start_overtime_notice_timer(show_now=False)

    def __panel_overtime_prompt_edit(self, detected_time: str, start_time: str) -> bool:
        now = self.__lib.datetime.now()
        state = self.__overtime_active_state(now.date())
        if not isinstance(state, dict) or state.get("status") != "pending":
            self.__show_panel_action_error("초과근무 알림이 만료되었습니다.")
            return False
        detected = str(state.get("detected_at") or "")
        try:
            detected_dt = datetime.fromisoformat(detected)
        except Exception:
            self.__show_panel_action_error("초과근무 알림이 만료되었습니다.")
            return False
        if detected_dt.strftime("%H:%M") != str(detected_time).strip():
            self.__show_panel_action_error("초과근무 알림이 만료되었습니다.")
            return False
        try:
            started = datetime.strptime(
                f"{now.date().isoformat()} {str(start_time).strip()}",
                "%Y-%m-%d %H:%M",
            )
        except Exception:
            self.__show_panel_action_error("초과근무 시작 시간이 올바르지 않습니다.")
            return False
        if started > now:
            self.__show_panel_action_error("초과근무 시작 시간이 올바르지 않습니다.")
            return False
        ok, error = self.__overtime_state_store.start(now.date(), started)
        if not ok:
            self.__show_panel_action_error(str(error or "초과근무를 시작하지 못했습니다."))
            return False
        self.__start_overtime_notice_timer(show_now=False)
        return True

    def __panel_overtime_prompt_skip(self) -> None:
        ok, error = self.__overtime_state_store.skip()
        if not ok:
            self.__show_panel_action_error(str(error or "초과근무 알림을 닫지 못했습니다."))

    def __panel_overtime_end(self) -> None:
        now = self.__lib.datetime.now()
        state = self.__overtime_active_state()
        if not isinstance(state, dict):
            self.__show_panel_action_error("진행 중인 초과근무가 없습니다.")
            return
        try:
            started_at = datetime.fromisoformat(str(state.get("started_at") or ""))
        except Exception:
            self.__show_panel_action_error("초과근무 시작 시간이 올바르지 않습니다.")
            return
        lines = self.__overtime_tooltip_lines()
        ok, error = self.__overtime_state_store.complete(started_at.date(), now)
        if not ok:
            self.__show_panel_action_error(str(error or "초과근무를 종료하지 못했습니다."))
            return
        self.__cancel_overtime_notice_timer()
        if lines and self.__root is not None:
            self.__show_tooltip(
                self.__root,
                "초과근무 종료",
                lines=lines
                + [
                    (
                        "Flex에 등록할 때까지 패널에 보관됩니다.",
                        "#92400E",
                    )
                ],
            )
        self.__open_flex_worktime_page()

    def __panel_overtime_toggle_pause(self) -> None:
        now = self.__lib.datetime.now()
        state = self.__overtime_active_state()
        if not isinstance(state, dict) or state.get("status") != "active":
            self.__show_panel_action_error("진행 중인 초과근무가 없습니다.")
            return
        try:
            started_at = datetime.fromisoformat(str(state.get("started_at") or ""))
        except Exception:
            self.__show_panel_action_error("초과근무 시작 시간이 올바르지 않습니다.")
            return
        day = started_at.date()
        if state.get("paused_at"):
            ok, error = self.__overtime_state_store.resume(day, now)
            if not ok:
                self.__show_panel_action_error(
                    str(error or "초과근무를 다시 시작하지 못했습니다.")
                )
                return
            self.__start_overtime_notice_timer(show_now=False)
            return
        ok, error = self.__overtime_state_store.pause(day, now)
        if not ok:
            self.__show_panel_action_error(
                str(error or "초과근무를 일시정지하지 못했습니다.")
            )
            return
        self.__cancel_overtime_notice_timer()

    def __panel_overtime_idle_autopause(self) -> None:
        ok, _error = self.update_settings(
            {
                "overtime_idle_pause_enabled": not bool(
                    self.__overtime_idle_pause_enabled
                )
            }
        )
        if not ok:
            self.__show_panel_action_error(
                "자동 일시정지 설정을 바꾸지 못했습니다."
            )
            return
        self.__sync_settings_view()

    def __sync_settings_view(self) -> None:
        root = self.__root
        if root is None:
            return
        try:
            ui = getattr(root, "_ws_main_ui", None)
            view = getattr(ui, "_wrike_view", None)
            if view is None:
                return
            view.refresh_overtime_idle_settings()
        except Exception:
            pass

    def __panel_overtime_edit_start(self, start_time: str) -> bool:
        state = self.__overtime_active_state()
        if not isinstance(state, dict) or state.get("status") != "active":
            self.__show_panel_action_error("진행 중인 초과근무가 없습니다.")
            return False
        try:
            started_at = datetime.fromisoformat(str(state.get("started_at") or ""))
        except Exception:
            self.__show_panel_action_error("초과근무 시작 시간이 올바르지 않습니다.")
            return False
        try:
            edited = datetime.strptime(
                f"{started_at.date().isoformat()} {str(start_time).strip()}",
                "%Y-%m-%d %H:%M",
            )
        except Exception:
            self.__show_panel_action_error("초과근무 시작 시간이 올바르지 않습니다.")
            return False
        ok, error = self.__overtime_state_store.update_started(
            started_at.date(), edited
        )
        if not ok:
            self.__show_panel_action_error(
                str(error or "초과근무 시작 시간을 수정하지 못했습니다.")
            )
            return False
        return True

    def __flex_pending_records(self) -> tuple:
        try:
            days = self.__overtime_state_store.flex_pending_days()
        except Exception:
            return ()
        records: list[WorktimeFlexPendingRecord] = []
        for key in days:
            entry = self.__overtime_state_store.get(key)
            if not isinstance(entry, dict):
                continue
            try:
                day = datetime.strptime(key, "%Y-%m-%d").date()
                started = datetime.fromisoformat(str(entry.get("started_at") or ""))
                ended = datetime.fromisoformat(str(entry.get("ended_at") or ""))
            except Exception:
                continue
            net_minutes = max(0, net_elapsed_seconds(entry, ended) // 60)
            weekday = self.__time_log_weekday_labels[day.weekday()]
            end_time = (
                "24:00"
                if ended.date() == day + timedelta(days=1)
                and (ended.hour, ended.minute, ended.second) == (0, 0, 0)
                else ended.strftime("%H:%M")
            )
            records.append(
                WorktimeFlexPendingRecord(
                    date_key=key,
                    label=f"{day.strftime('%m/%d')} {weekday}",
                    start_time=started.strftime("%H:%M"),
                    end_time=end_time,
                    net_minutes=net_minutes,
                )
            )
        return tuple(records)

    def __panel_flex_open(self) -> None:
        self.__open_flex_worktime_page()

    def __panel_flex_pending_done(self, date_key: str) -> None:
        try:
            ok, error = self.__overtime_state_store.mark_flex_registered(date_key)
        except Exception:
            ok, error = False, "state_write_exception"
        if not ok:
            self.__show_panel_action_error(
                str(error or "Flex 등록 완료 처리를 하지 못했습니다.")
            )

    def __panel_flex_pending_edit(
        self,
        date_key: str,
        start_time: str,
        end_time: str,
    ) -> bool:
        try:
            day = datetime.strptime(str(date_key).strip(), "%Y-%m-%d").date()
            started = datetime.strptime(
                f"{day.isoformat()} {str(start_time).strip()}",
                "%Y-%m-%d %H:%M",
            )
            end_text = str(end_time).strip()
            if end_text == "24:00":
                ended = datetime.combine(
                    day + timedelta(days=1), datetime.min.time()
                )
            else:
                ended = datetime.strptime(
                    f"{day.isoformat()} {end_text}",
                    "%Y-%m-%d %H:%M",
                )
        except Exception:
            self.__show_panel_action_error("초과근무 기록 시간이 올바르지 않습니다.")
            return False
        try:
            ok, error = self.__overtime_state_store.update_completed(
                day, started, ended
            )
        except Exception:
            ok, error = False, "state_write_exception"
        if not ok:
            self.__show_panel_action_error(
                str(error or "초과근무 기록을 수정하지 못했습니다.")
            )
            return False
        return True

    def __cancel_monitor_after(self) -> None:
        root = self.__root
        after_id = self.__monitor_after_id
        self.__monitor_after_id = None
        if root is None or after_id is None:
            return
        try:
            root.after_cancel(after_id)
        except Exception:
            pass
        return

    def stop_background(self) -> None:
        self.__background_active = False
        self.__lifecycle_generation += 1
        self.__stop_automatic_ui()
        self.__cancel_ical_after()
        self.__ical_fetch_running = False
        self.__cancel_vacation_ical_after()
        self.__cancel_flex_after()
        with self.__flex_schedule_lock:
            self.__flex_sync_generation += 1
            self.__flex_sync_running = False
            # A follow-up for a window event of this run must not replay
            # after a restart.
            self.__flex_resync_pending = ""
            self.__flex_resync_pending_automatic_generation = None
        # Nothing reads Flex while stopped, so the app's login window would
        # promise a sync that never comes.
        self.__close_flex_login_window()
        self.__cancel_google_calendar_oauth()
        with self.__vacation_ical_lock:
            self.__vacation_ical_generation += 1
            if self.__google_calendar_disconnect_owner is None:
                self.__vacation_ical_fetch_owner = None
        with self.__timelog_snapshot_lock:
            self.__timelog_refresh_generation += 1
            self.__timelog_refresh_running = False
            self.__timelog_refresh_running_generation = None
            self.__timelog_day_details = ()
            self.__timelog_day_details_generation = 0
            self.__timelog_title_cache = {}
            self.__timelog_title_lookup_inflight.clear()
        return

    def on_session_unlock(self) -> None:
        watcher = self.__activity_watcher
        if watcher is not None:
            try:
                watcher.reset_baseline()
            except Exception:
                pass
        panel = self.__worktime_panel
        if panel is not None:
            try:
                if panel.is_visible():
                    self.__request_timelog_snapshot_refresh(force=False)
            except Exception:
                pass
        try:
            self.__on_break_return_unlock()
        except Exception as exc:
            self.__log_exception("break return unlock check failed", exc)
        return

    def shutdown(self) -> None:
        self.stop_background()
        self.__close_flex_browser_worker()
        root = self.__root
        after_id = self.__ui_after_id
        self.__ui_after_id = None
        self.__ui_pump_started = False
        if root is not None and after_id is not None:
            try:
                root.after_cancel(after_id)
            except Exception:
                pass
        panel = self.__worktime_panel
        self.__worktime_panel = None
        self.__worktime_panel_root = None
        if panel is not None:
            try:
                panel.destroy()
            except Exception:
                pass
        self.__activity_watcher = None
        self.__root = None
        return

    def __restart_monitor(self) -> None:
        root = self.__root
        if root is None:
            return
        self.__cancel_monitor_after()
        if not self.__background_active or not self.__monitor_enabled:
            return
        self.__schedule_monitor_tick(root, initial_delay_sec=2.0)
        return

    def __schedule_monitor_tick(self, root, initial_delay_sec: float | None = None) -> None:
        if (
            root is None
            or not self.__background_active
            or not self.__monitor_enabled
        ):
            return
        delay_sec = initial_delay_sec if initial_delay_sec is not None else self.__monitor_interval_sec
        try:
            delay_ms = int(max(5.0, float(delay_sec)) * 1000)
        except Exception:
            delay_ms = int(max(5.0, float(self.__monitor_interval_sec)) * 1000)
        try:
            generation = self.__automatic_ui_generation
            self.__monitor_after_id = root.after(
                delay_ms,
                lambda: self.__monitor_tick()
                if self.__automatic_ui_allowed(generation)
                else None,
            )
        except Exception:
            self.__monitor_after_id = None
        return

    def __monitor_tick(self) -> None:
        root = self.__root
        if (
            root is None
            or not self.__background_active
            or not self.__monitor_enabled
        ):
            return
        if self.__monitor_running:
            self.__schedule_monitor_tick(root)
            return

        self.__monitor_running = True
        try:
            self.__request_timelog_snapshot_refresh(force=True)
        finally:
            self.__monitor_running = False
            if root is self.__root and self.__background_active:
                self.__schedule_monitor_tick(root)
        return

    def __update_monitor_from_snapshot(self, snapshot) -> None:
        root = self.__root
        if (
            root is None
            or not self.__background_active
            or not self.__monitor_enabled
            or snapshot.state is not TimelogSnapshotState.FRESH
            or not snapshot.has_last_good_data
        ):
            return
        total_minutes = snapshot.total_recorded_minutes
        if total_minutes is None:
            return
        current_total = int(total_minutes)
        previous_total = self.__monitor_last_total_minutes
        if previous_total is None or current_total <= int(previous_total):
            self.__monitor_last_total_minutes = current_total
            return
        try:
            if self.__show_activity_panel() is True:
                self.__monitor_last_total_minutes = current_total
        except Exception as exc:
            self.__log_exception("monitor snapshot notification failed", exc)
        return

    def __finish_monitor_worker(
        self,
        root,
        next_total_minutes: int | None,
        tooltip_lines: list[tuple[str, str | None]] | None,
        lifecycle_generation: int | None = None,
    ) -> None:
        target_generation = (
            int(self.__lifecycle_generation)
            if lifecycle_generation is None
            else int(lifecycle_generation)
        )
        if (
            target_generation != int(self.__lifecycle_generation)
            or not self.__automatic_ui_allowed()
            or root is not self.__root
        ):
            return
        if next_total_minutes is not None:
            self.__monitor_last_total_minutes = int(next_total_minutes)
        if tooltip_lines:
            self.__show_tooltip(root, "", lines=tooltip_lines, automatic=True)
        self.__monitor_running = False
        self.__schedule_monitor_tick(root)
        return

    # ------------------------------------------------------------------
    # Authoritative realtime snapshot and weekly quick panel
    # ------------------------------------------------------------------

    def __timelog_refresh_interval(self) -> timedelta:
        try:
            seconds = max(5.0, float(self.__monitor_interval_sec))
        except Exception:
            seconds = 5.0
        return timedelta(seconds=seconds)

    def __safe_timelog_error_code(self, value) -> str:
        code = str(value or "request_failed").strip().lower()
        allowed = {
            "api_token_missing",
            "auth_failed",
            "contact_not_found",
            "request_failed",
            "api_request_failed",
            "invalid_response",
            "pagination_cycle",
            "pagination_limit",
            "week_dates_empty",
        }
        return code if code in allowed else "request_failed"

    def get_timelog_snapshot(self):
        with self.__timelog_snapshot_lock:
            return self.__timelog_snapshot

    def __get_timelog_snapshot(self):
        return self.get_timelog_snapshot()

    def __snapshot_for_now(self, now):
        with self.__timelog_snapshot_lock:
            snapshot = self.__timelog_snapshot
            if (
                snapshot.state is TimelogSnapshotState.FRESH
                and snapshot.has_last_good_data
            ):
                try:
                    classified = apply_stale_threshold(
                        snapshot,
                        now=now,
                        stale_after=self.__timelog_refresh_interval(),
                    )
                except Exception:
                    classified = snapshot
                if classified is not snapshot:
                    self.__timelog_snapshot = classified
                    snapshot = classified
                    if self.__timelog_last_good is not None:
                        self.__timelog_last_good = classified
            return snapshot

    def __panel_day_details(self, snapshot, week_days: list) -> tuple[TimelogDayDetails, ...]:
        """Return only details proved to correspond to the rendered aggregate."""

        date_keys = tuple(day.isoformat() for day in week_days)
        with self.__timelog_snapshot_lock:
            details = self.__timelog_day_details
            detail_generation = self.__timelog_day_details_generation
        if (
            detail_generation
            and int(detail_generation) <= int(snapshot.generation)
            and len(details) == len(date_keys)
            and {item.date_key for item in details} == set(date_keys)
        ):
            by_date = {item.date_key: item for item in details}
            try:
                if all(
                    by_date[key].total_minutes
                    == int(snapshot.recorded_minutes_for(datetime.strptime(key, "%Y-%m-%d").date()) or 0)
                    for key in date_keys
                ):
                    return tuple(by_date[key] for key in date_keys)
            except Exception:
                pass
        state = "loading" if snapshot.state is TimelogSnapshotState.LOADING else "unavailable"
        return tuple(
            TimelogDayDetails(key, state, 0)
            for key in date_keys
        )

    def __request_timelog_snapshot_refresh(
        self,
        force: bool = False,
        *,
        revalidate_titles: bool = False,
    ):
        root = self.__root
        if root is None or not self.__background_active:
            return None
        now = self.__lib.datetime.now()
        interval = self.__timelog_refresh_interval()
        token = str(self.__wrike_api_token_session or "").strip()
        account_fingerprint = self.__timelog_token_fingerprint(token)
        week_dates = self.__get_week_dates()
        lifecycle_generation = int(self.__lifecycle_generation)
        automatic_generation = self.__automatic_ui_generation

        with self.__timelog_snapshot_lock:
            if self.__timelog_refresh_running:
                return None
            previous_request = self.__timelog_last_refresh_requested_at
            if not force and previous_request is not None:
                try:
                    if timedelta(0) <= now - previous_request < interval:
                        return None
                except Exception:
                    pass
            self.__timelog_refresh_generation += 1
            generation = int(self.__timelog_refresh_generation)
            self.__timelog_last_refresh_requested_at = now
            last_good = self.__timelog_last_good
            if not token:
                error_code = "api_token_missing"
                if last_good is not None:
                    self.__timelog_snapshot = error_from_last_good(
                        last_good,
                        generation=generation,
                        error_code=error_code,
                    )
                else:
                    self.__timelog_snapshot = make_error_snapshot(
                        generation=generation,
                        error_code=error_code,
                    )
                return generation
            if last_good is not None:
                self.__timelog_snapshot = loading_from_last_good(
                    last_good,
                    generation=generation,
                )
            else:
                self.__timelog_snapshot = make_loading_snapshot(
                    generation=generation
                )
            self.__timelog_refresh_running = True
            self.__timelog_refresh_running_generation = generation

        try:
            thread = threading.Thread(
                target=lambda: self.__run_timelog_snapshot_refresh(
                    generation,
                    token,
                    account_fingerprint,
                    week_dates,
                    root,
                    lifecycle_generation,
                    bool(revalidate_titles),
                    automatic_generation,
                ),
                daemon=True,
            )
            thread.start()
        except Exception:
            self.__apply_timelog_snapshot_result(
                generation,
                account_fingerprint=account_fingerprint,
                error_code="request_failed",
            )
        return generation

    def __run_timelog_snapshot_refresh(
        self,
        generation: int,
        token: str,
        account_fingerprint: str,
        week_dates: list,
        root,
        lifecycle_generation: int,
        force_title_refresh: bool,
        automatic_generation: int | None = None,
    ) -> None:
        if automatic_generation is None:
            automatic_generation = self.__automatic_ui_generation
        fresh_snapshot = None
        day_details = None
        error_code = None
        try:
            contact_id, display_name, contact_error = self.__resolve_contact_identity(
                token
            )
            if contact_error or not contact_id:
                error_code = self.__safe_timelog_error_code(
                    contact_error or "contact_not_found"
                )
            else:
                timelogs, query_error = self.__query_authoritative_timelogs_week(
                    token,
                    contact_id,
                    week_dates,
                )
                if query_error or timelogs is None:
                    error_code = self.__safe_timelog_error_code(query_error)
                else:
                    aggregated = self.__aggregate_timelogs(timelogs, week_dates)
                    days = tuple(
                        TimelogDay(
                            date=item["date"].date(),
                            recorded_minutes=max(0, int(item.get("minutes", 0))),
                        )
                        for item in aggregated
                    )
                    fresh_snapshot = make_fresh_snapshot(
                        days=days,
                        display_name=str(display_name or "내 계정"),
                        fetched_at=self.__lib.datetime.now(),
                        generation=int(generation),
                        partial=False,
                    )
                    day_details = self.__build_timelog_day_details(
                        timelogs,
                        week_dates,
                    )
        except Exception as exc:
            self.__log_exception("authoritative timelog refresh failed", exc)
            error_code = "request_failed"
        if error_code is not None:
            # The next result is written even if it equals the last one, so
            # the log shows when reading Wrike recovered.
            self.__authoritative_timelog_logged = None

        def apply_result() -> None:
            if lifecycle_generation != int(self.__lifecycle_generation):
                return
            self.__apply_timelog_snapshot_result(
                generation,
                snapshot=fresh_snapshot,
                day_details=day_details,
                account_fingerprint=account_fingerprint,
                error_code=error_code,
                force_title_refresh=force_title_refresh,
                automatic_generation=automatic_generation,
            )

        if not self.__ui_safe(root, apply_result):
            with self.__timelog_snapshot_lock:
                if (
                    int(generation) == int(self.__timelog_refresh_generation)
                    and self.__timelog_refresh_running_generation
                    == int(generation)
                ):
                    self.__timelog_refresh_running = False
                    self.__timelog_refresh_running_generation = None
        return

    def __apply_timelog_snapshot_result(
        self,
        generation: int,
        snapshot=None,
        day_details: tuple[TimelogDayDetails, ...] | None = None,
        account_fingerprint: str | None = None,
        error_code: str | None = None,
        force_title_refresh: bool = False,
        automatic_generation: int | None = None,
    ) -> bool:
        save_snapshot = None
        save_fingerprint = ""
        notify_snapshot = None
        title_lookup_ids: tuple[str, ...] = ()
        with self.__timelog_snapshot_lock:
            if int(generation) != int(self.__timelog_refresh_generation):
                return False
            if self.__timelog_refresh_running_generation not in {None, int(generation)}:
                return False
            if snapshot is not None:
                captured_fingerprint = str(account_fingerprint or "").strip().lower()
                current_fingerprint = self.__timelog_token_fingerprint(
                    self.__wrike_api_token_session
                )
                if (
                    len(captured_fingerprint) != 64
                    or any(
                        character not in "0123456789abcdef"
                        for character in captured_fingerprint
                    )
                    or captured_fingerprint != current_fingerprint
                ):
                    return False
            self.__timelog_refresh_running = False
            self.__timelog_refresh_running_generation = None
            if snapshot is not None:
                if (
                    snapshot.generation != int(generation)
                    or snapshot.state is not TimelogSnapshotState.FRESH
                    or not snapshot.has_last_good_data
                    or snapshot.partial
                ):
                    error_code = "invalid_response"
                    snapshot = None
            if (
                snapshot is not None
                and day_details is not None
                and not self.__detail_days_match_snapshot(day_details, snapshot)
            ):
                error_code = "invalid_response"
                snapshot = None
            if snapshot is not None:
                self.__timelog_snapshot = snapshot
                self.__timelog_last_good = snapshot
                save_snapshot = snapshot
                save_fingerprint = str(account_fingerprint)
                notify_snapshot = snapshot
                self.__timelog_day_details = day_details or ()
                self.__timelog_day_details_generation = int(generation)
                title_cache_now = self.__lib.datetime.now()
                title_lookup_ids = tuple(
                    sorted(
                        {
                            row.task_id
                            for detail in self.__timelog_day_details
                            for row in detail.rows
                            if row.task_id
                            and not self.__timelog_title_cache_is_fresh(
                                row.task_id,
                                title_cache_now,
                                force=bool(force_title_refresh),
                                cache=self.__timelog_title_cache,
                            )
                            and (
                                bool(force_title_refresh)
                                or row.task_id
                                not in self.__timelog_title_lookup_inflight
                            )
                        }
                    )
                )
            else:
                safe_error = self.__safe_timelog_error_code(error_code)
                last_good = self.__timelog_last_good
                if last_good is not None:
                    self.__timelog_snapshot = error_from_last_good(
                        last_good,
                        generation=int(generation),
                        error_code=safe_error,
                    )
                else:
                    self.__timelog_snapshot = make_error_snapshot(
                        generation=int(generation),
                        error_code=safe_error,
                    )
        if save_snapshot is not None:
            try:
                self.__timelog_snapshot_store.save(
                    save_snapshot,
                    account_fingerprint=save_fingerprint,
                )
            except Exception as exc:
                self.__log_exception("timelog cache save failed", exc)
        if notify_snapshot is not None:
            if self.__automatic_ui_allowed(automatic_generation):
                self.__update_monitor_from_snapshot(notify_snapshot)
            self.__start_timelog_title_lookup(
                generation,
                str(account_fingerprint or ""),
                title_lookup_ids,
                force=bool(force_title_refresh),
            )
        return True

    @staticmethod
    def __timelog_title_cache_is_fresh(
        task_id: str,
        now: datetime,
        *,
        force: bool,
        cache: dict[str, tuple[str, str, datetime]] | None = None,
    ) -> bool:
        if force or cache is None:
            return False
        entry = cache.get(task_id)
        if entry is None or len(entry) != 3:
            return False
        state, _title, fetched_at = entry
        if state in {"ready", "missing"}:
            ttl = timedelta(minutes=5)
        elif state == "unavailable":
            ttl = timedelta(minutes=1)
        else:
            return False
        try:
            return timedelta(0) <= now - fetched_at < ttl
        except Exception:
            return False

    def __build_timelog_day_details(
        self,
        timelogs: list[dict],
        week_dates: list,
    ) -> tuple[TimelogDayDetails, ...]:
        """Create one session-only detail object for every displayed day."""

        day_keys = []
        for value in week_dates:
            try:
                day_keys.append(value.date().isoformat())
            except Exception as exc:
                raise ValueError("week_dates must contain dates") from exc
        if len(day_keys) != 7 or len(set(day_keys)) != 7:
            raise ValueError("week_dates must contain one canonical week")
        with self.__timelog_snapshot_lock:
            title_cache = dict(self.__timelog_title_cache)
        rows_by_date: dict[str, list[TimelogDetailRow]] = {
            key: [] for key in day_keys
        }
        for item in timelogs:
            if type(item) is not dict:
                continue
            date_key = str(item.get("trackedDate") or "")
            if date_key not in rows_by_date:
                continue
            raw_id = item.get("id")
            if type(raw_id) is not str or not raw_id.strip():
                continue
            raw_task_id = item.get("taskId")
            task_id = raw_task_id.strip() if type(raw_task_id) is str else ""
            raw_comment = item.get("comment")
            comment = raw_comment if type(raw_comment) is str else ""
            try:
                if "_authoritative_minutes" in item:
                    minutes = int(item.get("_authoritative_minutes"))
                elif type(item.get("minutes")) in {int, float}:
                    minutes = int(round(float(item["minutes"])))
                elif type(item.get("hours")) in {int, float}:
                    minutes = int(round(float(item["hours"]) * 60.0))
                else:
                    continue
            except (TypeError, ValueError):
                continue
            cache_entry = title_cache.get(task_id)
            cached_state = cache_entry[0] if cache_entry is not None else "loading"
            cached_title = cache_entry[1] if cache_entry is not None else ""
            if not task_id:
                cached_state = "ready"
            rows_by_date[date_key].append(
                TimelogDetailRow(
                    date_key=date_key,
                    timelog_id=raw_id.strip(),
                    task_id=task_id,
                    minutes=max(0, minutes),
                    comment=comment,
                    task_title=cached_title if cached_state == "ready" else "",
                    title_state=cached_state,
                )
            )
        return tuple(
            TimelogDayDetails(
                date_key=key,
                state="available",
                total_minutes=sum(row.minutes for row in rows_by_date[key]),
                rows=tuple(rows_by_date[key]),
            )
            for key in day_keys
        )

    @staticmethod
    def __detail_days_match_snapshot(day_details, snapshot) -> bool:
        if not isinstance(day_details, tuple) or len(day_details) != len(snapshot.days):
            return False
        expected = {
            item.date.isoformat(): int(item.recorded_minutes)
            for item in snapshot.days
        }
        actual = {detail.date_key: detail for detail in day_details}
        return (
            len(actual) == len(day_details)
            and set(actual) == set(expected)
            and all(
                detail.state == "available"
                and detail.total_minutes == expected[detail.date_key]
                for detail in day_details
            )
        )

    def __start_timelog_title_lookup(
        self,
        generation: int,
        account_fingerprint: str,
        task_ids: tuple[str, ...],
        *,
        force: bool = False,
    ) -> None:
        if not task_ids:
            return
        root = self.__root
        token = str(self.__wrike_api_token_session or "").strip()
        if root is None or not token:
            return
        with self.__timelog_snapshot_lock:
            if str(account_fingerprint).lower() != self.__timelog_token_fingerprint(
                self.__wrike_api_token_session
            ):
                return
            now = self.__lib.datetime.now()
            requested_ids = tuple(
                dict.fromkeys(
                    task_id
                    for task_id in task_ids
                    if (
                        type(task_id) is str
                        and task_id
                        and (
                            bool(force)
                            or task_id not in self.__timelog_title_lookup_inflight
                        )
                        and not self.__timelog_title_cache_is_fresh(
                            task_id,
                            now,
                            force=bool(force),
                            cache=self.__timelog_title_cache,
                        )
                    )
                )
            )
            if not requested_ids:
                return
            self.__timelog_title_lookup_sequence += 1
            lookup_id = int(self.__timelog_title_lookup_sequence)
            self.__timelog_title_lookup_inflight.update(
                {task_id: lookup_id for task_id in requested_ids}
            )
        lifecycle_generation = int(self.__lifecycle_generation)

        def run_lookup() -> None:
            titles = self.__query_task_titles(token, requested_ids)

            def apply_result() -> None:
                if lifecycle_generation != int(self.__lifecycle_generation):
                    return
                self.__apply_timelog_title_lookup(
                    generation,
                    account_fingerprint,
                    requested_ids,
                    titles,
                    lookup_id=lookup_id,
                )

            if not self.__ui_safe(root, apply_result):
                with self.__timelog_snapshot_lock:
                    for task_id in requested_ids:
                        if self.__timelog_title_lookup_inflight.get(task_id) == lookup_id:
                            self.__timelog_title_lookup_inflight.pop(task_id, None)

        try:
            threading.Thread(target=run_lookup, daemon=True).start()
        except Exception:
            with self.__timelog_snapshot_lock:
                for task_id in requested_ids:
                    if self.__timelog_title_lookup_inflight.get(task_id) == lookup_id:
                        self.__timelog_title_lookup_inflight.pop(task_id, None)

    def __query_task_titles(
        self,
        token: str,
        task_ids: tuple[str, ...],
    ) -> dict[str, str] | None:
        """Resolve titles in bounded /tasks/{ids} batches off the Tk thread."""

        unique_ids = tuple(dict.fromkeys(
            value.strip() for value in task_ids if type(value) is str and value.strip()
        ))
        if not unique_ids:
            return {}
        resolved: dict[str, str] = {}
        for start in range(0, len(unique_ids), 100):
            batch = unique_ids[start:start + 100]
            encoded = ",".join(urllib.parse.quote(value, safe="") for value in batch)
            payload = self.__api_get_json(
                f"{self.__wrike_api_base}/tasks/{encoded}",
                token,
            )
            if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                return None
            for item in payload["data"]:
                if not isinstance(item, dict):
                    continue
                task_id = item.get("id")
                title = item.get("title")
                if (
                    type(task_id) is str
                    and task_id in batch
                    and type(title) is str
                    and title.strip()
                ):
                    resolved[task_id] = title.strip()
        return resolved

    def __apply_timelog_title_lookup(
        self,
        generation: int,
        account_fingerprint: str,
        requested_ids: tuple[str, ...],
        titles: dict[str, str] | None,
        *,
        lookup_id: int | None = None,
    ) -> bool:
        """Apply a current-account title response to retained matching details."""

        with self.__timelog_snapshot_lock:
            if (
                str(account_fingerprint).lower()
                != self.__timelog_token_fingerprint(self.__wrike_api_token_session)
            ):
                return False
            safe_ids = tuple(
                value
                for value in requested_ids
                if (
                    type(value) is str
                    and value
                    and (
                        lookup_id is None
                        or self.__timelog_title_lookup_inflight.get(value) == lookup_id
                    )
                )
            )
            if lookup_id is not None:
                for value in requested_ids:
                    if self.__timelog_title_lookup_inflight.get(value) == lookup_id:
                        self.__timelog_title_lookup_inflight.pop(value, None)
            current_ids = {
                row.task_id
                for detail in self.__timelog_day_details
                for row in detail.rows
                if row.task_id
            }
            safe_ids = tuple(value for value in safe_ids if value in current_ids)
            if not safe_ids:
                return False
            if titles is None:
                updates = {value: ("unavailable", "") for value in safe_ids}
            else:
                updates = {
                    value: ("ready", titles[value])
                    if value in titles else ("missing", "")
                    for value in safe_ids
                }
            fetched_at = self.__lib.datetime.now()
            self.__timelog_title_cache.update(
                {
                    task_id: (state, title, fetched_at)
                    for task_id, (state, title) in updates.items()
                }
            )
            self.__timelog_day_details = tuple(
                TimelogDayDetails(
                    date_key=detail.date_key,
                    state=detail.state,
                    total_minutes=detail.total_minutes,
                    rows=tuple(
                        TimelogDetailRow(
                            date_key=row.date_key,
                            timelog_id=row.timelog_id,
                            task_id=row.task_id,
                            minutes=row.minutes,
                            comment=row.comment,
                            task_title=updates.get(
                                row.task_id,
                                (row.title_state, row.task_title),
                            )[1],
                            title_state=updates.get(
                                row.task_id,
                                (row.title_state, row.task_title),
                            )[0],
                        )
                        for row in detail.rows
                    ),
                )
                for detail in self.__timelog_day_details
            )
        return True

    def __refresh_visible_panel_if_due(self, now, snapshot) -> None:
        if not self.__background_active:
            return
        panel = self.__worktime_panel
        if panel is None:
            return
        try:
            if not panel.is_visible():
                return
        except Exception:
            return
        with self.__timelog_snapshot_lock:
            if self.__timelog_refresh_running:
                return
            requested_at = self.__timelog_last_refresh_requested_at
        references = [
            value
            for value in (snapshot.fetched_at, requested_at)
            if value is not None
        ]
        reference = max(references) if references else None
        due = reference is None
        if reference is not None:
            try:
                due = now - reference >= self.__timelog_refresh_interval()
            except Exception:
                due = True
        if due:
            self.__request_timelog_snapshot_refresh(force=False)
        return

    def __worktime_panel_idle_timeout_ms(self) -> int:
        try:
            return max(1200, int(self.__tooltip_duration_ms))
        except Exception:
            return 1200

    def __sync_worktime_panel_idle_timeout(self, panel=None) -> None:
        target = self.__worktime_panel if panel is None else panel
        setter = getattr(target, "set_idle_timeout_ms", None)
        if not callable(setter):
            return
        try:
            setter(self.__worktime_panel_idle_timeout_ms())
        except Exception:
            pass
        return

    def __ensure_worktime_panel(self, root):
        if root is None:
            return None
        panel = self.__worktime_panel
        if panel is not None and self.__worktime_panel_root is root:
            self.__sync_worktime_panel_idle_timeout(panel)
            return panel
        if panel is not None:
            try:
                panel.destroy()
            except Exception:
                pass
        try:
            panel = WorktimeQuickPanel(
                root,
                self.__build_worktime_panel_model,
                refresh=self.__panel_refresh,
                clock_in_now=self.__panel_clock_in_now,
                edit_clock_in=self.__panel_edit_clock_in,
                edit_plan=self.__panel_save_target_minutes,
                edit_manual_break=self.__panel_edit_manual_break,
                toggle_break=self.__panel_toggle_break,
                open_settings=self.__open_settings_tab,
                prompt_accept=self.__panel_prompt_accept,
                prompt_edit=self.__panel_prompt_edit,
                prompt_snooze=self.__panel_prompt_snooze,
                prompt_skip=self.__panel_prompt_skip,
                overtime_prompt_accept=self.__panel_overtime_prompt_accept,
                overtime_prompt_skip=self.__panel_overtime_prompt_skip,
                overtime_end=self.__panel_overtime_end,
                overtime_toggle_pause=self.__panel_overtime_toggle_pause,
                overtime_edit_start=self.__panel_overtime_edit_start,
                overtime_prompt_edit=self.__panel_overtime_prompt_edit,
                overtime_idle_autopause=self.__panel_overtime_idle_autopause,
                flex_open=self.__panel_flex_open,
                flex_pending_edit=self.__panel_flex_pending_edit,
                flex_pending_done=self.__panel_flex_pending_done,
                break_return_accept=self.__panel_break_return_accept,
                break_return_edit=self.__panel_break_return_edit,
                break_return_keep=self.__panel_break_return_keep,
                idle_timeout_ms=self.__worktime_panel_idle_timeout_ms(),
            )
        except Exception:
            return None
        self.__worktime_panel = panel
        self.__worktime_panel_root = root
        return panel

    def __plan_for_date(self, target_day) -> dict:
        try:
            plan = self.get_workday_plan(target_day)
        except Exception:
            plan = {
                "date": target_day.isoformat(),
                "target_net_minutes": self.__default_workday_target_minutes(),
                "clock_in": None,
                "explicit": False,
            }
        explicit = bool(plan.get("explicit", False))
        flex_schedule = self.__flex_schedule_for_day(target_day)
        if explicit:
            try:
                target = max(0, min(1440, int(plan.get("target_net_minutes", 0))))
            except Exception:
                target = 0
            if flex_schedule is not None:
                target = max(
                    0,
                    min(
                        1440,
                        int(flex_schedule.regular_work_minutes)
                        + int(flex_schedule.leave_minutes),
                    ),
                )
            return {
                "date": target_day.isoformat(),
                "target_net_minutes": int(target),
                "clock_in": plan.get("clock_in"),
                "explicit": True,
                "source": "local",
                "flex_schedule": flex_schedule,
            }
        if flex_schedule is not None:
            actual_start = flex_schedule.actual_start
            return {
                "date": target_day.isoformat(),
                "target_net_minutes": max(
                    0,
                    min(1440, int(flex_schedule.target_minutes)),
                ),
                "clock_in": (
                    actual_start.strftime("%H:%M")
                    if isinstance(actual_start, datetime)
                    else None
                ),
                "explicit": False,
                "source": "flex",
                "flex_schedule": flex_schedule,
            }
        target = (
            self.__default_workday_target_minutes()
            if int(target_day.weekday()) < 5
            else 0
        )
        return {
            "date": target_day.isoformat(),
            "target_net_minutes": int(target),
            "clock_in": plan.get("clock_in"),
            "explicit": explicit,
            "source": "default",
            "flex_schedule": None,
        }

    @staticmethod
    def __calculation_only_vacation_result(result) -> dict:
        source = result if isinstance(result, dict) else {}
        try:
            event_count = max(0, int(source.get("event_count", 0)))
        except Exception:
            event_count = 0
        intervals = []
        for span in source.get("intervals") or []:
            try:
                start, end = span
            except Exception:
                continue
            if isinstance(start, datetime) and isinstance(end, datetime):
                intervals.append((start, end))
        return {
            "calendar_matched": source.get("calendar_matched") is True,
            "all_day": source.get("all_day") is True,
            "intervals": intervals,
            "event_count": event_count,
        }

    def __vacation_result_for_date(self, target_day) -> dict:
        result = self.__vacation_ical_result_for_date(target_day)
        return self.__merge_flex_leave_vacation(result, target_day)

    def __merge_flex_leave_vacation(self, result, target_day) -> dict:
        merged = dict(result) if isinstance(result, dict) else {}
        schedule = self.__flex_schedule_for_day(target_day)
        if not isinstance(schedule, FlexDaySchedule):
            return merged
        intervals = list(merged.get("intervals") or [])
        for span in getattr(schedule, "leave_intervals", ()) or ():
            try:
                start, end = span
            except Exception:
                continue
            if (
                isinstance(start, datetime)
                and isinstance(end, datetime)
                and end > start
            ):
                intervals.append((start, end))
        merged["intervals"] = intervals
        merged["leave_minutes"] = max(
            0, int(getattr(schedule, "leave_minutes", 0) or 0)
        )
        if getattr(schedule, "leave_all_day", False):
            merged["all_day"] = True
        return merged

    def __vacation_ical_result_for_date(self, target_day) -> dict:
        try:
            cache_key = target_day.isoformat()
        except Exception:
            return {
                "availability_state": "error",
                "available": False,
                "automatic_prompt_allowed": False,
                "using_last_good": False,
                "error_code": VACATION_ERROR_FETCH_FAILED,
            }
        provider, secret_present, configuration, _fingerprint = (
            self.__active_vacation_configuration()
        )
        with self.__vacation_ical_lock:
            state = str(self.__vacation_ical_state or "error").strip().lower()
            if state not in VACATION_STATES:
                state = "error"
            calendar = self.__vacation_ical_calendar
            last_error = str(self.__vacation_ical_last_error or "").strip()
            if self.__vacation_ical_week_cache_calendar is not calendar:
                self.__vacation_ical_week_cache_calendar = calendar
                self.__vacation_ical_week_cache = {}
            cached = self.__vacation_ical_week_cache.get(cache_key)

        authorizing = provider == "google_oauth" and state == "authorizing"
        if not secret_present and not authorizing:
            state = "unconfigured"
        elif secret_present and configuration is None and not authorizing:
            state = "error"
            last_error = VACATION_ERROR_SECRET_UNAVAILABLE
        has_last_good = self.__vacation_calendar_has_last_good(target_day)
        available = state == "unconfigured" or has_last_good
        metadata = {
            "availability_state": state,
            "available": available,
            "automatic_prompt_allowed": state in {"unconfigured", "fresh"},
            "using_last_good": bool(has_last_good and state in {"stale", "error"}),
            "error_code": last_error if state == "error" else "",
        }
        if state == "unconfigured":
            return {
                **metadata,
                "calendar_matched": True,
                "all_day": False,
                "intervals": [],
                "event_count": 0,
            }
        if not has_last_good:
            return metadata
        if isinstance(cached, dict):
            return {**cached, **metadata}
        try:
            result = vacation_events_for_day(
                calendar,
                VACATION_EXPECTED_CALENDAR_NAME,
                target_day,
            )
        except Exception:
            return {
                **metadata,
                "availability_state": "error",
                "available": False,
                "automatic_prompt_allowed": False,
                "using_last_good": False,
                "error_code": VACATION_ERROR_FETCH_FAILED,
            }
        normalized = self.__calculation_only_vacation_result(result)
        with self.__vacation_ical_lock:
            if calendar is not self.__vacation_ical_calendar:
                return {
                    "availability_state": "loading",
                    "available": False,
                    "automatic_prompt_allowed": False,
                    "using_last_good": False,
                    "error_code": "",
                }
            if self.__vacation_ical_week_cache_calendar is not calendar:
                self.__vacation_ical_week_cache_calendar = calendar
                self.__vacation_ical_week_cache = {}
            self.__vacation_ical_week_cache[cache_key] = dict(normalized)
        return {**normalized, **metadata}

    def __vacation_break_intervals(self, vacation) -> list[BreakInterval]:
        if not isinstance(vacation, dict) or bool(vacation.get("all_day")):
            return []
        intervals: list[BreakInterval] = []
        for span in vacation.get("intervals") or []:
            try:
                start, end = span
                if not isinstance(start, datetime) or not isinstance(end, datetime):
                    continue
                if start.tzinfo is not None:
                    start = start.astimezone().replace(tzinfo=None)
                if end.tzinfo is not None:
                    end = end.astimezone().replace(tzinfo=None)
                if end <= start:
                    continue
                intervals.append(BreakInterval(start, end, "휴가"))
            except Exception:
                continue
        return intervals

    def __overtime_net_minutes_for_day(self, target_day, now=None) -> int:
        try:
            entry = self.__overtime_state_store.get(target_day)
        except Exception:
            return 0
        if not isinstance(entry, dict) or entry.get("status") not in {
            "active",
            "completed",
        }:
            return 0
        at = now if isinstance(now, datetime) else None
        if at is None:
            try:
                at = datetime.fromisoformat(str(entry.get("ended_at") or ""))
            except Exception:
                at = None
        if at is None:
            at = self.__lib.datetime.now()
        return max(0, min(1440, net_elapsed_seconds(entry, at) // 60))

    def __today_overview(self, now, snapshot=None):
        current_snapshot = snapshot or self.__get_timelog_snapshot()
        plan = self.__plan_for_date(now.date())
        target_minutes = int(plan["target_net_minutes"])
        clock_in = self.__clock_in_from_plan(plan)
        intervals = self.__collect_break_intervals(now)
        vacation = self.__vacation_result_for_date(now.date())
        vacation_available = vacation.get("available", True) is True
        vacation_intervals = (
            self.__vacation_break_intervals(vacation)
            if vacation_available
            else []
        )
        recorded_minutes = current_snapshot.recorded_minutes_for(now.date())
        return build_workday_overview(
            now=now,
            clock_in=clock_in,
            target_minutes=target_minutes,
            intervals=intervals,
            vacation_intervals=vacation_intervals,
            vacation_all_day=bool(vacation.get("all_day")),
            vacation_minutes=int(vacation.get("leave_minutes") or 0),
            vacation_available=vacation_available,
            vacation_state=str(vacation.get("availability_state") or "error"),
            recorded_minutes=recorded_minutes,
            overtime_minutes=self.__overtime_net_minutes_for_day(
                now.date(), now
            ),
            day_off=bool(
                getattr(plan.get("flex_schedule"), "day_off_types", ())
            ),
            actual_event=any(
                isinstance(getattr(plan.get("flex_schedule"), attr, None), datetime)
                for attr in ("actual_start", "actual_quit")
            ),
        )

    def __delta_text(self, delta) -> tuple[str, str]:
        if delta is None:
            return "조회 불가", "#6B7280"
        value = int(delta)
        if value < 0:
            return f"부족 {self.__format_minutes(-value)}", "#DC2626"
        if value > 0:
            return f"초과 {self.__format_minutes(value)}", "#059669"
        return "딱 맞음", "#059669"

    def __snapshot_sync_text(self, snapshot, now) -> str:
        pieces: list[str] = []
        if snapshot.fetched_at is not None:
            pieces.append(snapshot.fetched_at.strftime("%Y-%m-%d %H:%M:%S"))
            try:
                age_seconds = max(
                    0,
                    int((now - snapshot.fetched_at).total_seconds()),
                )
                if age_seconds < 60:
                    pieces.append("방금")
                else:
                    pieces.append(f"{age_seconds // 60}분 전")
            except Exception:
                pass
        state = snapshot.state.value
        pieces.append(state)
        if snapshot.error_code:
            pieces.append(self.__safe_timelog_error_code(snapshot.error_code))
        if snapshot.partial:
            pieces.append("partial")
        return " · ".join(pieces)

    def __live_activity_prompt_detected_at(
        self,
        now,
        day_plan=None,
        expected_detected_time: str | None = None,
    ) -> datetime | None:
        if not isinstance(now, datetime) or now.tzinfo is not None:
            return None
        try:
            resolved_plan = (
                day_plan
                if isinstance(day_plan, dict)
                else self.__plan_for_date(now.date())
            )
            if resolved_plan.get("clock_in"):
                return None
            if int(resolved_plan.get("target_net_minutes", 0)) <= 0:
                return None
            prompt = self.__worktime_state_store.get_activity_prompt(now.date())
        except Exception:
            return None
        if not isinstance(prompt, dict) or prompt.get("status") != "pending":
            return None
        try:
            detected = datetime.fromisoformat(str(prompt.get("detected_at") or ""))
        except Exception:
            return None
        if detected.tzinfo is not None or detected.date() != now.date():
            return None
        if (
            expected_detected_time is not None
            and detected.strftime("%H:%M") != str(expected_detected_time).strip()
        ):
            return None
        try:
            vacation = self.__vacation_result_for_date(now.date())
        except Exception:
            return None
        if vacation.get("automatic_prompt_allowed") is not True:
            return None
        if vacation.get("all_day") is True:
            return None
        return detected

    def __visible_activity_prompt(self, now, day_plan=None):
        detected = self.__live_activity_prompt_detected_at(now, day_plan)
        if detected is None:
            return None
        return WorktimeActivityPrompt(detected.strftime("%H:%M"))

    def __build_worktime_panel_model(self) -> WorktimePanelModel:
        now = self.__lib.datetime.now()
        snapshot = self.__snapshot_for_now(now)
        self.__refresh_visible_panel_if_due(now, snapshot)
        week_start = now.date() - timedelta(days=now.weekday())
        week_days = [week_start + timedelta(days=index) for index in range(7)]
        day_details = self.__panel_day_details(snapshot, week_days)
        manual_break_rows = self.__panel_manual_break_rows(week_days, now)
        overview = self.__today_overview(now, snapshot)
        today_plan = self.__plan_for_date(now.date())
        flex_schedule = self.__flex_schedule_for_day(now.date())
        overtime_state = self.__visible_overtime_state(now, flex_schedule)
        overtime_prompt = self.__visible_overtime_prompt(now, today_plan)
        delta_text, delta_color = self.__delta_text(
            overview.realtime_delta_minutes
        )
        recorded_text = (
            self.__format_minutes(overview.recorded_minutes)
            if overview.recorded_available and overview.recorded_minutes is not None
            else "조회 불가"
        )
        expected_text = (
            self.__format_minutes(overview.expected_now_minutes)
            if overview.expected_available
            else "조회 불가"
        )
        provisional = not overview.vacation_available
        expected_display = expected_text + (" (임시)" if provisional else "")
        clock_text = (
            overview.clock_in.strftime("%H:%M")
            if overview.clock_in is not None
            else "-"
        )
        actual_quit = (
            flex_schedule.actual_quit
            if (
                flex_schedule is not None
                and isinstance(flex_schedule.actual_start, datetime)
                and isinstance(flex_schedule.actual_quit, datetime)
            )
            else None
        )
        quit_label = "실제 퇴근" if actual_quit is not None else "예상 퇴근"
        quit_text = (
            actual_quit.strftime("%H:%M")
            if actual_quit is not None
            else (
                overview.projected_quit.strftime("%H:%M")
                if overview.projected_quit is not None
                else "-"
            )
        )
        rest_label = overview.rest_day_label
        sync_text = self.__snapshot_sync_text(snapshot, now)
        sync_state = snapshot.state.value
        if self.__flex_enabled:
            flex_status = self.__flex_status_snapshot()
            flex_text, flex_attention = self.__flex_panel_sync_piece(flex_status)
            sync_text += f" · {flex_text}"
            # A Flex failure must stay visible even while Wrike itself is fresh.
            if flex_attention and sync_state != "error":
                sync_state = "warning"
        flex_note = ""
        if flex_schedule is not None:
            flex_note = (
                "Flex 근무 "
                f"{self.__format_minutes(flex_schedule.regular_work_minutes)}"
            )
            if isinstance(flex_schedule.actual_start, datetime):
                flex_note += f" · 실제 출근 {flex_schedule.actual_start.strftime('%H:%M')} 기준"
            elif flex_schedule.scheduled_quit is not None:
                flex_note += (
                    f" · Flex 예정 퇴근 {flex_schedule.scheduled_quit.strftime('%H:%M')}"
                )
            if flex_schedule.overtime_assigned_minutes > 0:
                flex_note += (
                    f" · 연장 배정 {self.__format_minutes(flex_schedule.overtime_assigned_minutes)}"
                )
        today_lines = (
            WorktimePanelLine(
                (
                    f"{flex_note} · Wrike 기록 {recorded_text} · 현재 기대 {expected_display}"
                    if flex_note
                    else f"Wrike 기록 {recorded_text} · 현재 기대 {expected_display}"
                ),
                "#2563EB"
                if (
                    overview.recorded_available
                    and overview.expected_available
                    and not provisional
                )
                else "#6B7280",
            ),
            WorktimePanelLine(
                rest_label
                if rest_label is not None
                else (
                    f"출근 {clock_text} · {quit_label} {quit_text}"
                    + (" (임시)" if provisional else "")
                ),
                "#059669" if rest_label is not None else "#111827",
            ),
            WorktimePanelLine(
                (
                    f"현재 기준 {delta_text} · 초과근무 "
                    f"{self.__format_minutes(overtime_state.elapsed_minutes)}"
                    if overtime_state is not None
                    else f"현재 기준 {delta_text}"
                )
                + (" (임시)" if provisional else ""),
                delta_color,
            ),
            WorktimePanelLine(
                f"병합 휴게 {self.__format_minutes(overview.break_total_minutes)}"
                + (" · 진행 중" if overview.manual_break_active else ""),
                "#6B7280",
            ),
            WorktimePanelLine(
                (
                    f"휴가 차감 {self.__format_minutes(overview.vacation_minutes)} · "
                    f"적용 목표 {self.__format_minutes(overview.effective_target_minutes)}"
                    if overview.vacation_available
                    else (
                        f"휴가 미확정 ({overview.vacation_state}) · "
                        "휴가 미반영 임시 목표 "
                        f"{self.__format_minutes(overview.effective_target_minutes)} (임시)"
                    )
                ),
                "#6B7280",
            ),
        )

        rows = []
        for index, target_day in enumerate(week_days):
            plan = self.__plan_for_date(target_day)
            target = int(plan["target_net_minutes"])
            vacation = self.__vacation_result_for_date(target_day)
            vacation_available = vacation.get("available", True) is True
            is_today = target_day == now.date()
            if not vacation_available:
                vacation_minutes = 0
            elif is_today:
                vacation_minutes = overview.vacation_minutes
            else:
                vacation_intervals = self.__vacation_break_intervals(vacation)
                vacation_all_day = bool(vacation.get("all_day"))
                if vacation_all_day or vacation_intervals:
                    break_intervals = self.__collect_break_intervals_for_day(
                        target_day,
                        now,
                    )
                    vacation_minutes = composed_vacation_credit_minutes(
                        target,
                        break_intervals,
                        vacation_intervals,
                        now,
                        all_day=vacation_all_day,
                    )
                else:
                    vacation_minutes = 0
                leave_floor = int(vacation.get("leave_minutes") or 0)
                if leave_floor:
                    vacation_minutes = min(
                        target, max(vacation_minutes, leave_floor)
                    )
            effective_target = max(0, target - vacation_minutes)
            overtime_minutes = self.__overtime_net_minutes_for_day(target_day)
            effective_target += overtime_minutes
            recorded = snapshot.recorded_minutes_for(target_day)
            vacation_state = str(
                vacation.get("availability_state") or "error"
            )
            overtime_note = (
                f" · 초과근무 {self.__format_minutes(overtime_minutes)}"
                if overtime_minutes > 0
                else ""
            )
            if target_day > now.date():
                if not vacation_available:
                    if target <= 0:
                        summary = (
                            f"휴무 · 휴가 미확정 ({vacation_state}) (임시)"
                        )
                    else:
                        summary = (
                            "휴가 미반영 임시 목표 "
                            f"{self.__format_minutes(target)} · "
                            f"휴가 미확정 ({vacation_state}) (임시)"
                        )
                elif target <= 0:
                    summary = "휴무"
                elif vacation_minutes > 0:
                    summary = (
                        f"목표 {self.__format_minutes(target)} · 휴가 "
                        f"{self.__format_minutes(vacation_minutes)} · 적용 "
                        f"{self.__format_minutes(effective_target)}"
                    )
                else:
                    summary = f"목표 {self.__format_minutes(target)}"
                color = "#6B7280"
            elif is_today:
                if overview.recorded_available and overview.expected_available:
                    status, color = self.__delta_text(
                        overview.realtime_delta_minutes
                    )
                    summary = (
                        f"Wrike {recorded_text} · 현재 기대 {expected_display} · {status}"
                    )
                    if provisional:
                        summary += f" · 휴가 미확정 ({overview.vacation_state})"
                elif not overview.expected_available:
                    summary = (
                        f"Wrike {recorded_text} · 현재 기대 조회 불가 · 휴가 미확정 "
                        f"({overview.vacation_state})"
                    )
                    color = "#6B7280"
                else:
                    summary = (
                        "Wrike 조회 불가 · 현재 기대 "
                        f"{expected_display}"
                    )
                    if provisional:
                        summary += f" · 휴가 미확정 ({overview.vacation_state})"
                    color = "#6B7280"
            elif not vacation_available:
                if recorded is None:
                    if target <= 0:
                        summary = (
                            f"Wrike 조회 불가 · 휴무 · 휴가 미확정 "
                            f"({vacation_state}) (임시)"
                        )
                    else:
                        summary = (
                            "Wrike 조회 불가 · 휴가 미반영 임시 목표 "
                            f"{self.__format_minutes(target)} · "
                            f"휴가 미확정 ({vacation_state}) (임시)"
                        )
                    color = "#6B7280"
                else:
                    delta = int(recorded) - int(target) - overtime_minutes
                    status, color = self.__delta_text(delta)
                    summary = (
                        f"Wrike {self.__format_minutes(recorded)} · "
                        "휴가 미반영 임시 목표 "
                        f"{self.__format_minutes(target + overtime_minutes)} · "
                        f"{status} · "
                        f"휴가 미확정 ({vacation_state}) (임시)"
                    )
            elif recorded is None:
                if effective_target <= 0:
                    summary = "휴무"
                else:
                    summary = (
                        f"Wrike 조회 불가 · 목표 "
                        f"{self.__format_minutes(effective_target)}"
                        f"{overtime_note}"
                    )
                color = "#6B7280"
            else:
                delta = int(recorded) - int(effective_target)
                status, color = self.__delta_text(delta)
                summary = (
                    f"Wrike {self.__format_minutes(recorded)} · 목표 "
                    f"{self.__format_minutes(effective_target)} · {status}"
                    f"{overtime_note}"
                )
            rows.append(
                WorktimePanelDayRow(
                    weekday=self.__time_log_weekday_labels[index],
                    date=target_day.strftime("%m/%d"),
                    date_key=target_day.isoformat(),
                    target_minutes=target,
                    summary=summary,
                    today=is_today,
                    color=color,
                )
            )
        break_state = self.__worktime_state_store.get_manual_break_state(now=now)
        clock_in_time = str(today_plan.get("clock_in") or "").strip() or None
        return WorktimePanelModel(
            week_range=(
                f"{week_days[0].isoformat()} - {week_days[-1].isoformat()}"
            ),
            sync_text=sync_text,
            sync_state=sync_state,
            wrike_week_total=self.__wrike_week_total_line(snapshot, week_start),
            week_heading=self.__weekly_limit_line(now),
            today_lines=today_lines,
            target_minutes=int(today_plan.get("target_net_minutes", 0)),
            clock_in_time=clock_in_time,
            break_active=bool(break_state.get("active")),
            rows=tuple(rows),
            prompt=self.__visible_activity_prompt(now, today_plan),
            day_details=day_details,
            manual_breaks=manual_break_rows,
            overtime_prompt=overtime_prompt,
            overtime_state=overtime_state,
            flex_pending=self.__flex_pending_records(),
            break_return_prompt=self.__visible_break_return_prompt(break_state),
        )

    def __panel_manual_break_rows(
        self,
        week_days: list,
        now: datetime,
    ) -> tuple[WorktimePanelManualBreak, ...]:
        rows: list[WorktimePanelManualBreak] = []
        for target_day in week_days:
            key = target_day.isoformat()
            try:
                raw = self.__worktime_state_store.get_completed_manual_breaks(
                    target_day
                )
                fingerprint = str(raw.get("fingerprint") or "")
                for item in raw.get("breaks") or []:
                    start = datetime.fromisoformat(str(item.get("start") or ""))
                    end = datetime.fromisoformat(str(item.get("end") or ""))
                    if start.tzinfo is not None or end.tzinfo is not None:
                        continue
                    rows.append(
                        WorktimePanelManualBreak(
                            date_key=key,
                            label="수동 휴게",
                            start_time=start.strftime("%H:%M"),
                            end_time=(
                                "24:00"
                                if end == datetime.combine(
                                    target_day + timedelta(days=1),
                                    datetime.min.time(),
                                )
                                else end.strftime("%H:%M")
                            ),
                            editable=True,
                            index=int(item["index"]),
                            fingerprint=fingerprint,
                        )
                    )
            except Exception:
                pass
            try:
                for interval in self.__collect_break_intervals_for_day(target_day, now):
                    if interval.label == "수동" or interval.end is None:
                        continue
                    day_start = datetime.combine(target_day, datetime.min.time())
                    day_end = day_start + timedelta(days=1)
                    start = max(interval.start, day_start)
                    end = min(interval.end, day_end)
                    if end <= start:
                        continue
                    rows.append(
                        WorktimePanelManualBreak(
                            date_key=key,
                            label=str(interval.label or "캘린더"),
                            start_time=start.strftime("%H:%M"),
                            end_time=(
                                "24:00"
                                if end == day_end
                                else end.strftime("%H:%M")
                            ),
                            editable=False,
                        )
                    )
            except Exception:
                pass
        return tuple(rows)

    def __show_panel_action_error(self, message: str) -> None:
        root = self.__root
        if root is None:
            return
        try:
            self.__show_tooltip(root, str(message or "근무시간 저장 실패"))
        except Exception:
            pass
        return

    def __save_clock_in(
        self,
        clock_value: str,
        *,
        report_error: bool = True,
    ) -> bool:
        now = self.__lib.datetime.now()
        normalized_clock = normalize_hhmm_input(clock_value)
        try:
            parsed = datetime.strptime(str(normalized_clock), "%H:%M")
            if normalized_clock is None or parsed.strftime("%H:%M") != normalized_clock:
                raise ValueError("invalid clock")
        except Exception:
            if report_error:
                self.__show_panel_action_error(
                    "출근 시간은 9, 930, 9:30 또는 HH:MM 형식으로 입력해 주세요"
                )
            return False
        try:
            plan = self.__plan_for_date(now.date())
            target = max(0, min(1440, int(plan.get("target_net_minutes", 0))))
            ok, _error = self.update_workday_plan(
                now.date(),
                target,
                normalized_clock,
            )
        except Exception:
            ok = False
        if not ok:
            if report_error:
                self.__show_panel_action_error("출근 시간을 저장하지 못했습니다")
            return False
        return True

    def __panel_refresh(self) -> None:
        self.__request_timelog_snapshot_refresh(
            force=True,
            revalidate_titles=True,
        )
        return

    def __panel_clock_in_now(self) -> None:
        self.__save_clock_in(self.__lib.datetime.now().strftime("%H:%M"))
        return

    def __panel_edit_clock_in(self, clock_value: str) -> bool:
        return self.__save_clock_in(
            str(clock_value).strip(),
            report_error=False,
        )

    def __panel_save_target_minutes(
        self,
        date_key: str,
        target_minutes: int,
    ) -> bool:
        if type(date_key) is not str or type(target_minutes) is not int:
            return False
        if not 0 <= target_minutes <= 1440:
            return False
        try:
            target_day = datetime.strptime(date_key, "%Y-%m-%d").date()
            if target_day.isoformat() != date_key:
                return False
            plan = self.__plan_for_date(target_day)
            clock_in = plan.get("clock_in")
            ok, _error = self.update_workday_plan(
                target_day,
                target_minutes,
                clock_in,
            )
        except Exception:
            ok = False
        return bool(ok)

    def __panel_toggle_break(self) -> None:
        try:
            state = self.toggle_manual_break()
        except Exception:
            state = {"ok": False}
        if not bool(state.get("ok", False)):
            self.__show_panel_action_error("휴게 상태를 저장하지 못했습니다")
        return

    def __panel_edit_manual_break(
        self,
        row: WorktimePanelManualBreak,
        start_time: str,
        end_time: str,
    ) -> tuple[bool, str | None]:
        if not isinstance(row, WorktimePanelManualBreak) or not row.editable:
            return False, "수정할 수동 휴게가 없습니다."
        try:
            target_day = datetime.strptime(row.date_key, "%Y-%m-%d").date()
            start = datetime.strptime(
                f"{row.date_key} {start_time}",
                "%Y-%m-%d %H:%M",
            )
            end = (
                datetime.combine(target_day + timedelta(days=1), datetime.min.time())
                if end_time == "24:00"
                else datetime.strptime(
                    f"{row.date_key} {end_time}",
                    "%Y-%m-%d %H:%M",
                )
            )
            if target_day.isoformat() != row.date_key:
                raise ValueError
        except Exception:
            return False, "휴게 시간은 HH:MM 형식이어야 합니다."
        return self.__worktime_state_store.update_completed_manual_break(
            row.date_key,
            row.index,
            start,
            end,
            row.fingerprint,
        )

    def __panel_prompt_accept(self, detected_time: str) -> None:
        now = self.__lib.datetime.now()
        if self.__live_activity_prompt_detected_at(
            now,
            expected_detected_time=detected_time,
        ) is None:
            return
        self.__save_clock_in(str(detected_time).strip())
        return

    def __panel_prompt_edit(
        self,
        detected_time: str,
        edited_time: str,
    ) -> bool:
        now = self.__lib.datetime.now()
        if self.__live_activity_prompt_detected_at(
            now,
            expected_detected_time=detected_time,
        ) is None:
            return False
        return self.__save_clock_in(
            str(edited_time).strip(),
            report_error=False,
        )

    def __panel_prompt_snooze(self) -> None:
        now = self.__lib.datetime.now()
        if self.__live_activity_prompt_detected_at(now) is None:
            return
        try:
            ok, _error = self.__worktime_state_store.snooze_activity_prompt(
                now.date(),
                now + timedelta(minutes=30),
            )
        except Exception:
            ok = False
        if not ok:
            self.__show_panel_action_error("30분 후 알림을 저장하지 못했습니다")
            return
        day_key = now.date().isoformat()
        if self.__activity_prompt_surfaced_day == day_key:
            self.__activity_prompt_surfaced_day = ""
        return

    def __panel_prompt_skip(self) -> None:
        now = self.__lib.datetime.now()
        if self.__live_activity_prompt_detected_at(now) is None:
            return
        try:
            ok, _error = self.__worktime_state_store.skip_activity_prompt(
                now.date()
            )
        except Exception:
            ok = False
        if not ok:
            self.__show_panel_action_error("오늘 건너뛰기를 저장하지 못했습니다")
        return

    def __show_activity_panel(self) -> bool:
        root = self.__root
        if root is None or not self.__automatic_ui_allowed():
            self.__last_panel_surface_reason = "automatic_ui_not_allowed"
            return False
        panel = self.__ensure_worktime_panel(root)
        if panel is None:
            self.__last_panel_surface_reason = "panel_unavailable"
            return False
        try:
            shown = panel.show(activate=False)
            mapped = panel.is_visible()
        except Exception as exc:
            self.__last_panel_surface_reason = f"show_raised:{type(exc).__name__}"
            return False
        if shown is not True or not mapped:
            self.__last_panel_surface_reason = (
                f"not_visible:show={shown!r},mapped={mapped!r}"
            )
            return False
        self.__last_panel_surface_reason = "shown"
        self.__request_timelog_snapshot_refresh(force=False)
        return True

    def __surface_activity_panel(self, target_day) -> bool:
        try:
            day_key = target_day.isoformat()
        except Exception:
            return False
        if self.__activity_prompt_surfaced_day == day_key:
            return False
        if not self.__show_activity_panel():
            return False
        self.__activity_prompt_surfaced_day = day_key
        return True

    def __surface_overtime_panel(self, target_day) -> bool:
        try:
            day_key = target_day.isoformat()
        except Exception:
            return False
        if self.__overtime_prompt_surfaced_day == day_key:
            return False
        if not self.__show_activity_panel():
            return False
        self.__overtime_prompt_surfaced_day = day_key
        return True

    def __clear_activity_prompt_save_retry(self) -> None:
        self.__activity_prompt_save_detected_at = None
        self.__activity_prompt_save_retry_not_before = None
        self.__activity_prompt_save_last_failure_key = None

    def __overtime_idle_threshold_seconds(self):
        if not self.__overtime_idle_pause_enabled:
            return None
        try:
            seconds = int(self.__overtime_idle_pause_sec)
        except Exception:
            return None
        return max(
            MIN_OVERTIME_INTERVAL_SEC,
            min(MAX_OVERTIME_INTERVAL_SEC, seconds),
        )

    def __on_overtime_idle_input(self, detected_at) -> None:
        if not self.__automatic_ui_allowed():
            return
        if not isinstance(detected_at, datetime) or detected_at.tzinfo is not None:
            return
        if not self.__overtime_idle_pause_enabled:
            return
        state = self.__overtime_active_state()
        if not isinstance(state, dict) or state.get("status") != "active":
            return
        if state.get("paused_at"):
            return
        try:
            started_at = datetime.fromisoformat(str(state.get("started_at") or ""))
        except Exception:
            return
        ok, error = self.__overtime_state_store.pause(
            started_at.date(), detected_at, automatic=True
        )
        if not ok:
            self.__log(
                "overtime idle auto-pause skipped: "
                + str(error or "unknown")
            )
            return
        self.__cancel_overtime_notice_timer()
        lines = self.__overtime_tooltip_lines()
        if self.__root is not None and lines:
            self.__show_tooltip(
                self.__root, "초과근무 자동 일시정지", lines=lines, automatic=True
            )

    def __maybe_resume_overtime_for_activity(self, detected_at) -> None:
        state = self.__overtime_active_state()
        if not isinstance(state, dict) or state.get("status") != "active":
            return
        if not state.get("paused_at") or not state.get("pause_auto"):
            return
        try:
            started_at = datetime.fromisoformat(str(state.get("started_at") or ""))
        except Exception:
            return
        ok, error = self.__overtime_state_store.resume(
            started_at.date(), detected_at
        )
        if not ok:
            self.__log(
                "overtime idle auto-resume skipped: "
                + str(error or "unknown")
            )
            return
        root = self.__root
        lines = self.__overtime_tooltip_lines()
        if root is not None and lines:
            self.__show_tooltip(
                root,
                "초과근무 자동 재개",
                lines=lines,
                automatic=True,
            )
        self.__refresh_worktime_panel_quietly()
        self.__start_overtime_notice_timer(show_now=False)

    def __break_return_idle_seconds(self) -> int:
        # Shares the idle seconds of overtime auto-pause but not its on/off
        # switch: the break question must work with auto-pause turned off.
        try:
            seconds = int(self.__overtime_idle_pause_sec)
        except Exception:
            seconds = DEFAULT_OVERTIME_IDLE_PAUSE_SEC
        return max(
            MIN_OVERTIME_INTERVAL_SEC,
            min(MAX_OVERTIME_INTERVAL_SEC, seconds),
        )

    def __active_manual_break_started_at(self, now):
        try:
            state = self.__worktime_state_store.get_manual_break_state(now=now)
        except Exception:
            return None
        if not isinstance(state, dict) or not state.get("active"):
            return None
        try:
            started_at = datetime.fromisoformat(str(state.get("started_at") or ""))
        except Exception:
            return None
        if started_at.tzinfo is not None:
            return None
        return started_at

    def __log_break_return(self, message: str) -> None:
        self.__log("break return: " + message)

    @staticmethod
    def __break_return_stamp(value) -> str:
        if not isinstance(value, datetime):
            return "none"
        return value.isoformat(timespec="seconds")

    def __break_return_panel_state(self) -> str:
        # Where the panel is and whether it is mapped, for the log. Never raises.
        describe = getattr(self.__worktime_panel, "describe_state", None)
        if not callable(describe):
            return ""
        try:
            return " panel=" + json.dumps(describe(), sort_keys=True)
        except Exception:
            return ""

    def __worktime_panel_on_screen(self) -> bool:
        # Whether the panel exists and is mapped. Never raises.
        panel = self.__worktime_panel
        try:
            return bool(panel is not None and panel.is_visible())
        except Exception:
            return False

    def __break_return_panel_just_raised(self, panel) -> bool:
        # A hotkey and the input watcher react to the same key chord, in
        # either order. When the watcher raised the question a moment ago the
        # user is asking to see it, so a toggle would hide what was just shown.
        raised_at = self.__break_return_raised_at
        if not isinstance(raised_at, datetime):
            return False
        try:
            elapsed = (self.__lib.datetime.now() - raised_at).total_seconds()
            return bool(
                0 <= elapsed < BREAK_RETURN_HOTKEY_GRACE_SECONDS
                and panel.is_visible()
            )
        except Exception:
            return False

    def __surface_break_return(self, at, cause: str) -> bool:
        # One display attempt for the pending question. The attempt time paces
        # the repeated display whether or not a panel actually came up.
        shown = False
        # The panel answers True from show() while it is already open. Only a
        # display that brings up a hidden panel is a raise the same key chord's
        # direct open may keep: a hotkey that ran first has already opened it,
        # and its next press is the user closing it.
        was_on_screen = self.__worktime_panel_on_screen()
        try:
            shown = self.__show_activity_panel()
        except Exception as exc:
            self.__last_panel_surface_reason = f"raised:{type(exc).__name__}"
            raise
        finally:
            pending = self.__break_return_prompt
            if isinstance(pending, dict):
                pending["surfaced_at"] = at
            if shown and not was_on_screen:
                self.__break_return_raised_at = at
            self.__log_break_return(
                f"{cause}; panel_shown={shown} "
                f"reason={self.__last_panel_surface_reason}"
                f"{self.__break_return_panel_state()}"
            )
        return shown

    def __clear_break_return_prompt(self, why: str) -> None:
        if self.__break_return_prompt is not None:
            self.__log_break_return("question cleared; " + why)
        self.__break_return_prompt = None
        self.__break_return_raised_at = None

    def __record_break_return(self, detected_at, absent_since) -> None:
        started_at = self.__active_manual_break_started_at(detected_at)
        facts = (
            f"input={self.__break_return_stamp(detected_at)} "
            f"absent_since={self.__break_return_stamp(absent_since)} "
            f"break_started={self.__break_return_stamp(started_at)}"
        )
        if started_at is None:
            self.__log_break_return("long absence, no active manual break; " + facts)
            return
        if detected_at < started_at:
            self.__log_break_return("ignored, input predates the break; " + facts)
            return
        if (
            isinstance(absent_since, datetime)
            and absent_since < started_at - timedelta(seconds=2)
        ):
            # The absence began before this break: the click that started it
            # was the first input after returning, not a return from it.
            self.__log_break_return(
                "ignored, absence began before the break; " + facts
            )
            return
        pending = self.__break_return_prompt
        if not (
            isinstance(pending, dict)
            and pending.get("started_at") == started_at
        ) or self.__break_return_was_brief(pending, absent_since):
            # Keep the first unanswered return of this break, so a later
            # absence cannot move the end past work already done. A "return"
            # followed within a minute by another absence (typically the lock
            # keystroke after idling) was not the real return.
            self.__break_return_prompt = {
                "started_at": started_at,
                "detected_at": detected_at,
                "surfaced_at": None,
            }
            outcome = "question recorded"
        else:
            outcome = "first unanswered return kept"
        self.__surface_break_return(detected_at, f"{outcome}; {facts}")

    @staticmethod
    def __break_return_was_brief(pending, absent_since) -> bool:
        detected_at = pending.get("detected_at") if isinstance(pending, dict) else None
        if not isinstance(detected_at, datetime) or not isinstance(absent_since, datetime):
            return False
        return timedelta(0) <= absent_since - detected_at <= timedelta(seconds=60)

    def __maybe_prompt_break_return(self, detected_at) -> None:
        previous = self.__last_worktime_activity_at
        self.__last_worktime_activity_at = detected_at
        if not isinstance(previous, datetime):
            return
        try:
            idle_seconds = (detected_at - previous).total_seconds()
        except Exception:
            return
        if idle_seconds < self.__break_return_idle_seconds():
            self.__maybe_resurface_break_return(detected_at)
            return
        self.__record_break_return(detected_at, previous)

    def __maybe_resurface_break_return(self, detected_at) -> None:
        # The panel closes itself, so an unanswered question is shown again on
        # later input. This is paced, skipped while the panel is on screen, and
        # ends as soon as the question is answered or its break is over.
        pending = self.__break_return_prompt
        if not isinstance(pending, dict):
            return
        surfaced_at = pending.get("surfaced_at")
        due = True
        if isinstance(surfaced_at, datetime):
            elapsed = (detected_at - surfaced_at).total_seconds()
            due = not 0 <= elapsed < BREAK_RETURN_RESURFACE_SECONDS
        visible = self.__worktime_panel_on_screen()
        if not (visible or due):
            return
        if due:
            # Once per pacing window, whether or not the panel is up: a
            # question whose break is over must not be counted or shown.
            started_at = self.__active_manual_break_started_at(detected_at)
            if started_at is None or pending.get("started_at") != started_at:
                self.__clear_break_return_prompt(
                    f"its break {self.__break_return_stamp(pending.get('started_at'))} "
                    "is no longer active"
                )
                return
        if visible:
            # The user is looking at it: count that as a display, so the
            # pacing window starts from the last moment it was on screen.
            pending["surfaced_at"] = detected_at
            if due:
                self.__log_break_return(
                    "pending question already on screen, counted as shown; "
                    f"break_started={self.__break_return_stamp(pending.get('started_at'))}"
                )
            return
        self.__surface_break_return(
            detected_at,
            "pending question shown again; "
            f"break_started={self.__break_return_stamp(started_at)} "
            f"first_return={self.__break_return_stamp(pending.get('detected_at'))}",
        )

    def __on_break_return_unlock(self) -> None:
        # Unlocking re-baselines the watcher, and input typed on the lock
        # screen may already have surfaced the panel while it was hidden.
        if not self.__automatic_ui_allowed():
            return
        now = self.__lib.datetime.now()
        previous = self.__last_worktime_activity_at
        self.__last_worktime_activity_at = now
        break_started_at = self.__active_manual_break_started_at(now)
        pending = self.__break_return_prompt
        if isinstance(pending, dict) and pending.get("started_at") != break_started_at:
            self.__clear_break_return_prompt("its break changed before unlock")
            pending = None
        if break_started_at is not None or pending is not None:
            self.__log_break_return(
                "unlock; "
                f"break_started={self.__break_return_stamp(break_started_at)} "
                f"previous_input={self.__break_return_stamp(previous)} "
                f"question_pending={pending is not None}"
            )
        if not isinstance(previous, datetime) or (
            (now - previous).total_seconds() < self.__break_return_idle_seconds()
        ):
            if pending is not None:
                self.__surface_break_return(
                    now, "unlock showed the pending question again"
                )
            return
        self.__record_break_return(now, previous)

    def __visible_break_return_prompt(self, break_state):
        pending = self.__break_return_prompt
        if not isinstance(pending, dict) or not isinstance(break_state, dict):
            return None
        if not break_state.get("active"):
            return None
        try:
            started_at = datetime.fromisoformat(str(break_state.get("started_at") or ""))
        except Exception:
            return None
        detected_at = pending.get("detected_at")
        if pending.get("started_at") != started_at or not isinstance(detected_at, datetime):
            return None
        return WorktimeBreakReturnPrompt(
            started_time=started_at.strftime("%H:%M"),
            detected_time=detected_at.strftime("%H:%M"),
        )

    def __pending_break_return(self, detected_time: str):
        pending = self.__break_return_prompt
        if not isinstance(pending, dict):
            return None
        detected_at = pending.get("detected_at")
        if (
            not isinstance(detected_at, datetime)
            or detected_at.strftime("%H:%M") != str(detected_time).strip()
        ):
            return None
        return pending

    def __finish_break_return(self, started_at, end_at) -> bool:
        try:
            state = self.__worktime_state_store.end_manual_break(
                end_at,
                expected_started_at=started_at,
            )
        except Exception:
            state = {"ok": False}
        if not bool(state.get("ok", False)):
            self.__log_break_return(
                "answer rejected; "
                f"break_started={self.__break_return_stamp(started_at)} "
                f"end_at={self.__break_return_stamp(end_at)} "
                f"reason={state.get('message')}"
            )
            if self.__active_manual_break_started_at(
                self.__lib.datetime.now()
            ) != started_at:
                self.__clear_break_return_prompt("its break is no longer active")
            self.__show_panel_action_error(
                str(state.get("message") or "휴게를 종료하지 못했습니다.")
            )
            return False
        self.__break_return_prompt = None
        self.__break_return_raised_at = None
        self.__log_break_return(
            "answered, break ended; "
            f"break_started={self.__break_return_stamp(started_at)} "
            f"end_at={self.__break_return_stamp(end_at)}"
        )
        message = str(state.get("message") or "")
        root = self.__root
        if root is not None and message:
            self.__ui_safe(
                root,
                lambda message=message: self.__show_tooltip(root, message),
            )
        return True

    def __panel_break_return_accept(self, detected_time: str) -> None:
        pending = self.__pending_break_return(detected_time)
        if pending is None:
            self.__log_break_return(f"answer expired; accept {detected_time}")
            self.__show_panel_action_error("휴게 복귀 알림이 만료되었습니다.")
            return
        self.__finish_break_return(pending["started_at"], pending["detected_at"])

    def __panel_break_return_edit(self, detected_time: str, end_time: str) -> bool:
        pending = self.__pending_break_return(detected_time)
        if pending is None:
            self.__log_break_return(f"answer expired; edit {detected_time}")
            self.__show_panel_action_error("휴게 복귀 알림이 만료되었습니다.")
            return False
        try:
            clock = datetime.strptime(str(end_time).strip(), "%H:%M").time()
        except Exception:
            self.__show_panel_action_error("휴게 종료 시간이 올바르지 않습니다.")
            return False
        started_at = pending["started_at"]
        now = self.__lib.datetime.now()
        # A break can cross midnight: use the most recent date on which the
        # entered time falls between the break start and now.
        end_at = None
        day = now.date()
        for _ in range(max(1, min(31, (now.date() - started_at.date()).days + 1))):
            candidate = datetime.combine(day, clock)
            if started_at <= candidate <= now:
                end_at = candidate
                break
            day -= timedelta(days=1)
        if end_at is None:
            self.__show_panel_action_error(
                "휴게 시작 이후이고 현재 이전인 시각을 입력해 주세요."
            )
            return False
        return self.__finish_break_return(started_at, end_at)

    def __panel_break_return_keep(self) -> None:
        self.__clear_break_return_prompt("answered, break kept")

    def __on_worktime_activity(self, detected_at) -> None:
        if not self.__automatic_ui_allowed():
            return
        if not isinstance(detected_at, datetime) or detected_at.tzinfo is not None:
            return
        self.__maybe_prompt_break_return(detected_at)
        self.__maybe_resume_overtime_for_activity(detected_at)
        first_detected_at = self.__activity_prompt_save_detected_at
        if (
            isinstance(first_detected_at, datetime)
            and first_detected_at.date() != detected_at.date()
        ):
            self.__clear_activity_prompt_save_retry()
        if (detected_at.hour, detected_at.minute) < (8, 0):
            self.__clear_activity_prompt_save_retry()
            return
        plan = self.__plan_for_date(detected_at.date())
        explicit = bool(plan.get("explicit", False))
        if plan.get("clock_in"):
            self.__clear_activity_prompt_save_retry()
            if int(plan.get("target_net_minutes", 0)) > 0:
                self.__maybe_record_overtime_activity(detected_at, plan)
            return
        if (
            (not explicit and detected_at.weekday() >= 5)
            or int(plan.get("target_net_minutes", 0)) <= 0
        ):
            self.__clear_activity_prompt_save_retry()
            return
        vacation = self.__vacation_result_for_date(detected_at.date())
        if (
            vacation.get("automatic_prompt_allowed") is not True
            or bool(vacation.get("all_day"))
        ):
            self.__clear_activity_prompt_save_retry()
            return
        try:
            prompt = self.__worktime_state_store.get_activity_prompt(
                detected_at.date()
            )
        except Exception:
            prompt = None
        if isinstance(prompt, dict):
            status = str(prompt.get("status") or "")
            if status == "skipped":
                self.__clear_activity_prompt_save_retry()
                return
            if status == "pending":
                self.__clear_activity_prompt_save_retry()
                self.__surface_activity_panel(detected_at.date())
                return
            if status == "snoozed":
                try:
                    snooze_until = datetime.fromisoformat(
                        str(prompt.get("snooze_until") or "")
                    )
                except Exception:
                    self.__clear_activity_prompt_save_retry()
                    return
                if snooze_until.tzinfo is not None or detected_at < snooze_until:
                    self.__clear_activity_prompt_save_retry()
                    return
        retry_not_before = self.__activity_prompt_save_retry_not_before
        if (
            isinstance(retry_not_before, datetime)
            and detected_at < retry_not_before
        ):
            return
        if self.__activity_prompt_save_detected_at is None:
            self.__activity_prompt_save_detected_at = detected_at
        first_detected_at = self.__activity_prompt_save_detected_at
        try:
            ok, error = self.__worktime_state_store.record_activity_prompt_pending(
                detected_at.date(),
                first_detected_at,
            )
        except Exception:
            ok, error = False, "state_write_exception"
        if not ok:
            self.__activity_prompt_save_retry_not_before = (
                detected_at + timedelta(seconds=60)
            )
            failure_key = str(error or "state_write_failed").strip() or "state_write_failed"
            if failure_key != self.__activity_prompt_save_last_failure_key:
                self.__activity_prompt_save_last_failure_key = failure_key
                self.__show_panel_action_error(
                    "활동 알림을 아직 저장하지 못했습니다. 자동 감지는 1분 뒤 다시 시도합니다. "
                    + self.__activity_prompt_save_error_message(failure_key)
                )
            return
        self.__clear_activity_prompt_save_retry()
        self.__surface_activity_panel(detected_at.date())
        return

    @staticmethod
    def __activity_prompt_save_error_message(failure_key: str) -> str:
        if failure_key == "state_write_exception":
            return "상태 저장 중 예외가 발생했습니다."
        if failure_key == "state_write_failed":
            return "상태 파일에 기록할 수 없습니다."
        safe_reason = " ".join(str(failure_key).split())[:160]
        return f"상태 저장을 완료하지 못했습니다. ({safe_reason})"

    # ------------------------------------------------------------------
    # Workday overview: persisted plan, break sources, calendar cache
    # ------------------------------------------------------------------

    def __record_daily_first_seen(self) -> None:
        """Legacy no-op: clock-in is now always an explicit persisted plan."""
        return

    def __default_workday_target_minutes(self) -> int:
        try:
            return max(0, min(1440, int(self.__daily_target_minutes)))
        except Exception:
            return int(self.__time_log_default_daily_minutes)

    def get_workday_plan(self, day=None) -> dict:
        return self.__worktime_state_store.get_day_plan(
            day,
            default_target_minutes=self.__default_workday_target_minutes(),
        )

    def update_workday_plan(
        self,
        day,
        target_minutes,
        clock_in,
    ) -> tuple[bool, str | None]:
        return self.__worktime_state_store.update_day_plan(
            day,
            target_minutes,
            clock_in,
        )

    def clear_workday_plan(self, day=None) -> tuple[bool, str | None]:
        return self.__worktime_state_store.clear_day_plan(day)

    def __clock_in_from_plan(self, plan: dict):
        if not isinstance(plan, dict):
            return None
        day_value = str(plan.get("date") or "").strip()
        clock_value = str(plan.get("clock_in") or "").strip()
        if not day_value or not clock_value:
            return None
        try:
            return datetime.strptime(
                f"{day_value}T{clock_value}",
                "%Y-%m-%dT%H:%M",
            )
        except Exception:
            return None

    def __resolve_clock_in_today(self, days: list[dict], today_key: str):
        _ = days
        try:
            plan = self.get_workday_plan(today_key)
        except Exception:
            return None
        return self.__clock_in_from_plan(plan)

    def __ensure_ical_day_cache(self, now) -> list[dict]:
        try:
            key = now.strftime("%Y-%m-%d")
        except Exception:
            return []
        if self.__ical_events_for_date == key and self.__ical_matched is not None:
            return self.__ical_matched
        try:
            matched = matching_break_events(
                self.__ical_parsed_events,
                list(self.__ical_keywords),
                now.date(),
            )
        except Exception:
            matched = []
        self.__ical_matched = matched
        self.__ical_events_for_date = key
        return matched

    def __collect_break_intervals(self, now) -> list[BreakInterval]:
        return self.__collect_break_intervals_for_day(now.date(), now)

    def __collect_break_intervals_for_day(
        self,
        target_day,
        now,
    ) -> list[BreakInterval]:
        intervals: list[BreakInterval] = []
        day_marker = datetime.combine(target_day, datetime.min.time())
        lunch = build_lunch_interval(
            day_marker,
            self.__lunch_break_enabled,
            self.__lunch_start_min,
            self.__lunch_end_min,
        )
        if lunch is not None:
            intervals.append(lunch)
        flex_schedule = self.__flex_schedule_for_day(target_day)
        if flex_schedule is not None:
            for start_dt, end_dt in flex_schedule.break_intervals:
                try:
                    intervals.append(BreakInterval(start_dt, end_dt, "Flex"))
                except Exception:
                    continue
        for entry in self.__ensure_ical_day_cache(day_marker):
            # Private calendar SUMMARY values are matching inputs only; never
            # expose them through live tooltip rows or logs.
            label = "캘린더"
            for span_start, span_end in entry.get("intervals") or []:
                try:
                    start_dt = (
                        span_start.replace(tzinfo=None)
                        if getattr(span_start, "tzinfo", None)
                        else span_start
                    )
                    end_dt = (
                        span_end.replace(tzinfo=None)
                        if (span_end is not None and getattr(span_end, "tzinfo", None))
                        else span_end
                    )
                    intervals.append(BreakInterval(start_dt, end_dt, label))
                except Exception:
                    continue
        try:
            intervals.extend(
                self.__worktime_state_store.break_intervals_for_day(
                    target_day,
                    now=now,
                )
            )
        except Exception as exc:
            self.__log_exception("manual break intervals failed", exc)
        return intervals

    def get_manual_break_state(self) -> dict:
        return self.__worktime_state_store.get_manual_break_state()

    def toggle_manual_break(self) -> dict:
        state = self.__worktime_state_store.toggle_manual_break()
        if bool(state.get("ok", False)):
            # Starting or ending a break by hand settles any pending return.
            self.__clear_break_return_prompt("break toggled by hand")
        message = str(state.get("message") or "")
        root = self.__root
        if root is not None and message:
            self.__ui_safe(
                root,
                lambda message=message: self.__show_tooltip(root, message),
            )
        return state

    # ------------------------------------------------------------------
    # Google Calendar private-iCal polling and overview composition
    # ------------------------------------------------------------------

    def __mask_ical_url(self, url: str) -> str:
        raw = str(url or "").strip()
        if not raw:
            return ""
        tail = raw[-18:] if len(raw) > 24 else raw
        return f"****{tail}"

    def __decode_ical_url(self) -> str:
        session_url = str(self.__ical_url_session or "").strip()
        if session_url:
            return session_url
        protected = str(self.__ical_url_protected or "").strip()
        if not protected:
            return ""
        try:
            decoded = self.__secret_store.unprotect(protected)
        except Exception:
            return ""
        cleaned = str(decoded or "").strip()
        if cleaned:
            self.__ical_url_session = cleaned
        return cleaned

    def __cancel_ical_after(self) -> None:
        root = self.__root
        after_id = self.__ical_after_id
        self.__ical_after_id = None
        if root is None or after_id is None:
            return
        try:
            root.after_cancel(after_id)
        except Exception:
            pass
        return

    def __schedule_ical_tick(self, initial_delay_sec: float = 2.0) -> None:
        root = self.__root
        if root is None or not self.__background_active:
            return
        if (
            self.__active_google_break_configuration() is None
            and not str(self.__decode_ical_url() or "").strip()
        ):
            return
        interval_sec = max(60.0, float(self.__ical_poll_interval_sec or 900.0))
        delay_sec = max(1.0, float(initial_delay_sec)) if initial_delay_sec == 2.0 else min(
            max(1.0, float(initial_delay_sec)), interval_sec
        )
        try:
            delay_ms = int(delay_sec * 1000)
            self.__ical_after_id = root.after(delay_ms, self.__ical_tick)
        except Exception:
            self.__ical_after_id = None
        return

    def __start_ical_polling(self) -> None:
        self.__cancel_ical_after()
        if not self.__background_active:
            return
        if (
            self.__active_google_break_configuration() is None
            and not str(self.__decode_ical_url() or "").strip()
        ):
            return
        self.__schedule_ical_tick(initial_delay_sec=2.0)
        return

    def __ical_tick(self) -> None:
        root = self.__root
        if root is None or not self.__background_active:
            return
        lifecycle_generation = int(self.__lifecycle_generation)
        if self.__ical_fetch_running:
            self.__schedule_ical_tick(initial_delay_sec=self.__ical_poll_interval_sec)
            return
        google_envelope = self.__active_google_break_configuration()
        url = str(self.__decode_ical_url() or "").strip()
        if google_envelope is None and not url:
            return
        if google_envelope is not None:
            serialized_source = serialize_envelope(google_envelope)
            if not isinstance(serialized_source, GoogleCalendarSuccess):
                return
            source_fingerprint = hashlib.sha256(
                ("google_oauth\0" + serialized_source.value).encode("utf-8")
            ).hexdigest()
        else:
            source_fingerprint = hashlib.sha256(
                ("private_ical\0" + url).encode("utf-8")
            ).hexdigest()
        self.__ical_fetch_running = True

        def worker() -> None:
            parsed_events = None
            if google_envelope is not None:
                try:
                    today = self.__lib.datetime.now().date()
                    week_start = today - timedelta(days=today.weekday())
                    result = fetch_break_calendar(
                        google_envelope,
                        week_start,
                        list(self.__ical_keywords),
                        float(DEFAULT_POLL_TIMEOUT_SEC),
                    )
                except Exception:
                    result = GoogleCalendarError(
                        GoogleCalendarErrorCode.API_UNAVAILABLE
                    )
                if isinstance(result, GoogleCalendarSuccess):
                    parsed_events = result.value
            else:
                text = fetch_calendar_text(url, float(DEFAULT_POLL_TIMEOUT_SEC))
                if text:
                    try:
                        parsed_events = parse_ics(text)
                    except Exception:
                        parsed_events = None

            def apply_result() -> None:
                if (
                    lifecycle_generation != int(self.__lifecycle_generation)
                    or not self.__background_active
                    or root is not self.__root
                ):
                    return
                current_google = self.__active_google_break_configuration()
                current_url = str(self.__decode_ical_url() or "").strip()
                if current_google is not None:
                    current_serialized = serialize_envelope(current_google)
                    current_fingerprint = (
                        hashlib.sha256(
                            ("google_oauth\0" + current_serialized.value).encode("utf-8")
                        ).hexdigest()
                        if isinstance(current_serialized, GoogleCalendarSuccess)
                        else ""
                    )
                else:
                    current_fingerprint = (
                        hashlib.sha256(
                            ("private_ical\0" + current_url).encode("utf-8")
                        ).hexdigest()
                        if current_url
                        else ""
                    )
                self.__ical_fetch_running = False
                if current_fingerprint != source_fingerprint:
                    self.__schedule_ical_tick(initial_delay_sec=2.0)
                    return
                if parsed_events is None:
                    self.__ical_last_error = "calendar_fetch_failed"
                    self.__log("ical fetch failed")
                else:
                    self.__ical_last_error = ""
                    self.__ical_last_success_ts = self.__lib.datetime.now().isoformat(timespec="seconds")
                    self.__ical_parsed_events = parsed_events
                    self.__ical_events_for_date = ""
                    self.__ical_matched = []
                    self.__log(f"ical events cached: {len(parsed_events)}")
                self.__schedule_ical_tick(initial_delay_sec=self.__ical_poll_interval_sec)

            self.__ui_safe(root, apply_result)

        try:
            threading.Thread(target=worker, daemon=True).start()
        except Exception:
            self.__ical_fetch_running = False
            if lifecycle_generation == int(self.__lifecycle_generation):
                self.__schedule_ical_tick(initial_delay_sec=self.__ical_poll_interval_sec)
        return

    def __is_allowed_vacation_ical_url(self, url: str) -> bool:
        raw = str(url or "").strip()
        if not raw:
            return False
        try:
            parsed = urllib.parse.urlparse(raw)
            host = str(parsed.hostname or "").strip().lower().rstrip(".")
            port = parsed.port
        except Exception:
            return False
        if str(parsed.scheme or "").lower() != "https":
            return False
        if parsed.username or parsed.password or port not in (None, 443):
            return False
        return host == "calendar.google.com" or host.endswith(".googleusercontent.com")

    def __decode_vacation_ical_url(self) -> str:
        with self.__vacation_ical_lock:
            session_url = str(self.__vacation_ical_url_session or "").strip()
            protected = str(self.__vacation_ical_url_protected or "").strip()
        if session_url:
            return session_url if self.__is_allowed_vacation_ical_url(session_url) else ""
        if not protected:
            return ""
        try:
            decoded = self.__vacation_secret_store.unprotect(protected)
        except Exception:
            return ""
        cleaned = str(decoded or "").strip()
        if not self.__is_allowed_vacation_ical_url(cleaned):
            return ""
        with self.__vacation_ical_lock:
            if protected == str(self.__vacation_ical_url_protected or "").strip():
                self.__vacation_ical_url_session = cleaned
        return cleaned

    def __normalized_vacation_provider(self, value=None) -> str:
        provider = str(
            self.__vacation_calendar_provider if value is None else value
        ).strip()
        return provider if provider in VACATION_CALENDAR_PROVIDERS else "private_ical"

    def __cancel_google_calendar_oauth(self) -> None:
        with self.__vacation_ical_lock:
            cancel_event = self.__google_calendar_oauth_cancel_event
            self.__google_calendar_oauth_cancel_event = None
        if cancel_event is not None:
            try:
                cancel_event.set()
            except Exception:
                pass
        return

    def __revoke_uncommitted_google_oauth(self, envelope) -> bool:
        try:
            result = revoke_refresh_token(envelope)
        except Exception:
            result = GoogleCalendarError(
                GoogleCalendarErrorCode.TOKEN_REVOCATION_FAILED
            )
        if isinstance(result, GoogleCalendarError):
            self.__log(
                "vacation oauth rollback failed: token_revocation_failed"
            )
            return False
        self.__log("vacation oauth uncommitted grant revoked")
        return True

    def __revoke_uncommitted_google_oauth_async(self, envelope) -> bool:
        try:
            threading.Thread(
                target=lambda: self.__revoke_uncommitted_google_oauth(envelope),
                daemon=True,
            ).start()
            return True
        except Exception:
            self.__log("vacation oauth rollback worker failed")
            return False

    def __decode_google_calendar_oauth(self):
        with self.__vacation_ical_lock:
            session = str(self.__google_calendar_oauth_session or "").strip()
            protected = str(self.__google_calendar_oauth_protected or "").strip()
        serialized = session
        if not serialized and protected:
            try:
                serialized = str(
                    self.__google_calendar_oauth_secret_store.unprotect(protected)
                    or ""
                ).strip()
            except Exception:
                serialized = ""
        if not serialized:
            return None
        result = deserialize_envelope(serialized)
        if not isinstance(result, GoogleCalendarSuccess):
            return None
        canonical = serialize_envelope(result.value)
        if not isinstance(canonical, GoogleCalendarSuccess):
            return None
        with self.__vacation_ical_lock:
            if (
                (not session or session == serialized)
                and protected
                == str(self.__google_calendar_oauth_protected or "").strip()
            ):
                self.__google_calendar_oauth_session = canonical.value
        return result.value

    def __active_google_break_configuration(self):
        with self.__vacation_ical_lock:
            if self.__google_calendar_oauth_delete_pending:
                return None
        envelope = self.__decode_google_calendar_oauth()
        if envelope is None or not envelope.break_calendar_id:
            return None
        return envelope

    def __active_vacation_configuration(self):
        with self.__vacation_ical_lock:
            provider = self.__normalized_vacation_provider()
            account_secret_present = bool(
                str(self.__google_calendar_oauth_protected or "").strip()
                or str(self.__google_calendar_oauth_session or "").strip()
            )
            delete_pending = bool(self.__google_calendar_oauth_delete_pending)
        if provider == "google_oauth":
            envelope = None if delete_pending else self.__decode_google_calendar_oauth()
            if envelope is not None and envelope.vacation_calendar_id:
                serialized_result = serialize_envelope(envelope)
                if isinstance(serialized_result, GoogleCalendarSuccess):
                    fingerprint = hashlib.sha256(
                        ("google_oauth\0" + serialized_result.value).encode("utf-8")
                    ).hexdigest()
                    return "google_oauth", True, envelope, fingerprint
            return "google_oauth", account_secret_present, None, ""
        with self.__vacation_ical_lock:
            private_secret_present = bool(
                str(self.__vacation_ical_url_protected or "").strip()
                or str(self.__vacation_ical_url_session or "").strip()
            )
        url = self.__decode_vacation_ical_url()
        fingerprint = (
            hashlib.sha256(("private_ical\0" + url).encode("utf-8")).hexdigest()
            if url
            else ""
        )
        return "private_ical", private_secret_present, url or None, fingerprint

    def __current_vacation_week_start(self) -> str:
        try:
            today = self.__lib.datetime.now().date()
            return (today - timedelta(days=today.weekday())).isoformat()
        except Exception:
            return ""

    def __vacation_calendar_has_last_good(self, target_day=None) -> bool:
        with self.__vacation_ical_lock:
            has_calendar = bool(self.__vacation_ical_calendar)
            covered_week = str(self.__google_calendar_oauth_week_start or "")
        if not has_calendar:
            return False
        envelope = self.__decode_google_calendar_oauth()
        google_role_active = bool(
            envelope is not None
            and envelope.vacation_calendar_id
            and not self.__google_calendar_oauth_delete_pending
        )
        if not google_role_active:
            return True
        try:
            day = target_day or self.__lib.datetime.now().date()
            expected_week = (day - timedelta(days=day.weekday())).isoformat()
        except Exception:
            return False
        return bool(covered_week and covered_week == expected_week)

    def __clear_vacation_ical_cache(self) -> None:
        _provider, secret_present, configured, _fingerprint = (
            self.__active_vacation_configuration()
        )
        with self.__vacation_ical_lock:
            self.__vacation_ical_calendar = {}
            self.__vacation_ical_events_for_date = ""
            self.__vacation_ical_day_result = {}
            self.__vacation_ical_week_cache_calendar = None
            self.__vacation_ical_week_cache = {}
            self.__google_calendar_oauth_week_start = ""
            self.__vacation_ical_last_success_ts = None
            self.__vacation_ical_last_error = ""
            self.__vacation_ical_state = (
                "loading" if secret_present and configured is not None else "unconfigured"
            )
        return

    def get_google_calendar_status_snapshot(self) -> dict:
        envelope = self.__decode_google_calendar_oauth()
        with self.__vacation_ical_lock:
            secret_present = bool(
                str(self.__google_calendar_oauth_protected or "").strip()
                or str(self.__google_calendar_oauth_session or "").strip()
            )
            delete_pending = bool(self.__google_calendar_oauth_delete_pending)
            authorizing = self.__google_calendar_oauth_cancel_event is not None
            disconnecting = self.__google_calendar_disconnect_owner is not None
            catalog_loading = bool(self.__google_calendar_catalog_loading)
            catalog_error = str(self.__google_calendar_catalog_error or "")
            catalog_items = tuple(self.__google_calendar_catalog.items())
        configured = envelope is not None and not delete_pending
        if delete_pending or disconnecting:
            state = "disconnecting"
        elif authorizing:
            state = "authorizing"
        elif catalog_error in VACATION_STATUS_ERROR_CODES:
            state = "error"
        elif configured:
            state = "fresh"
        elif secret_present:
            state = "error"
        else:
            state = "unconfigured"
        break_handle = ""
        vacation_handle = ""
        catalog = []
        for handle, entry in catalog_items:
            try:
                label = str(entry.label)
                internal_id = entry.internal_id
            except Exception:
                continue
            catalog.append({"handle": handle, "label": label})
            if envelope is not None and internal_id == envelope.break_calendar_id:
                break_handle = handle
            if envelope is not None and internal_id == envelope.vacation_calendar_id:
                vacation_handle = handle
        return {
            "configured": configured,
            "secret_present": secret_present,
            "state": state,
            "error_code": (
                catalog_error
                if catalog_error in VACATION_STATUS_ERROR_CODES
                else (VACATION_ERROR_SECRET_UNAVAILABLE if secret_present and not configured else "")
            ),
            "catalog_loading": catalog_loading,
            "catalog": catalog,
            "break_role_configured": bool(
                envelope is not None and envelope.break_calendar_id
            ),
            "vacation_role_configured": bool(
                envelope is not None and envelope.vacation_calendar_id
            ),
            "break_role_handle": break_handle,
            "vacation_role_handle": vacation_handle,
        }

    def __google_calendar_envelope_fingerprint(self, envelope) -> str:
        serialized = serialize_envelope(envelope)
        if not isinstance(serialized, GoogleCalendarSuccess):
            return ""
        return hashlib.sha256(serialized.value.encode("utf-8")).hexdigest()

    def __replace_google_calendar_catalog(self, entries, owner=None) -> bool:
        replacement = {}
        for entry in entries or ():
            handle = secrets.token_urlsafe(24)
            while handle in replacement:
                handle = secrets.token_urlsafe(24)
            replacement[handle] = entry
        with self.__vacation_ical_lock:
            if owner is not None and self.__google_calendar_catalog_owner is not owner:
                return False
            self.__google_calendar_catalog = replacement
            self.__google_calendar_catalog_error = ""
            self.__google_calendar_catalog_loading = False
            self.__google_calendar_catalog_owner = None
        return True

    def refresh_google_calendar_catalog(self) -> tuple[bool, str | None]:
        envelope = self.__decode_google_calendar_oauth()
        fingerprint = self.__google_calendar_envelope_fingerprint(envelope)
        owner = object()
        with self.__vacation_ical_lock:
            blocked = bool(
                self.__google_calendar_oauth_delete_pending
                or self.__google_calendar_disconnect_owner is not None
            )
            if envelope is None or not fingerprint or blocked:
                return False, VACATION_ERROR_SECRET_UNAVAILABLE
            self.__google_calendar_catalog_owner = owner
            self.__google_calendar_catalog_loading = True
            self.__google_calendar_catalog_error = ""
        try:
            result = list_calendar_catalog(envelope)
        except Exception:
            result = GoogleCalendarError(GoogleCalendarErrorCode.API_UNAVAILABLE)
        current = self.__decode_google_calendar_oauth()
        current_fingerprint = self.__google_calendar_envelope_fingerprint(current)
        with self.__vacation_ical_lock:
            stale = bool(
                self.__google_calendar_catalog_owner is not owner
                or self.__google_calendar_disconnect_owner is not None
                or current_fingerprint != fingerprint
            )
            if stale:
                if self.__google_calendar_catalog_owner is owner:
                    self.__google_calendar_catalog_owner = None
                    self.__google_calendar_catalog_loading = False
                return False, GoogleCalendarErrorCode.AUTHORIZATION_CANCELLED.value
        if not isinstance(result, GoogleCalendarSuccess):
            code = (
                result.code.value
                if isinstance(result, GoogleCalendarError)
                else GoogleCalendarErrorCode.INVALID_RESPONSE.value
            )
            with self.__vacation_ical_lock:
                if self.__google_calendar_catalog_owner is not owner:
                    return False, GoogleCalendarErrorCode.AUTHORIZATION_CANCELLED.value
                self.__google_calendar_catalog = {}
                self.__google_calendar_catalog_loading = False
                self.__google_calendar_catalog_error = code
                self.__google_calendar_catalog_owner = None
            return False, code
        if not self.__replace_google_calendar_catalog(result.value, owner=owner):
            return False, GoogleCalendarErrorCode.AUTHORIZATION_CANCELLED.value
        return True, None

    def __commit_google_calendar_envelope(self, envelope) -> bool:
        with self.__vacation_ical_lock:
            if self.__google_calendar_disconnect_owner is not None:
                return False
            self.__google_calendar_catalog_owner = None
            self.__google_calendar_catalog_loading = False
        serialized = serialize_envelope(envelope)
        if not isinstance(serialized, GoogleCalendarSuccess):
            return False
        try:
            protected = str(
                self.__google_calendar_oauth_secret_store.protect(serialized.value)
                or ""
            ).strip()
        except Exception:
            protected = ""
        if not protected:
            return False
        with self.__vacation_ical_lock:
            if self.__google_calendar_disconnect_owner is not None:
                return False
            previous = self.__capture_settings_runtime_state()
            self.__google_calendar_oauth_session = serialized.value
            self.__google_calendar_oauth_protected = protected
            self.__google_calendar_oauth_delete_pending = False
            if self.__save_settings():
                return True
            self.__restore_settings_runtime_state(previous)
            return False

    def bind_google_calendar_role(
        self,
        role: str,
        handle: str,
    ) -> tuple[bool, str | None]:
        if role not in {"break", "vacation"} or type(handle) is not str:
            return False, GoogleCalendarErrorCode.INVALID_RESPONSE.value
        with self.__vacation_ical_lock:
            if self.__google_calendar_disconnect_owner is not None:
                return False, GoogleCalendarErrorCode.AUTHORIZATION_CANCELLED.value
        envelope = self.__decode_google_calendar_oauth()
        with self.__vacation_ical_lock:
            entry = self.__google_calendar_catalog.get(handle)
        if envelope is None or entry is None:
            return False, GoogleCalendarErrorCode.CALENDAR_NOT_FOUND.value
        result = bind_calendar_role(envelope, role, entry)
        if not isinstance(result, GoogleCalendarSuccess):
            return False, result.code.value
        if not self.__commit_google_calendar_envelope(result.value):
            return False, VACATION_ERROR_SECRET_UNAVAILABLE
        if role == "break":
            self.__ical_parsed_events = []
            self.__ical_events_for_date = ""
            self.__ical_matched = []
            self.__start_ical_polling()
        else:
            self.__clear_vacation_ical_cache()
            self.__start_vacation_ical_polling()
        return True, None

    def clear_google_calendar_role(
        self,
        role: str,
    ) -> tuple[bool, str | None]:
        if role not in {"break", "vacation"}:
            return False, GoogleCalendarErrorCode.INVALID_RESPONSE.value
        with self.__vacation_ical_lock:
            if self.__google_calendar_disconnect_owner is not None:
                return False, GoogleCalendarErrorCode.AUTHORIZATION_CANCELLED.value
        envelope = self.__decode_google_calendar_oauth()
        if envelope is None:
            return False, VACATION_ERROR_SECRET_UNAVAILABLE
        result = clear_calendar_role(envelope, role)
        if not isinstance(result, GoogleCalendarSuccess):
            return False, result.code.value
        if not self.__commit_google_calendar_envelope(result.value):
            return False, VACATION_ERROR_SECRET_UNAVAILABLE
        if role == "break":
            self.__ical_parsed_events = []
            self.__ical_events_for_date = ""
            self.__ical_matched = []
            self.__start_ical_polling()
        else:
            self.__clear_vacation_ical_cache()
            self.__start_vacation_ical_polling()
        return True, None

    def get_vacation_ical_status_snapshot(self) -> dict:
        provider, secret_present, configuration, _fingerprint = (
            self.__active_vacation_configuration()
        )
        oauth_configured = (
            not bool(self.__google_calendar_oauth_delete_pending)
            and self.__decode_google_calendar_oauth() is not None
        )
        with self.__vacation_ical_lock:
            last_success = self.__vacation_ical_last_success_ts
            last_error = str(self.__vacation_ical_last_error or "").strip()
            fetch_running = self.__vacation_ical_fetch_owner is not None
            state = str(self.__vacation_ical_state or "error").strip().lower()
        configured = configuration is not None
        has_last_good = self.__vacation_calendar_has_last_good()
        error_code = last_error
        authorizing = (
            provider == "google_oauth"
            and state == "authorizing"
            and fetch_running
        )
        if authorizing:
            error_code = ""
        elif not secret_present:
            state = "unconfigured"
            error_code = ""
        elif not configured:
            state = "error"
            error_code = VACATION_ERROR_SECRET_UNAVAILABLE
        elif state not in VACATION_STATES:
            state = "error"
            error_code = error_code or VACATION_ERROR_FETCH_FAILED
        if state == "error" and not error_code:
            error_code = VACATION_ERROR_FETCH_FAILED
        elif error_code and error_code not in VACATION_STATUS_ERROR_CODES:
            error_code = VACATION_ERROR_FETCH_FAILED
        return {
            "provider": provider,
            "oauth_configured": oauth_configured,
            "secret_present": secret_present,
            "configured": configured,
            "expected_calendar_name": "",
            "observed_calendar_name": "",
            "state": state,
            "last_success_ts": last_success,
            "error_code": error_code,
            "fetch_running": fetch_running,
            "has_last_good": has_last_good,
            "automatic_prompt_allowed": state in {"unconfigured", "fresh"},
        }

    def __fetch_vacation_calendar_text(
        self,
        url: str,
        timeout_sec: float = DEFAULT_POLL_TIMEOUT_SEC,
    ) -> CalendarSuccess[str] | CalendarError:
        cleaned = str(url or "").strip()
        if not self.__is_allowed_vacation_ical_url(cleaned):
            return CalendarError(CalendarErrorCode.INVALID_ENDPOINT)
        validator = self.__is_allowed_vacation_ical_url

        class VacationRedirectHandler(urllib.request.HTTPRedirectHandler):
            def redirect_request(
                handler_self,
                request,
                fp,
                code,
                message,
                headers,
                new_url,
            ):
                absolute_url = urllib.parse.urljoin(request.full_url, new_url)
                if not validator(absolute_url):
                    try:
                        login_host = (
                            urllib.parse.urlparse(absolute_url).hostname or ""
                        ).rstrip(".").lower()
                    except Exception:
                        login_host = ""
                    if login_host in {"accounts.google.com", "login.microsoftonline.com"}:
                        raise _VacationAuthenticationRequired() from None
                    raise _VacationRedirectRejected() from None
                return super().redirect_request(
                    request,
                    fp,
                    code,
                    message,
                    headers,
                    absolute_url,
                )

        def http_error_for(status) -> CalendarError | None:
            try:
                code = int(status)
            except Exception:
                return None
            if code in {401, 403}:
                return CalendarError(CalendarErrorCode.AUTHENTICATION_REQUIRED)
            if 400 <= code <= 499:
                return CalendarError(CalendarErrorCode.HTTP_4XX)
            if 500 <= code <= 599:
                return CalendarError(CalendarErrorCode.HTTP_5XX)
            if 300 <= code <= 399:
                return CalendarError(CalendarErrorCode.REDIRECT_REJECTED)
            return None

        try:
            request = urllib.request.Request(
                cleaned,
                headers={
                    "User-Agent": "windows-supporter/vacation-ical",
                    "Accept": "text/calendar",
                    "Accept-Encoding": "gzip, identity",
                },
            )
            opener = urllib.request.build_opener(VacationRedirectHandler())
            with opener.open(
                request,
                timeout=max(5.0, float(timeout_sec)),
            ) as response:
                final_url = str(response.geturl() or "").strip()
                if not self.__is_allowed_vacation_ical_url(final_url):
                    return CalendarError(CalendarErrorCode.REDIRECT_REJECTED)
                status = getattr(response, "status", None)
                if status is None:
                    getcode = getattr(response, "getcode", None)
                    status = getcode() if callable(getcode) else None
                http_error = http_error_for(status)
                if http_error is not None:
                    return http_error
                return decode_calendar_response(response)
        except _VacationAuthenticationRequired:
            return CalendarError(CalendarErrorCode.AUTHENTICATION_REQUIRED)
        except _VacationRedirectRejected:
            return CalendarError(CalendarErrorCode.REDIRECT_REJECTED)
        except urllib.error.HTTPError as exc:
            return http_error_for(getattr(exc, "code", None)) or CalendarError(
                CalendarErrorCode.DNS_OR_CONNECT
            )
        except (TimeoutError, socket.timeout):
            return CalendarError(CalendarErrorCode.TIMEOUT)
        except (ssl.SSLCertVerificationError, ssl.CertificateError, ssl.SSLError):
            return CalendarError(CalendarErrorCode.TLS_VALIDATION)
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", None)
            if isinstance(reason, (TimeoutError, socket.timeout)):
                return CalendarError(CalendarErrorCode.TIMEOUT)
            if isinstance(
                reason,
                (ssl.SSLCertVerificationError, ssl.CertificateError, ssl.SSLError),
            ):
                return CalendarError(CalendarErrorCode.TLS_VALIDATION)
            return CalendarError(CalendarErrorCode.DNS_OR_CONNECT)
        except (ConnectionError, socket.gaierror, OSError):
            return CalendarError(CalendarErrorCode.DNS_OR_CONNECT)
        except Exception:
            return CalendarError(CalendarErrorCode.DNS_OR_CONNECT)

    def __cancel_vacation_ical_after(self) -> None:
        root = self.__root
        after_id = self.__vacation_ical_after_id
        self.__vacation_ical_after_id = None
        if root is None or after_id is None:
            return
        try:
            root.after_cancel(after_id)
        except Exception:
            pass
        return

    def begin_google_calendar_oauth(self) -> tuple[bool, str | None]:
        with self.__vacation_ical_lock:
            if self.__google_calendar_disconnect_owner is not None:
                return False, GoogleCalendarErrorCode.AUTHORIZATION_CANCELLED.value
        config_result = load_bundled_desktop_client_config()
        if isinstance(config_result, GoogleCalendarError):
            return False, config_result.code.value
        if not isinstance(config_result, GoogleCalendarSuccess):
            return False, GoogleCalendarErrorCode.CLIENT_CONFIG_INVALID.value
        root = self.__root
        if root is None or not self.__background_active:
            return False, VACATION_ERROR_FETCH_FAILED

        self.__cancel_google_calendar_oauth()
        cancel_event = threading.Event()
        with self.__vacation_ical_lock:
            if self.__google_calendar_disconnect_owner is not None:
                return False, GoogleCalendarErrorCode.AUTHORIZATION_CANCELLED.value
            self.__cancel_vacation_ical_after()
            self.__vacation_ical_generation += 1
            generation = int(self.__vacation_ical_generation)
            auth_owner = (generation, object())
            self.__google_calendar_oauth_cancel_event = cancel_event
            self.__vacation_ical_fetch_owner = auth_owner
            self.__google_calendar_catalog_owner = None
            self.__google_calendar_catalog_loading = False
            self.__google_calendar_catalog = {}
            self.__google_calendar_catalog_error = ""

        def worker() -> None:
            try:
                auth_result = authorize_desktop(
                    config_result.value,
                    cancel_event=cancel_event,
                )
            except Exception:
                auth_result = GoogleCalendarError(
                    GoogleCalendarErrorCode.INVALID_RESPONSE
                )
            grant_envelope = (
                auth_result.value
                if isinstance(auth_result, GoogleCalendarSuccess)
                else None
            )
            catalog_result = None
            if grant_envelope is not None and not cancel_event.is_set():
                try:
                    catalog_result = list_calendar_catalog(grant_envelope)
                except Exception:
                    catalog_result = GoogleCalendarError(
                        GoogleCalendarErrorCode.API_UNAVAILABLE
                    )
            grant_settled = threading.Event()

            def rollback_sync() -> bool:
                if grant_envelope is None or grant_settled.is_set():
                    return True
                grant_settled.set()
                return self.__revoke_uncommitted_google_oauth(grant_envelope)

            def rollback_async() -> bool:
                if grant_envelope is None or grant_settled.is_set():
                    return True
                if self.__revoke_uncommitted_google_oauth_async(
                    grant_envelope
                ):
                    grant_settled.set()
                    return True
                return rollback_sync()

            if grant_envelope is not None and cancel_event.is_set():
                revoked = rollback_sync()
                auth_result = GoogleCalendarError(
                    GoogleCalendarErrorCode.AUTHORIZATION_CANCELLED
                    if revoked
                    else GoogleCalendarErrorCode.TOKEN_REVOCATION_FAILED
                )
            serialized = ""
            protected = ""
            failure_code = VACATION_ERROR_FETCH_FAILED
            if isinstance(auth_result, GoogleCalendarError):
                failure_code = auth_result.code.value
            elif isinstance(auth_result, GoogleCalendarSuccess):
                serialized_result = serialize_envelope(auth_result.value)
                if isinstance(serialized_result, GoogleCalendarSuccess):
                    serialized = serialized_result.value
                    try:
                        protected = str(
                            self.__google_calendar_oauth_secret_store.protect(
                                serialized
                            )
                            or ""
                        ).strip()
                    except Exception:
                        protected = ""
                    failure_code = (
                        "" if protected else VACATION_ERROR_SECRET_UNAVAILABLE
                    )
                else:
                    failure_code = VACATION_ERROR_SECRET_UNAVAILABLE

            if failure_code and grant_envelope is not None:
                if not rollback_sync():
                    failure_code = (
                        GoogleCalendarErrorCode.TOKEN_REVOCATION_FAILED.value
                    )

            apply_started = threading.Event()
            apply_done = threading.Event()
            restart_private_on_ui = threading.Event()

            def clear_authorization_claim(error_code="") -> bool:
                released = False
                with self.__vacation_ical_lock:
                    if self.__vacation_ical_fetch_owner is auth_owner:
                        self.__vacation_ical_fetch_owner = None
                        released = True
                    if self.__google_calendar_oauth_cancel_event is cancel_event:
                        self.__google_calendar_oauth_cancel_event = None
                    if error_code:
                        self.__google_calendar_catalog_error = error_code
                return released

            def restart_private_polling() -> None:
                with self.__vacation_ical_lock:
                    should_restart = (
                        self.__normalized_vacation_provider() == "private_ical"
                        and self.__google_calendar_disconnect_owner is None
                    )
                if should_restart:
                    self.__start_vacation_ical_polling()

            def apply_result_body() -> None:
                with self.__vacation_ical_lock:
                    if self.__vacation_ical_fetch_owner is not auth_owner:
                        rollback_async()
                        return
                    if self.__google_calendar_oauth_cancel_event is cancel_event:
                        self.__google_calendar_oauth_cancel_event = None
                    if (
                        cancel_event.is_set()
                        or generation != int(self.__vacation_ical_generation)
                        or root is not self.__root
                        or not self.__background_active
                    ):
                        self.__vacation_ical_fetch_owner = None
                        rollback_async()
                        restart_private_polling()
                        return
                    if failure_code:
                        self.__vacation_ical_fetch_owner = None
                        stable_code = (
                            failure_code
                            if failure_code in VACATION_STATUS_ERROR_CODES
                            else VACATION_ERROR_FETCH_FAILED
                        )
                        self.__google_calendar_catalog_error = stable_code
                        self.__log(
                            f"google calendar authorization failed: {stable_code}"
                        )
                        restart_private_polling()
                        return
                    previous_protected = self.__google_calendar_oauth_protected
                    previous_session = self.__google_calendar_oauth_session
                    previous_delete_pending = (
                        self.__google_calendar_oauth_delete_pending
                    )
                    self.__google_calendar_oauth_protected = protected
                    self.__google_calendar_oauth_session = serialized
                    self.__google_calendar_oauth_delete_pending = False
                if not self.__save_settings():
                    rollback_async()
                    with self.__vacation_ical_lock:
                        if self.__vacation_ical_fetch_owner is not auth_owner:
                            return
                        self.__google_calendar_oauth_protected = previous_protected
                        self.__google_calendar_oauth_session = previous_session
                        self.__google_calendar_oauth_delete_pending = (
                            previous_delete_pending
                        )
                        self.__vacation_ical_fetch_owner = None
                        self.__google_calendar_catalog_error = (
                            VACATION_ERROR_SECRET_UNAVAILABLE
                        )
                    self.__log(
                        "google calendar authorization failed: secret_unavailable"
                    )
                    restart_private_polling()
                    return
                owner_lost = False
                restore_needed = False
                with self.__vacation_ical_lock:
                    if self.__vacation_ical_fetch_owner is not auth_owner:
                        owner_lost = True
                        if (
                            self.__google_calendar_oauth_protected == protected
                            and self.__google_calendar_oauth_session == serialized
                        ):
                            self.__google_calendar_oauth_protected = (
                                previous_protected
                            )
                            self.__google_calendar_oauth_session = previous_session
                            self.__google_calendar_oauth_delete_pending = (
                                previous_delete_pending
                            )
                            restore_needed = True
                    else:
                        grant_settled.set()
                        self.__google_calendar_oauth_delete_pending = False
                        self.__vacation_ical_fetch_owner = None
                        if isinstance(catalog_result, GoogleCalendarSuccess):
                            catalog_entries = catalog_result.value
                            catalog_error = ""
                        else:
                            catalog_entries = ()
                            catalog_error = (
                                catalog_result.code.value
                                if isinstance(catalog_result, GoogleCalendarError)
                                else GoogleCalendarErrorCode.INVALID_RESPONSE.value
                            )
                if owner_lost:
                    if restore_needed:
                        self.__save_settings()
                    rollback_async()
                    return
                if catalog_entries:
                    self.__replace_google_calendar_catalog(catalog_entries)
                else:
                    with self.__vacation_ical_lock:
                        self.__google_calendar_catalog = {}
                        self.__google_calendar_catalog_loading = False
                        self.__google_calendar_catalog_error = catalog_error
                self.__log("google calendar authorization completed")
                self.__start_ical_polling()
                self.__start_vacation_ical_polling()

            def apply_result() -> None:
                apply_started.set()
                try:
                    apply_result_body()
                finally:
                    if restart_private_on_ui.is_set():
                        restart_private_polling()
                    apply_done.set()

            queued = self.__ui_safe(root, apply_result)
            if not queued:
                rollback_sync()
                clear_authorization_claim(VACATION_ERROR_FETCH_FAILED)
            elif not apply_done.wait(5.0):
                if not apply_started.is_set():
                    restart_private_on_ui.set()
                    clear_authorization_claim(VACATION_ERROR_FETCH_FAILED)
                    with self.__vacation_ical_lock:
                        self.__vacation_ical_state = "error"
                        self.__vacation_ical_last_error = (
                            VACATION_ERROR_FETCH_FAILED
                        )
                    rollback_sync()
                else:
                    apply_done.wait()

        try:
            threading.Thread(target=worker, daemon=True).start()
        except Exception:
            with self.__vacation_ical_lock:
                if self.__vacation_ical_fetch_owner is auth_owner:
                    self.__vacation_ical_fetch_owner = None
                    if self.__google_calendar_oauth_cancel_event is cancel_event:
                        self.__google_calendar_oauth_cancel_event = None
                    self.__vacation_ical_state = "error"
                    self.__vacation_ical_last_error = VACATION_ERROR_FETCH_FAILED
            self.__log("vacation oauth authorization worker failed")
            if self.__normalized_vacation_provider() == "private_ical":
                self.__start_vacation_ical_polling()
            return False, VACATION_ERROR_FETCH_FAILED
        return True, None

    def disconnect_google_calendar_oauth(self) -> tuple[bool, str | None]:
        with self.__vacation_ical_lock:
            if self.__google_calendar_disconnect_owner is not None:
                return True, None
            self.__vacation_ical_generation += 1
            generation = int(self.__vacation_ical_generation)
            revoke_owner = (generation, object())
            self.__vacation_ical_fetch_owner = revoke_owner
            self.__google_calendar_disconnect_owner = revoke_owner
            self.__google_calendar_catalog_owner = None
            self.__google_calendar_catalog_loading = False
            self.__vacation_ical_state = "disconnecting"
            self.__vacation_ical_last_error = ""
            secret_present = bool(
                str(self.__google_calendar_oauth_protected or "").strip()
                or str(self.__google_calendar_oauth_session or "").strip()
            )
            delete_pending = bool(
                self.__google_calendar_oauth_delete_pending
            )
            stored_protected = str(
                self.__google_calendar_oauth_protected or ""
            ).strip()
            stored_session = str(
                self.__google_calendar_oauth_session or ""
            ).strip()
        self.__cancel_vacation_ical_after()
        self.__cancel_google_calendar_oauth()
        envelope = self.__decode_google_calendar_oauth()

        def complete_local_delete(revoked: bool) -> bool:
            with self.__vacation_ical_lock:
                if self.__google_calendar_disconnect_owner is not revoke_owner:
                    return False
            previous_runtime_state = self.__capture_settings_runtime_state()
            with self.__vacation_ical_lock:
                self.__google_calendar_oauth_delete_pending = False
                self.__google_calendar_oauth_protected = ""
                self.__google_calendar_oauth_session = ""
                self.__google_calendar_oauth_week_start = ""
                self.__google_calendar_catalog = {}
                self.__google_calendar_catalog_error = ""
                self.__google_calendar_catalog_loading = False
                self.__google_calendar_catalog_owner = None
                self.__ical_parsed_events = []
                self.__ical_events_for_date = ""
                self.__ical_matched = []
                self.__vacation_ical_calendar = {}
                self.__vacation_ical_events_for_date = ""
                self.__vacation_ical_day_result = {}
                self.__vacation_ical_week_cache_calendar = None
                self.__vacation_ical_week_cache = {}
                self.__vacation_ical_last_success_ts = None
                self.__vacation_ical_last_error = ""
                self.__vacation_ical_state = "disconnecting"
            if not self.__save_settings():
                self.__restore_settings_runtime_state(previous_runtime_state)
                with self.__vacation_ical_lock:
                    self.__google_calendar_oauth_delete_pending = bool(
                        revoked
                    )
                    self.__google_calendar_disconnect_owner = None
                    if self.__vacation_ical_fetch_owner is revoke_owner:
                        self.__vacation_ical_fetch_owner = None
                    self.__vacation_ical_state = "error"
                    self.__vacation_ical_last_error = (
                        VACATION_ERROR_SECRET_UNAVAILABLE
                    )
                self.__log("vacation oauth disconnect local save failed")
                return False
            with self.__vacation_ical_lock:
                if self.__google_calendar_disconnect_owner is not revoke_owner:
                    return False
                self.__google_calendar_oauth_delete_pending = False
                self.__google_calendar_disconnect_owner = None
                if self.__vacation_ical_fetch_owner is revoke_owner:
                    self.__vacation_ical_fetch_owner = None
                self.__vacation_ical_state = "unconfigured"
                self.__vacation_ical_last_error = ""
            self.__start_ical_polling()
            self.__start_vacation_ical_polling()
            return True

        def record_revoked_pending() -> bool:
            with self.__vacation_ical_lock:
                if (
                    self.__google_calendar_disconnect_owner is not revoke_owner
                    or str(self.__google_calendar_oauth_protected or "").strip()
                    != stored_protected
                    or str(self.__google_calendar_oauth_session or "").strip()
                    != stored_session
                ):
                    if self.__google_calendar_disconnect_owner is revoke_owner:
                        self.__google_calendar_disconnect_owner = None
                    if self.__vacation_ical_fetch_owner is revoke_owner:
                        self.__vacation_ical_fetch_owner = None
                    self.__vacation_ical_state = "error"
                    self.__vacation_ical_last_error = (
                        VACATION_ERROR_SECRET_UNAVAILABLE
                    )
                    return False
                self.__google_calendar_oauth_delete_pending = True
                self.__vacation_ical_state = "disconnecting"
                self.__vacation_ical_last_error = ""
            if self.__save_settings():
                return True
            with self.__vacation_ical_lock:
                self.__google_calendar_disconnect_owner = None
                if self.__vacation_ical_fetch_owner is revoke_owner:
                    self.__vacation_ical_fetch_owner = None
                self.__vacation_ical_state = "error"
                self.__vacation_ical_last_error = (
                    VACATION_ERROR_SECRET_UNAVAILABLE
                )
            self.__log("vacation oauth revoke receipt save failed")
            return False

        if delete_pending:
            if complete_local_delete(True):
                self.__log("vacation oauth revoked grant removed locally")
                return True, None
            return False, VACATION_ERROR_SECRET_UNAVAILABLE

        if envelope is None:
            if secret_present:
                with self.__vacation_ical_lock:
                    self.__google_calendar_disconnect_owner = None
                    if self.__vacation_ical_fetch_owner is revoke_owner:
                        self.__vacation_ical_fetch_owner = None
                    self.__vacation_ical_state = "error"
                    self.__vacation_ical_last_error = (
                        VACATION_ERROR_SECRET_UNAVAILABLE
                    )
                return False, VACATION_ERROR_SECRET_UNAVAILABLE
            if complete_local_delete(False):
                return True, None
            return False, VACATION_ERROR_SECRET_UNAVAILABLE

        def worker() -> None:
            try:
                revoke_result = revoke_refresh_token(envelope)
            except Exception:
                revoke_result = GoogleCalendarError(
                    GoogleCalendarErrorCode.TOKEN_REVOCATION_FAILED
                )

            completion_lock = threading.Lock()
            completion_claimed = False
            apply_done = threading.Event()

            def apply_result_body() -> None:
                with self.__vacation_ical_lock:
                    if self.__google_calendar_disconnect_owner is not revoke_owner:
                        return
                    if self.__vacation_ical_fetch_owner is revoke_owner:
                        self.__vacation_ical_fetch_owner = None
                    if isinstance(revoke_result, GoogleCalendarError):
                        self.__google_calendar_disconnect_owner = None
                        self.__google_calendar_catalog_error = (
                            GoogleCalendarErrorCode.TOKEN_REVOCATION_FAILED.value
                        )
                        self.__vacation_ical_state = "error"
                        self.__vacation_ical_last_error = (
                            GoogleCalendarErrorCode.TOKEN_REVOCATION_FAILED.value
                        )
                        self.__log(
                            "vacation oauth disconnect failed: "
                            "token_revocation_failed"
                        )
                        return
                if not record_revoked_pending():
                    return
                if not complete_local_delete(True):
                    return
                self.__log("vacation oauth disconnected and grant revoked")

            def apply_result() -> None:
                nonlocal completion_claimed
                with completion_lock:
                    if completion_claimed:
                        return
                    completion_claimed = True
                try:
                    apply_result_body()
                finally:
                    apply_done.set()

            queued = self.__ui_safe(self.__root, apply_result)
            if not queued:
                apply_result()
            elif not apply_done.wait(5.0):
                apply_result()
                apply_done.wait()

        try:
            threading.Thread(target=worker, daemon=True).start()
        except Exception:
            with self.__vacation_ical_lock:
                if self.__google_calendar_disconnect_owner is revoke_owner:
                    self.__google_calendar_disconnect_owner = None
                if self.__vacation_ical_fetch_owner is revoke_owner:
                    self.__vacation_ical_fetch_owner = None
                    self.__google_calendar_catalog_error = (
                        GoogleCalendarErrorCode.TOKEN_REVOCATION_FAILED.value
                    )
                    self.__vacation_ical_state = "error"
                    self.__vacation_ical_last_error = (
                        GoogleCalendarErrorCode.TOKEN_REVOCATION_FAILED.value
                    )
            return False, GoogleCalendarErrorCode.TOKEN_REVOCATION_FAILED.value
        return True, None

    def retry_vacation_ical(self) -> tuple[bool, str | None]:
        """Immediately recheck the selected provider without exposing secrets."""

        with self.__vacation_ical_lock:
            if self.__google_calendar_disconnect_owner is not None:
                return False, GoogleCalendarErrorCode.AUTHORIZATION_CANCELLED.value
        _provider, secret_present, configuration, _fingerprint = (
            self.__active_vacation_configuration()
        )
        has_last_good = self.__vacation_calendar_has_last_good()
        if not secret_present or configuration is None:
            with self.__vacation_ical_lock:
                if secret_present:
                    self.__vacation_ical_state = "error"
                    self.__vacation_ical_last_error = (
                        VACATION_ERROR_SECRET_UNAVAILABLE
                    )
            return False, VACATION_ERROR_SECRET_UNAVAILABLE
        if self.__root is None or not self.__background_active:
            return False, VACATION_ERROR_FETCH_FAILED

        self.__cancel_vacation_ical_after()
        with self.__vacation_ical_lock:
            if self.__google_calendar_disconnect_owner is not None:
                return False, GoogleCalendarErrorCode.AUTHORIZATION_CANCELLED.value
            self.__vacation_ical_generation += 1
            generation = int(self.__vacation_ical_generation)
            self.__vacation_ical_fetch_owner = None
            self.__vacation_ical_state = "stale" if has_last_good else "loading"
            self.__vacation_ical_last_error = ""
        self.__vacation_ical_tick(generation)
        return True, None

    def __schedule_vacation_ical_tick(
        self,
        initial_delay_sec: float = 2.0,
        generation: int | None = None,
    ) -> None:
        with self.__vacation_ical_lock:
            current_generation = int(self.__vacation_ical_generation)
            if self.__google_calendar_disconnect_owner is not None:
                return
            target_generation = (
                current_generation if generation is None else int(generation)
            )
            if target_generation != current_generation:
                return
        root = self.__root
        _provider, _secret_present, configuration, _fingerprint = (
            self.__active_vacation_configuration()
        )
        if root is None or not self.__background_active or configuration is None:
            return
        interval_sec = max(
            60.0,
            float(self.__vacation_ical_poll_interval_sec or 900.0),
        )
        delay_sec = (
            max(1.0, float(initial_delay_sec))
            if initial_delay_sec == 2.0
            else min(max(1.0, float(initial_delay_sec)), interval_sec)
        )
        self.__cancel_vacation_ical_after()
        try:
            self.__vacation_ical_after_id = root.after(
                int(delay_sec * 1000),
                lambda generation=target_generation: self.__vacation_ical_tick(
                    generation
                ),
            )
        except Exception:
            self.__vacation_ical_after_id = None
        return

    def __start_vacation_ical_polling(self) -> None:
        self.__cancel_vacation_ical_after()
        provider, secret_present, configuration, _fingerprint = (
            self.__active_vacation_configuration()
        )
        has_last_good = self.__vacation_calendar_has_last_good()
        with self.__vacation_ical_lock:
            if self.__google_calendar_disconnect_owner is not None:
                return
            self.__vacation_ical_generation += 1
            generation = int(self.__vacation_ical_generation)
            self.__vacation_ical_fetch_owner = None
            self.__vacation_ical_observed_calendar_name = ""
            if not secret_present:
                self.__vacation_ical_state = "unconfigured"
                self.__vacation_ical_last_error = ""
            elif configuration is None:
                self.__vacation_ical_state = "error"
                self.__vacation_ical_last_error = (
                    VACATION_ERROR_SECRET_UNAVAILABLE
                )
            else:
                self.__vacation_ical_state = (
                    "stale" if has_last_good else "loading"
                )
                if provider == "google_oauth" and not has_last_good:
                    self.__google_calendar_oauth_week_start = ""
        if not self.__background_active or configuration is None:
            return
        self.__schedule_vacation_ical_tick(
            initial_delay_sec=2.0,
            generation=generation,
        )
        return

    def __vacation_ical_tick(self, generation: int | None = None) -> None:
        with self.__vacation_ical_lock:
            current_generation = int(self.__vacation_ical_generation)
            target_generation = (
                current_generation if generation is None else int(generation)
            )
            if (
                target_generation != current_generation
                or not self.__background_active
                or self.__google_calendar_disconnect_owner is not None
            ):
                return
            root = self.__root
            fetch_running = self.__vacation_ical_fetch_owner is not None
        if root is None:
            return
        self.__cancel_vacation_ical_after()
        if fetch_running:
            self.__schedule_vacation_ical_tick(
                initial_delay_sec=2.0,
                generation=target_generation,
            )
            return
        provider, _secret_present, configuration, configuration_fingerprint = (
            self.__active_vacation_configuration()
        )
        if configuration is None or not configuration_fingerprint:
            return
        expected_name = VACATION_EXPECTED_CALENDAR_NAME
        try:
            now_day = self.__lib.datetime.now().date()
            week_start = now_day - timedelta(days=now_day.weekday())
            week_start_key = week_start.isoformat()
        except Exception:
            return
        with self.__vacation_ical_lock:
            if (
                self.__google_calendar_disconnect_owner is not None
                or target_generation != int(self.__vacation_ical_generation)
                or not self.__background_active
                or self.__vacation_ical_fetch_owner is not None
            ):
                return
            fetch_owner = (target_generation, object())
            self.__vacation_ical_fetch_owner = fetch_owner
            self.__vacation_ical_state = (
                "stale" if self.__vacation_calendar_has_last_good() else "loading"
            )

        def worker() -> None:
            compiled_calendar = None
            parse_succeeded = False
            calendar_matches = False
            failure_code = VACATION_ERROR_FETCH_FAILED
            if provider == "google_oauth":
                try:
                    fetch_result = fetch_vacation_calendar(
                        configuration,
                        week_start,
                        float(DEFAULT_POLL_TIMEOUT_SEC),
                    )
                except Exception:
                    fetch_result = GoogleCalendarError(
                        GoogleCalendarErrorCode.API_UNAVAILABLE
                    )
                if isinstance(fetch_result, GoogleCalendarError):
                    failure_code = fetch_result.code.value
                elif (
                    isinstance(fetch_result, GoogleCalendarSuccess)
                    and isinstance(fetch_result.value, dict)
                    and fetch_result.value.get("calendar_matched") is True
                ):
                    compiled_calendar = fetch_result.value
                    parse_succeeded = True
                    calendar_matches = True
                    failure_code = ""
                else:
                    failure_code = GoogleCalendarErrorCode.INVALID_RESPONSE.value
            else:
                fetch_result = self.__fetch_vacation_calendar_text(
                    configuration,
                    float(DEFAULT_POLL_TIMEOUT_SEC),
                )
                parsed_calendar = None
                if isinstance(fetch_result, CalendarError):
                    failure_code = fetch_result.code.value
                elif isinstance(fetch_result, CalendarSuccess):
                    try:
                        parse_result = parse_calendar_document(fetch_result.value)
                    except Exception:
                        parse_result = CalendarError(CalendarErrorCode.INVALID_ICAL)
                    if isinstance(parse_result, CalendarSuccess) and isinstance(
                        parse_result.value,
                        dict,
                    ):
                        parsed_calendar = parse_result.value
                        parse_succeeded = True
                        failure_code = ""
                    elif isinstance(parse_result, CalendarError):
                        failure_code = parse_result.code.value
                    else:
                        failure_code = CalendarErrorCode.INVALID_ICAL.value
                observed_name = ""
                if isinstance(parsed_calendar, dict):
                    observed_name = str(
                        parsed_calendar.get("calendar_name") or ""
                    ).strip()
                calendar_matches = bool(
                    parse_succeeded and observed_name == expected_name
                )
                if calendar_matches:
                    try:
                        candidate = compile_vacation_calendar(
                            parsed_calendar,
                            expected_name,
                        )
                    except Exception:
                        candidate = None
                    if (
                        isinstance(candidate, dict)
                        and candidate.get("calendar_matched") is True
                    ):
                        compiled_calendar = candidate
                    else:
                        parse_succeeded = False
                        failure_code = CalendarErrorCode.INVALID_ICAL.value
                parsed_calendar = None
                observed_name = ""

            def apply_result() -> None:
                with self.__vacation_ical_lock:
                    if self.__vacation_ical_fetch_owner is not fetch_owner:
                        return
                    self.__vacation_ical_fetch_owner = None
                if target_generation != int(self.__vacation_ical_generation):
                    return
                (
                    current_provider,
                    _current_secret_present,
                    current_configuration,
                    current_fingerprint,
                ) = self.__active_vacation_configuration()
                if (
                    current_provider != provider
                    or current_configuration is None
                    or current_fingerprint != configuration_fingerprint
                ):
                    self.__schedule_vacation_ical_tick(
                        initial_delay_sec=2.0,
                        generation=target_generation,
                    )
                    return

                log_message = ""
                with self.__vacation_ical_lock:
                    self.__vacation_ical_observed_calendar_name = ""
                    if not parse_succeeded:
                        stable_code = (
                            failure_code
                            if failure_code in VACATION_STATUS_ERROR_CODES
                            else VACATION_ERROR_FETCH_FAILED
                        )
                        self.__vacation_ical_state = "error"
                        self.__vacation_ical_last_error = stable_code
                        log_message = (
                            f"vacation calendar failed: {stable_code}; "
                            "last-good retained"
                        )
                    elif not calendar_matches:
                        self.__vacation_ical_state = "error"
                        self.__vacation_ical_last_error = (
                            VACATION_ERROR_NAME_MISMATCH
                        )
                        log_message = (
                            "vacation calendar failed: calendar_name_mismatch; "
                            "last-good retained"
                        )
                    else:
                        self.__vacation_ical_state = "fresh"
                        self.__vacation_ical_last_error = ""
                        self.__vacation_ical_last_success_ts = (
                            self.__lib.datetime.now().isoformat(
                                timespec="seconds"
                            )
                        )
                        self.__vacation_ical_calendar = compiled_calendar
                        self.__google_calendar_oauth_week_start = (
                            week_start_key if provider == "google_oauth" else ""
                        )
                        self.__vacation_ical_events_for_date = ""
                        self.__vacation_ical_day_result = {}
                        self.__vacation_ical_week_cache_calendar = None
                        self.__vacation_ical_week_cache = {}
                        log_message = "vacation calendar cached"
                if log_message:
                    self.__log(log_message)
                self.__schedule_vacation_ical_tick(
                    initial_delay_sec=self.__vacation_ical_poll_interval_sec,
                    generation=target_generation,
                )

            if not self.__ui_safe(root, apply_result):
                with self.__vacation_ical_lock:
                    if self.__vacation_ical_fetch_owner is fetch_owner:
                        self.__vacation_ical_fetch_owner = None
                        self.__google_calendar_catalog_error = (
                            VACATION_ERROR_FETCH_FAILED
                        )

        try:
            threading.Thread(target=worker, daemon=True).start()
        except Exception:
            with self.__vacation_ical_lock:
                if self.__vacation_ical_fetch_owner is not fetch_owner:
                    return
                self.__vacation_ical_fetch_owner = None
            if (
                target_generation != int(self.__vacation_ical_generation)
                or not self.__background_active
            ):
                return
            with self.__vacation_ical_lock:
                self.__vacation_ical_state = "error"
                self.__vacation_ical_last_error = VACATION_ERROR_FETCH_FAILED
            self.__log("vacation calendar fetch worker failed; last-good retained")
            self.__schedule_vacation_ical_tick(
                initial_delay_sec=self.__vacation_ical_poll_interval_sec,
                generation=target_generation,
            )
        return

    def __ensure_vacation_ical_day_cache(self, now) -> dict:
        try:
            key = now.strftime("%Y-%m-%d")
            target_day = now.date()
        except Exception:
            return {}
        with self.__vacation_ical_lock:
            if self.__vacation_ical_events_for_date == key:
                return dict(self.__vacation_ical_day_result)
            calendar = self.__vacation_ical_calendar
        try:
            result = vacation_events_for_day(
                calendar,
                VACATION_EXPECTED_CALENDAR_NAME,
                target_day,
            )
        except Exception:
            result = {}
        result = self.__calculation_only_vacation_result(result)
        with self.__vacation_ical_lock:
            if calendar is not self.__vacation_ical_calendar:
                return {}
            self.__vacation_ical_events_for_date = key
            self.__vacation_ical_day_result = result
            return dict(result)

    def __build_overview_rows(
        self,
        days: list[dict],
        daily_target_minutes: int,
        snapshot=None,
    ) -> list[tuple[str, str]]:
        _ = (days, daily_target_minutes)
        now = self.__lib.datetime.now()
        authoritative_snapshot = snapshot or self.__get_timelog_snapshot()
        overview = self.__today_overview(now, authoritative_snapshot)
        return overview.as_lines(now)

    def __count_target_days(self, week_dates: list) -> int:
        if not week_dates:
            return 0
        weekdays = set(int(x) for x in self.__monitor_weekdays)
        count = 0
        for dt in week_dates:
            try:
                if int(dt.weekday()) in weekdays:
                    count += 1
            except Exception:
                continue
        return int(count)

    def __build_monitor_summary(self, display_name: str, days: list[dict], total_minutes: int) -> str:
        week_start, week_end = self.__extract_week_range(days)
        month_label = self.__format_month_label(week_start, week_end)
        week_dates = self.__get_week_dates()
        target_days = self.__count_target_days(week_dates)
        weekly_target = int(self.__daily_target_minutes) * int(target_days if target_days > 0 else 5)
        remain = int(weekly_target) - int(total_minutes)
        lines = [f"Wrike 기록 업데이트 - {display_name}"]
        if month_label:
            lines.append(f"조회 기준 월: {month_label}")
        if week_start and week_end:
            lines.append(
                f"조회 주간: {week_start.strftime('%Y-%m-%d')} ~ {week_end.strftime('%Y-%m-%d')}"
            )
        lines.append(f"이번 주 합계: {self.__format_minutes(total_minutes)}")
        lines.append(f"주간 목표: {self.__format_minutes(weekly_target)}")
        if remain > 0:
            lines.append(f"남은 시간: {self.__format_minutes(remain)}")
        elif remain < 0:
            lines.append(f"초과: {self.__format_minutes(-remain)}")
        else:
            lines.append("목표 달성")
        return "\n".join(lines)

    def __parse_time_to_minutes(self, text: str) -> int:
        if text is None:
            return 0
        raw = str(text).strip().lower()
        if not raw:
            return 0
        raw = raw.replace('시간', 'h').replace('분', 'm')

        hhmm = self.__re_time_hhmm.match(raw)
        if hhmm:
            hours = int(hhmm.group(1))
            minutes = int(hhmm.group(2))
            return max(0, hours * 60 + minutes)

        hours_total = 0.0
        minutes_total = 0.0
        for match in self.__re_time_h.finditer(raw):
            try:
                hours_total += float(match.group(1))
            except Exception:
                continue
        for match in self.__re_time_m.finditer(raw):
            try:
                minutes_total += float(match.group(1))
            except Exception:
                continue
        if hours_total or minutes_total:
            return max(0, int(round(hours_total * 60 + minutes_total)))

        if self.__re_time_number.match(raw):
            try:
                return max(0, int(round(float(raw) * 60)))
            except Exception:
                return 0
        return 0

    def __format_minutes(self, minutes: int) -> str:
        minutes = int(minutes)
        if minutes <= 0:
            return "0분"
        hours = minutes // 60
        remain = minutes % 60
        if hours and remain:
            return f"{hours}시간 {remain}분"
        if hours:
            return f"{hours}시간"
        return f"{remain}분"

    def __format_minutes_to_hours(self, minutes: int) -> str:
        minutes = int(minutes)
        if minutes <= 0:
            return "0"
        hours = minutes / 60.0
        if abs(hours - int(hours)) < 1e-6:
            return str(int(hours))
        return f"{hours:.2f}".rstrip("0").rstrip(".")

    def __snapshot_days(self, snapshot) -> list[dict]:
        return [
            {
                "date": datetime.combine(item.date, datetime.min.time()),
                "minutes": int(item.recorded_minutes),
                "raw": "",
                "first_dt": None,
            }
            for item in snapshot.days
        ]

    def __build_timelog_summary_lines(self, snapshot) -> RefreshableLines:
        rows = self.__compose_timelog_summary_rows(snapshot)

        def _refresh_rows():
            return self.__compose_timelog_summary_rows(snapshot)

        return RefreshableLines(rows, _refresh_rows)

    def __compose_timelog_summary_rows(
        self,
        snapshot,
    ) -> list[tuple[str, str | None]]:
        days = self.__snapshot_days(snapshot)
        display_name = str(snapshot.display_name or "내 계정")
        week_start, week_end = self.__extract_week_range(days)
        month_label = self.__format_month_label(week_start, week_end)
        lines: list[tuple[str, str | None]] = [
            (f"Wrike 타임로그 (이번 주) - {display_name}", None),
            (
                f"범위: 내 전체 타임로그 · snapshot generation "
                f"{int(snapshot.generation)}",
                None,
            ),
        ]
        if month_label:
            lines.append((f"조회 기준 월: {month_label}", None))
        if week_start and week_end:
            lines.append(
                (f"조회 주간: {week_start.strftime('%Y-%m-%d')} ~ {week_end.strftime('%Y-%m-%d')}", None)
            )
        overview_rows = self.__build_overview_rows(
            days,
            int(self.__daily_target_minutes),
            snapshot=snapshot,
        )
        if len(overview_rows) != 5:
            raise ValueError("workday overview must contain exactly five rows")
        lines.extend(overview_rows)
        weekly = self.__weekly_limit_line(self.__lib.datetime.now())
        lines.append((weekly.text, weekly.color))

        for idx, day in enumerate(days):
            date_value = day.get("date")
            raw_minutes = int(day.get("minutes", 0))
            label = self.__format_day_label(date_value, idx)
            display = self.__format_minutes(raw_minutes)
            lines.append((f"{label}: Wrike 기록 {display}", None))
        return lines

    def __format_day_label(self, date_value, index: int) -> str:
        if date_value is None:
            return f"Day {index + 1}"
        try:
            date_text = date_value.strftime("%Y-%m-%d")
        except Exception:
            return f"Day {index + 1}"
        label = self.__time_log_weekday_labels[index] if index < len(self.__time_log_weekday_labels) else ""
        if label:
            return f"{date_text} ({label})"
        return date_text

    def __extract_contact_email(self, contact: dict) -> str:
        profiles = contact.get("profiles")
        if isinstance(profiles, list):
            for prof in profiles:
                email = str((prof or {}).get("email") or "").strip()
                if email:
                    return email
        return ""

    def __cache_contact_identity(self, token: str, contact: dict) -> tuple[str | None, str]:
        contact_id = str(contact.get("id") or "").strip()
        name = str(contact.get("name") or "").strip()
        if not name:
            first = str(contact.get("firstName") or "").strip()
            last = str(contact.get("lastName") or "").strip()
            name = f"{first} {last}".strip()
        if not name:
            name = self.__extract_contact_email(contact)
        if not name:
            name = "내 계정"
        if contact_id:
            self.__wrike_api_contact_id = contact_id
            self.__wrike_api_contact_name = name
            self.__wrike_api_contact_token = str(token or "").strip()
        return contact_id or None, name

    def __resolve_contact_identity(self, token: str) -> tuple[str | None, str | None, str | None]:
        token = str(token or "").strip()
        if not token:
            return None, None, "api_token_missing"
        if self.__wrike_api_contact_id and self.__wrike_api_contact_token == token:
            name = str(self.__wrike_api_contact_name or "내 계정")
            return self.__wrike_api_contact_id, name, None
        self.__wrike_api_last_error_code = 0
        me_url = f"{self.__wrike_api_base}/contacts?me=true"
        me_data = self.__api_get_json(me_url, token)
        contact = None
        if isinstance(me_data, dict):
            data_items = me_data.get("data")
            if isinstance(data_items, list) and data_items:
                contact = data_items[0]
            else:
                return None, None, "contact_not_found"
        if not isinstance(contact, dict):
            if self.__wrike_api_last_error_code in {401, 403}:
                return None, None, "auth_failed"
            return None, None, "api_request_failed"
        contact_id, name = self.__cache_contact_identity(token, contact)
        if not contact_id:
            return None, None, "contact_not_found"
        return contact_id, name, None

    def __fetch_weekly_timelog(self, contact_id: str, token: str) -> tuple[list[dict] | None, str | None]:
        token = str(token or "").strip()
        if not token:
            self.__log("timelog api token missing")
            return None, self.__error_with_log("Wrike API 키가 필요합니다")

        contact_id = str(contact_id or "").strip()
        if not contact_id:
            self.__log("timelog api contact id missing")
            return None, self.__error_with_log("Wrike 사용자 정보를 찾지 못했습니다")

        self.__log(f"timelog api start: contact_id={contact_id!r}")
        api_days, api_error = self.__fetch_weekly_timelog_via_api(token, contact_id)
        if api_days is not None:
            self.__log("timelog api success")
            return api_days, None
        if api_error == "auth_failed":
            return None, self.__error_with_log("Wrike API 키 인증 실패")
        if api_error == "contact_not_found":
            return None, self.__error_with_log("Wrike 사용자 정보를 찾지 못했습니다")
        if api_error == "api_request_failed":
            return None, self.__error_with_log("Wrike API 조회 실패")
        if api_error:
            self.__log(f"timelog api failed: {api_error}")
        return None, self.__error_with_log("Wrike API 조회 실패")

    def __ensure_wrike_profile_dir(self) -> str:
        base_dir = self.__lib.os.getenv("LOCALAPPDATA")
        if not base_dir:
            base_dir = self.__lib.os.getenv("APPDATA")
        if not base_dir:
            base_dir = self.__lib.os.path.expanduser("~")
        profile_dir = self.__lib.os.path.join(base_dir, "windows-supporter", "wrike-profile")
        try:
            self.__lib.os.makedirs(profile_dir, exist_ok=True)
        except Exception:
            pass
        return profile_dir

    def __prewarm_wrike_form_browser_async(self) -> None:
        if self.__form_browser_prewarm_requested:
            return
        if not self.__ensure_wrike_form_browser_worker_started():
            return
        self.__form_browser_prewarm_requested = True
        try:
            self.__form_browser_queue.put(("prewarm", None, None, None))
        except Exception:
            self.__form_browser_prewarm_requested = False
        return

    def __fill_wrike_form_on_browser_worker(self, root, title: str) -> str | None:
        if not self.__ensure_wrike_form_browser_worker_started():
            return "Wrike Form 자동화 시작 실패"

        response_queue = queue.Queue(maxsize=1)
        try:
            self.__form_browser_queue.put(("fill", root, title, response_queue))
        except Exception:
            return "Wrike Form 자동화 시작 실패"

        timeout_sec = float(self.__time_log_login_timeout_sec) + 45.0
        try:
            ok, result = response_queue.get(timeout=timeout_sec)
        except queue.Empty:
            return "Wrike Form 자동화 시간 초과: 열린 브라우저 상태를 확인하세요"
        except Exception:
            return "Wrike Form 자동화 실패: 잠시 후 다시 시도하세요"

        if ok:
            return result
        self.__log_exception("wrike form browser worker failed", result)
        return "Wrike Form 자동화 실패: 잠시 후 다시 시도하세요"

    def __ensure_wrike_form_browser_worker_started(self) -> bool:
        with self.__form_browser_worker_lock:
            thread = self.__form_browser_worker_thread
            if self.__is_thread_alive(thread):
                return True
            self.__form_browser_queue = queue.Queue()
            self.__form_browser_prewarm_requested = False
            try:
                thread = threading.Thread(target=self.__wrike_form_browser_worker_loop, daemon=True)
                self.__form_browser_worker_thread = thread
                thread.start()
                return True
            except Exception as exc:
                self.__log_exception("wrike form browser worker start failed", exc)
                self.__form_browser_worker_thread = None
                return False

    def __is_thread_alive(self, thread) -> bool:
        if thread is None:
            return False
        try:
            return bool(thread.is_alive())
        except Exception:
            return True

    def __wrike_form_browser_worker_loop(self) -> None:
        while True:
            try:
                kind, root, title, response_queue = self.__form_browser_queue.get()
            except Exception:
                return

            if kind == "prewarm":
                self.__prewarm_wrike_form_browser()
                continue

            if kind != "fill":
                continue

            try:
                result = self.__fill_wrike_form_with_playwright(root, title)
            except Exception as exc:
                self.__log_exception("wrike form fill worker exception", exc)
                try:
                    response_queue.put((False, exc))
                except Exception:
                    pass
                continue

            try:
                response_queue.put((True, result))
            except Exception:
                pass
        return

    def __prewarm_wrike_form_browser(self) -> None:
        if not self.__ensure_playwright_ready():
            self.__playwright_checked = False
            return
        self.__ensure_wrike_form_playwright_started()
        return

    def __ensure_wrike_logged_in(self, page, root, return_url: str | None = None) -> str | None:
        current_url = str(page.url or "")
        if self.__requires_login(page):
            self.__log(f"login required url={current_url}")
            try:
                page.bring_to_front()
            except Exception:
                pass
            self.__ui_safe(
                root,
                lambda: self.__show_tooltip(
                    root,
                    "Wrike 로그인 필요: 열린 브라우저에서 로그인 후 대기하세요",
                ),
            )
            try:
                page.wait_for_url("**/workspace.htm*", timeout=int(self.__time_log_login_timeout_sec * 1000))
            except Exception:
                return self.__error_with_log("Wrike 로그인 시간 초과")
            page.goto(return_url or self.__time_log_root_url, wait_until="domcontentloaded")
        return None

    def __fill_wrike_form_with_playwright(self, root, title: str) -> str | None:
        if not self.__ensure_playwright_ready():
            return "Wrike Form 자동화 준비 실패: Playwright를 사용할 수 없습니다"

        page, error = self.__get_wrike_form_page()
        if error:
            return error
        if page is None:
            return "Wrike Form 브라우저를 열지 못했습니다"

        try:
            page.bring_to_front()
        except Exception:
            pass

        navigation_error = None
        if not self.__is_current_wrike_form_page(page):
            navigation_error = self.__goto_wrike_form(page)
        if navigation_error:
            if not self.__is_stale_playwright_error(navigation_error):
                self.__log_exception("wrike form navigation failed", navigation_error)
                return "Wrike Form 이동 실패: 잠시 후 다시 시도하세요"
            self.__log_exception("wrike form stale browser handle", navigation_error)
            self.__reset_wrike_form_browser_handles()
            page, error = self.__get_wrike_form_page()
            if error:
                return error
            if page is None:
                return "Wrike Form 브라우저를 열지 못했습니다"
            try:
                page.bring_to_front()
            except Exception:
                pass
            navigation_error = self.__goto_wrike_form(page)
            if navigation_error:
                self.__log_exception("wrike form navigation retry failed", navigation_error)
                return "Wrike Form 이동 실패: 잠시 후 다시 시도하세요"

        login_error = self.__ensure_wrike_logged_in(page, root, return_url=self.__form_url)
        if login_error:
            return login_error

        try:
            if not self.__is_current_wrike_form_page(page):
                page.goto(
                    self.__form_url,
                    wait_until="domcontentloaded",
                    timeout=self.__form_nav_timeout_ms,
                )
        except Exception as exc:
            self.__log_exception("wrike form post-login navigation failed", exc)
            return "Wrike Form 이동 실패: 잠시 후 다시 시도하세요"

        login_error = self.__ensure_wrike_logged_in(page, root, return_url=self.__form_url)
        if login_error:
            return login_error

        if not self.__fill_wrike_form_title(page, title):
            return "Wrike Form 제목 입력칸을 찾지 못했습니다"
        return None

    def __goto_wrike_form(self, page) -> Exception | None:
        try:
            page.goto(
                self.__form_url,
                wait_until="domcontentloaded",
                timeout=self.__form_nav_timeout_ms,
            )
            return None
        except Exception as exc:
            return exc

    def __is_current_wrike_form_page(self, page) -> bool:
        try:
            current_url = str(page.url or "")
        except Exception:
            return False
        return (
            current_url.startswith("https://www.wrike.com/workspace.htm")
            and "#/forms?formid=2239448" in current_url
        )

    def __is_stale_playwright_error(self, exc: Exception) -> bool:
        msg = str(exc or "").lower()
        stale_markers = (
            "different thread",
            "thread",
            "target closed",
            "page closed",
            "browser has been closed",
            "context closed",
            "connection closed",
        )
        return any(marker in msg for marker in stale_markers)

    def __reset_wrike_form_browser_handles(self) -> None:
        context = self.__form_context
        playwright_obj = self.__form_playwright
        self.__form_page = None
        self.__form_context = None
        self.__form_playwright = None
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

    def __get_wrike_form_page(self):
        last_error = None
        for attempt in range(2):
            try:
                if self.__is_playwright_page_open(self.__form_page):
                    return self.__form_page, None
            except Exception:
                self.__form_page = None

            if self.__form_playwright is None:
                if not self.__ensure_wrike_form_playwright_started():
                    return None, "Wrike Form 자동화 시작 실패"

            if self.__form_context is None:
                profile_dir = self.__ensure_wrike_profile_dir()
                self.__form_context = self.__launch_playwright_context(self.__form_playwright, profile_dir)
                if self.__form_context is None:
                    return None, "Wrike Form 브라우저 실행 실패"

            try:
                pages = list(getattr(self.__form_context, "pages", []) or [])
            except Exception as exc:
                last_error = exc
                if attempt == 0 and self.__is_stale_playwright_error(exc):
                    self.__log_exception("wrike form cached context closed", exc)
                    self.__reset_wrike_form_browser_handles()
                    continue
                pages = []

            for page in pages:
                if self.__is_playwright_page_open(page):
                    self.__form_page = page
                    return page, None

            try:
                self.__form_page = self.__form_context.new_page()
                return self.__form_page, None
            except Exception as exc:
                last_error = exc
                if attempt == 0 and self.__is_stale_playwright_error(exc):
                    self.__log_exception("wrike form cached context new_page failed", exc)
                    self.__reset_wrike_form_browser_handles()
                    continue
                self.__log_exception("wrike form page create failed", exc)
                return None, "Wrike Form 브라우저 탭 생성 실패"

        if last_error is not None:
            self.__log_exception("wrike form page recover failed", last_error)
        return None, "Wrike Form 브라우저 탭 생성 실패"

    def __ensure_wrike_form_playwright_started(self) -> bool:
        if self.__form_playwright is not None:
            return True
        try:
            from playwright.sync_api import sync_playwright

            self.__form_playwright = sync_playwright().start()
            return True
        except Exception as exc:
            self.__log_exception("playwright start failed", exc)
            self.__form_playwright = None
            return False

    def __is_playwright_page_open(self, page) -> bool:
        if page is None:
            return False
        try:
            return not bool(page.is_closed())
        except Exception:
            return True

    def __fill_wrike_form_title(self, page, title: str) -> bool:
        self.__dismiss_wrike_form_draft_prompt(page, wait_ms=0)
        if self.__try_fill_wrike_form_title_field(page, title, wait_ms=0):
            return True

        dismissed = self.__dismiss_wrike_form_draft_prompt(page, wait_ms=500)
        if dismissed and self.__try_fill_wrike_form_title_field(
            page,
            title,
            wait_ms=self.__form_title_locator_wait_ms,
        ):
            return True

        return self.__try_fill_wrike_form_title_field(
            page,
            title,
            wait_ms=self.__form_title_locator_wait_ms,
        )

    def __try_fill_wrike_form_title_field(self, page, title: str, wait_ms: int = 0) -> bool:
        field = self.__find_wrike_form_title_field(page, wait_ms=wait_ms)
        if field is None:
            return False
        try:
            field.fill(title, timeout=self.__form_title_timeout_ms)
        except Exception as exc:
            self.__log_exception("wrike form title fill failed", exc)
            return False

        try:
            for _ in range(4):
                field.press("ArrowLeft", timeout=500)
        except Exception:
            pass
        return True

    def __dismiss_wrike_form_draft_prompt(self, page, wait_ms: int = 0) -> bool:
        locators = self.__wrike_form_draft_prompt_locators(page)
        for locator in locators:
            target = self.__first_available_locator(locator)
            if target is not None and self.__click_wrike_draft_prompt(target, page):
                return True

        if int(wait_ms) > 0 and locators:
            target = self.__first_available_locator(locators[0], wait_ms=wait_ms)
            if target is not None and self.__click_wrike_draft_prompt(target, page):
                return True
        return False

    def __wrike_form_draft_prompt_locators(self, page) -> list:
        locators = []
        labels = ("Start new", "새로 시작", "새로 만들기")
        for label in labels:
            try:
                locators.append(page.get_by_role("button", name=label, exact=True))
            except Exception:
                pass
        try:
            label_pattern = self.__lib.re.compile(
                r"^\s*(Start\s+new|새로\s*시작|새로\s*만들기)\s*$",
                self.__lib.re.IGNORECASE,
            )
            locators.append(page.get_by_role("button", name=label_pattern))
        except Exception:
            pass
        for label in labels:
            try:
                locators.append(page.get_by_text(label, exact=True))
            except Exception:
                pass
        for label in labels:
            escaped = label.replace('"', '\\"')
            for selector in (
                f'button:has-text("{escaped}")',
                f'[role="button"]:has-text("{escaped}")',
            ):
                try:
                    locators.append(page.locator(selector))
                except Exception:
                    pass
        return locators

    def __click_wrike_draft_prompt(self, target, page) -> bool:
        try:
            target.click(timeout=1500)
            try:
                page.wait_for_load_state(state="domcontentloaded", timeout=3000)
            except Exception:
                pass
            return True
        except Exception as exc:
            self.__log_exception("wrike form draft prompt click failed", exc)
            return False

    def __find_wrike_form_title_field(self, page, wait_ms: int = 0):
        candidates = []
        for label in ("제목", "Title"):
            candidates.append(lambda label=label: page.get_by_label(label, exact=False))
            candidates.append(lambda label=label: page.get_by_placeholder(label, exact=False))
        for selector in (
            "textarea[aria-label*='제목'], input[aria-label*='제목']",
            "textarea[placeholder*='제목'], input[placeholder*='제목']",
            "textarea[aria-label*='Title'], input[aria-label*='Title']",
            "textarea[placeholder*='Title'], input[placeholder*='Title']",
            "textarea[name*='title' i], input[name*='title' i]",
        ):
            candidates.append(lambda selector=selector: page.locator(selector))

        for candidate in candidates:
            try:
                locator = candidate()
            except Exception:
                continue
            target = self.__first_available_locator(locator)
            if target is not None:
                return target
        if int(wait_ms) <= 0:
            return None
        for candidate in candidates:
            try:
                locator = candidate()
            except Exception:
                continue
            target = self.__first_available_locator(locator, wait_ms=wait_ms)
            if target is not None:
                return target
        return None

    def __first_available_locator(self, locator, wait_ms: int = 0):
        try:
            count = int(locator.count())
        except Exception:
            return None
        if count <= 0 and int(wait_ms) > 0:
            try:
                locator.wait_for(state="visible", timeout=int(wait_ms))
                count = int(locator.count())
            except Exception:
                return None
        if count <= 0:
            return None
        if count == 1:
            return locator
        try:
            return locator.first
        except Exception:
            return locator

    def __is_login_url(self, url: str) -> bool:
        lowered = str(url or "").lower()
        return "login" in lowered or "signin" in lowered or "sso" in lowered or "auth" in lowered

    def __requires_login(self, page) -> bool:
        url = str(page.url or "")
        if self.__is_login_url(url):
            return True
        try:
            title = str(page.title() or "").strip().lower()
            if "wrike" in title and ("sign in" in title or "log in" in title or "login" in title):
                return True
        except Exception:
            pass
        try:
            if page.locator("input[type='password']").count() > 0:
                return True
        except Exception:
            pass
        for label in (
            "Log in",
            "Sign in",
            "Sign in to your Wrike account",
            "Forgot password?",
            "Log in with One-Time Password",
            "로그인",
            "SSO",
        ):
            try:
                if page.get_by_text(label, exact=False).count() > 0:
                    return True
            except Exception:
                continue
        return False

    def __open_year_month(self, page) -> bool:
        now = self.__lib.datetime.now()
        year_label = f"{self.__time_log_year_prefix}{now.year}"
        month_index = max(1, min(12, int(now.month)))
        month_label = f"{self.__time_log_month_prefix}{self.__time_log_month_names[month_index - 1]}"

        try:
            year_locator = page.get_by_text(year_label, exact=True)
            year_locator.wait_for(state="visible", timeout=self.__time_log_nav_timeout_ms)
            year_locator.click()
        except Exception:
            return False

        try:
            month_locator = page.get_by_text(month_label, exact=True)
            month_locator.wait_for(state="visible", timeout=self.__time_log_nav_timeout_ms)
            month_locator.click()
        except Exception:
            return False

        try:
            page.wait_for_url("**/folder/**", timeout=self.__time_log_nav_timeout_ms)
        except Exception:
            pass
        return True

    def __resolve_timelog_url(self, page) -> str:
        current_url = str(page.url or "")
        if "timelog" in current_url:
            return current_url

        try:
            page.get_by_text(self.__time_log_view_label, exact=False).first.click(timeout=800)
        except Exception:
            pass

        try:
            page.wait_for_url("**/timelog**", timeout=1500)
            return str(page.url or "")
        except Exception:
            pass

        href = self.__find_timelog_href(page)
        if href:
            return self.__normalize_wrike_href(current_url, href)
        return self.__synthesize_timelog_url(current_url)

    def __find_timelog_href(self, page) -> str | None:
        try:
            locator = page.locator("a[href*='timelog']")
            if locator.count() <= 0:
                return None
            href = locator.first.get_attribute("href")
            if href:
                return str(href)
        except Exception:
            return None
        return None

    def __normalize_wrike_href(self, current_url: str, href: str) -> str:
        raw = str(href or "")
        if raw.startswith("http"):
            return raw
        if raw.startswith("#"):
            base = str(current_url or "").split("#", maxsplit=1)[0]
            return f"{base}{raw}"
        return raw

    def __synthesize_timelog_url(self, current_url: str) -> str:
        parsed = urllib.parse.urlparse(current_url)
        fragment = parsed.fragment or ""
        fragment_path, _, fragment_query = fragment.partition("?")
        match = self.__lib.re.search(r"/folder/(\d+)", fragment_path)
        folder_id = match.group(1) if match else ""
        if not folder_id:
            return ""
        query = urllib.parse.parse_qs(fragment_query)
        space_id = ""
        space_values = query.get("spaceId")
        if space_values:
            space_id = space_values[0]
        overlay = "overlayFullScreen=0&showInfo=0"
        if space_id:
            overlay = f"{overlay}&spaceId={space_id}"
        base = str(current_url or "").split("#", maxsplit=1)[0]
        return f"{base}#/folder/{folder_id}/timelog?{overlay}"

    def __try_select_this_week(self, page) -> None:
        for label in ("This week", "이번 주"):
            try:
                locator = page.get_by_text(label, exact=False)
                locator.first.click(timeout=600)
                return
            except Exception:
                continue
        return

    def __extract_timelog_grid_data(self, page, person: str) -> dict:
        script = """
        (name) => {
            const normalize = (value) => (value || "").toString().trim();
            const toLower = (value) => normalize(value).toLowerCase();
            const target = toLower(name);

            const grid = document.querySelector('[role="grid"]') || document.body;
            const rows = Array.from(grid.querySelectorAll('[role="row"]'));
            let targetRow = null;
            const allCells = Array.from(grid.querySelectorAll('[role="gridcell"]'));
            for (const cell of allCells) {
                const text = toLower(cell.innerText);
                if (text && text.includes(target)) {
                    const row = cell.closest('[role="row"]');
                    if (row) {
                        targetRow = row;
                        break;
                    }
                }
            }
            if (!targetRow) {
                for (const row of rows) {
                    const text = toLower(row.innerText);
                    if (text && text.includes(target)) {
                        targetRow = row;
                        break;
                    }
                }
            }

            let headerRow = null;
            for (const row of rows) {
                if (row.querySelector('[role="columnheader"]')) {
                    headerRow = row;
                    break;
                }
            }

            const collectData = (el) => {
                const data = {};
                if (el && el.dataset) {
                    for (const key of Object.keys(el.dataset)) {
                        data[key] = el.dataset[key];
                    }
                }
                return data;
            };

            const headers = headerRow
                ? Array.from(headerRow.querySelectorAll('[role="columnheader"]')).map((cell) => ({
                      col: cell.getAttribute("aria-colindex") || "",
                      text: normalize(cell.innerText || cell.textContent),
                      data: collectData(cell),
                  }))
                : [];

            if (!targetRow) {
                const debug = {
                    rowCount: rows.length,
                    headerCount: headers.length,
                    sampleRows: rows.slice(0, 3).map((row) => normalize(row.innerText).slice(0, 120)),
                };
                return { error: "row_not_found", debug };
            }

            const cells = Array.from(targetRow.querySelectorAll('[role="gridcell"]')).map((cell) => ({
                col: cell.getAttribute("aria-colindex") || "",
                text: normalize(cell.innerText || cell.textContent || cell.getAttribute("title")),
                data: collectData(cell),
            }));

            return { headers, cells };
        }
        """
        try:
            return page.evaluate(script, person)
        except Exception:
            return {}

    def __get_week_dates(self) -> list:
        now = self.__lib.datetime.now()
        week_start = now - timedelta(days=now.weekday())
        return [week_start + timedelta(days=i) for i in range(7)]

    def __extract_week_range(self, days: list[dict]):
        dates = []
        for day in days:
            val = day.get("date")
            if val is None:
                continue
            try:
                dates.append(val.date())
            except Exception:
                continue
        if not dates:
            return None, None
        dates.sort()
        return dates[0], dates[-1]

    def __format_month_label(self, start_date, end_date) -> str:
        if not start_date:
            return ""
        if not end_date:
            try:
                return start_date.strftime("%Y-%m")
            except Exception:
                return ""
        try:
            if start_date.year == end_date.year and start_date.month == end_date.month:
                return start_date.strftime("%Y-%m")
            return f"{start_date.strftime('%Y-%m')}~{end_date.strftime('%Y-%m')}"
        except Exception:
            return ""

    def __pick_day_color(self, date_value, minutes: int, target_minutes: int, today_date) -> str | None:
        if date_value is None:
            return None
        try:
            d = date_value.date()
        except Exception:
            return None
        if d > today_date:
            return "#9CA3AF"
        if int(minutes) < int(target_minutes):
            return "#DC2626"
        return None

    def __target_minutes_for_date(self, date_value, default_target: int) -> int:
        if date_value is None:
            return int(default_target)
        try:
            weekday = int(date_value.weekday())
        except Exception:
            return int(default_target)
        if weekday >= 5:
            return 0
        return int(default_target)

    def __build_week_days(self, grid_data: dict) -> list[dict]:
        week_dates = self.__get_week_dates()

        headers = grid_data.get("headers") or []
        cells = grid_data.get("cells") or []
        week_headers = self.__select_week_headers(headers)

        cell_by_col = {}
        for cell in cells:
            col = cell.get("col")
            if col:
                cell_by_col[str(col)] = cell

        time_cells = [cell for cell in cells if self.__looks_like_time(cell.get("text", ""))]

        days = []
        for idx, date_value in enumerate(week_dates):
            raw_text = ""
            if idx < len(week_headers):
                col = week_headers[idx].get("col")
                if col and str(col) in cell_by_col:
                    raw_text = cell_by_col[str(col)].get("text", "")
            if not raw_text and idx < len(time_cells):
                raw_text = time_cells[idx].get("text", "")
            minutes = self.__parse_time_to_minutes(raw_text)
            days.append({"date": date_value, "minutes": minutes, "raw": raw_text})
        return days

    def __select_week_headers(self, headers: list[dict]) -> list[dict]:
        candidates = []
        for header in headers:
            text = str(header.get("text") or "").strip()
            if not text:
                continue
            if self.__is_week_header(text):
                candidates.append(header)
        if len(candidates) >= 7:
            return candidates[:7]
        return candidates

    def __is_week_header(self, text: str) -> bool:
        lowered = str(text or "").strip().lower()
        if not lowered:
            return False
        if "total" in lowered or "합계" in lowered:
            return False
        if self.__re_weekday_en.search(lowered):
            return True
        for label in self.__time_log_weekday_labels:
            if label in lowered:
                return True
        if self.__re_date_num.search(lowered):
            return True
        return False

    def __looks_like_time(self, text: str) -> bool:
        if not text:
            return False
        lowered = str(text).strip().lower()
        if not lowered:
            return False
        if ":" in lowered or "h" in lowered or "m" in lowered:
            return True
        if "시간" in lowered or "분" in lowered:
            return True
        return bool(self.__re_time_number.match(lowered))

    def __fetch_weekly_timelog_via_api(
        self, token: str, contact_id: str
    ) -> tuple[list[dict] | None, str | None]:
        if not token:
            return None, "api_token_missing"
        contact_id = str(contact_id or "").strip()
        if not contact_id:
            return None, "contact_not_found"
        self.__wrike_api_last_error_code = 0

        week_dates = self.__get_week_dates()
        if not week_dates:
            return None, "week_dates_empty"

        timelogs = self.__query_timelogs_week(token, contact_id, week_dates)
        if timelogs is None:
            if self.__wrike_api_last_error_code in {401, 403}:
                return None, "auth_failed"
            return None, "api_request_failed"

        days = self.__aggregate_timelogs(timelogs, week_dates)
        return days, None

    def __reset_wrike_contact_cache(self) -> None:
        self.__wrike_api_contact_id = ""
        self.__wrike_api_contact_name = ""
        self.__wrike_api_contact_token = ""
        return

    def __timelog_token_fingerprint(self, token: str) -> str:
        value = str(token or "").strip()
        if not value:
            return ""
        payload = f"windows-supporter:wrike-timelog-cache:v1:{value}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def __set_wrike_api_token_session(self, token: str) -> None:
        token = str(token or "").strip()
        current = str(self.__wrike_api_token_session or "").strip()
        changed = token != current
        self.__wrike_api_token_session = token
        if changed:
            self.__reset_wrike_contact_cache()
            if hasattr(self, "_Wrike__timelog_snapshot_lock"):
                with self.__timelog_snapshot_lock:
                    self.__timelog_refresh_generation += 1
                    generation = int(self.__timelog_refresh_generation)
                    self.__timelog_refresh_running = False
                    self.__timelog_refresh_running_generation = None
                    self.__timelog_last_refresh_requested_at = None
                    self.__timelog_last_good = None
                    self.__timelog_day_details = ()
                    self.__timelog_day_details_generation = 0
                    self.__timelog_title_cache = {}
                    self.__timelog_title_lookup_inflight.clear()
                    self.__timelog_snapshot = (
                        make_loading_snapshot(generation=generation)
                        if token
                        else make_unconfigured_snapshot(generation=generation)
                    )
        return

    def __get_wrike_api_token(self, root, prompt_if_missing: bool = False) -> str:
        token = str(self.__wrike_api_token_session or "").strip()
        token_from_legacy_file = False
        if not token:
            token = self.__lib.os.getenv(self.__wrike_api_token_env) or ""
        if not token:
            token = self.__lib.os.getenv("WRIKE_API_TOKEN") or ""
        if not token:
            token = self.__read_legacy_api_token_file()
            token_from_legacy_file = bool(str(token or "").strip())
        token = str(token).strip()
        if token:
            self.__set_wrike_api_token_session(token)
            if token_from_legacy_file and self.__save_settings():
                self.__remove_legacy_api_token_file()
            self.__log(f"api token cached length={len(token)}")
            return token

        if prompt_if_missing and root is not None:
            self.__log("api token prompt shown")
            token = self.__prompt_api_token(root)
            token = str(token or "").strip()
            if token:
                self.__set_wrike_api_token_session(token)
                self.__log(f"api token provided length={len(token)}")
                self.__save_settings()
                return token
            clipboard_token = self.__safe_clipboard_paste()
            if self.__looks_like_api_token(clipboard_token):
                token = str(clipboard_token).strip()
                self.__set_wrike_api_token_session(token)
                self.__log(f"api token from clipboard length={len(token)}")
                self.__save_settings()
                return token
            self.__log("api token empty after prompt")
        return str(token).strip()

    def __read_legacy_api_token_file(self) -> str:
        try:
            if self.__lib.os.path.isfile(self.__time_log_token_path):
                with open(self.__time_log_token_path, "r", encoding="utf-8") as fp:
                    return (fp.readline() or "").strip()
        except Exception as exc:
            self.__log_exception("legacy token read failed", exc)
        return ""

    def __remove_legacy_api_token_file(self) -> bool:
        try:
            if not self.__lib.os.path.exists(self.__time_log_token_path):
                return True
            self.__lib.os.remove(self.__time_log_token_path)
        except Exception as exc:
            self.__log_exception("legacy token remove failed", exc)
            try:
                with open(self.__time_log_token_path, "w", encoding="utf-8") as fp:
                    fp.write("")
                self.__lib.os.remove(self.__time_log_token_path)
            except Exception as cleanup_exc:
                self.__log_exception("legacy token cleanup failed", cleanup_exc)
        try:
            return not self.__lib.os.path.exists(self.__time_log_token_path)
        except Exception:
            return False

    def __prompt_api_token(self, root) -> str | None:
        try:
            from tkinter import simpledialog
        except Exception:
            return None
        try:
            message = (
                "Wrike API 키를 입력하세요.\n"
                "로컬 파일에 저장되어 다음 실행에 재사용됩니다."
            )
            return simpledialog.askstring(
                "Wrike API",
                message,
                parent=root,
                show="*",
            )
        except Exception:
            return None

    def __looks_like_api_token(self, text: str) -> bool:
        raw = str(text or "").strip()
        if not raw:
            return False
        if len(raw) < 20 or len(raw) > 200:
            return False
        if any(ch.isspace() for ch in raw):
            return False
        return True

    def get_settings_snapshot(self) -> dict:
        token = str(self.__wrike_api_token_session or "").strip()
        vacation_status = self.get_vacation_ical_status_snapshot()
        google_status = self.get_google_calendar_status_snapshot()
        snapshot = {
            "api_token_configured": bool(token),
            "api_token_masked": self.__mask_api_token(token),
            "daily_target_minutes": int(self.__daily_target_minutes),
            "tooltip_duration_ms": int(self.__tooltip_duration_ms),
            "monitor_enabled": bool(self.__monitor_enabled),
            "monitor_interval_sec": float(self.__monitor_interval_sec),
            "monitor_folder_path": list(self.__monitor_folder_path),
            "settings_path": str(self.__settings_path or ""),
            "lunch_break_enabled": bool(self.__lunch_break_enabled),
            "lunch_start_min": int(self.__lunch_start_min),
            "lunch_end_min": int(self.__lunch_end_min),
            "ical_url_configured": bool(
                str(self.__decode_ical_url() or "").strip()
                or str(self.__ical_url_protected or "").strip()
            ),
            "break_keywords": list(self.__ical_keywords),
            "ical_poll_interval_sec": float(self.__ical_poll_interval_sec),
            "workday_plan": self.get_workday_plan(),
            "manual_break_state": self.get_manual_break_state(),
            "worktime_state_path": str(self.__worktime_state_path or ""),
            "vacation_calendar_provider": str(vacation_status["provider"]),
            "oauth_configured": bool(google_status["configured"]),
            "google_calendar_status": dict(google_status),
            "vacation_ical_secret_present": bool(
                vacation_status["secret_present"]
            ),
            "vacation_ical_url_configured": bool(
                vacation_status["configured"]
            ),
            "vacation_ical_configured": bool(vacation_status["configured"]),
            "vacation_expected_calendar_name": "",
            "vacation_observed_calendar_name": "",
            "vacation_calendar_name": "",
            "vacation_ical_state": str(vacation_status["state"]),
            "vacation_ical_poll_interval_sec": float(
                self.__vacation_ical_poll_interval_sec
            ),
            "vacation_ical_last_success_ts": vacation_status["last_success_ts"],
            "vacation_ical_last_error": str(vacation_status["error_code"]),
            "vacation_ical_status": dict(vacation_status),
            "flex_enabled": bool(self.__flex_enabled),
            "flex_employee_number": str(self.__flex_employee_number or ""),
            "flex_poll_interval_sec": float(self.__flex_poll_interval_sec),
            "flex_browser_configured": bool(
                str(self.__flex_employee_number or "").strip()
            ),
            "flex_detected_employee_number": str(
                self.__flex_detected_employee_number or ""
            ),
            "flex_status": self.__flex_status_snapshot(),
            "overtime_notice_interval_sec": int(
                self.__overtime_notice_interval_sec
            ),
            "overtime_notice_interval_min": (
                float(self.__overtime_notice_interval_sec) / 60.0
            ),
            "overtime_idle_pause_enabled": bool(
                self.__overtime_idle_pause_enabled
            ),
            "overtime_idle_pause_sec": int(self.__overtime_idle_pause_sec),
            "overtime_idle_pause_min": (
                float(self.__overtime_idle_pause_sec) / 60.0
            ),
        }
        return snapshot

    def __mask_api_token(self, token: str) -> str:
        raw = str(token or "").strip()
        if not raw:
            return ""
        if len(raw) <= 6:
            return "*" * len(raw)
        return raw[:3] + ("*" * max(3, len(raw) - 6)) + raw[-3:]

    def __capture_settings_runtime_state(self) -> dict:
        names = (
            "wrike_api_token_session",
            "wrike_api_contact_id",
            "wrike_api_contact_name",
            "wrike_api_contact_token",
            "daily_target_minutes",
            "tooltip_duration_ms",
            "monitor_enabled",
            "monitor_interval_sec",
            "monitor_last_total_minutes",
            "lunch_break_enabled",
            "lunch_start_min",
            "lunch_end_min",
            "ical_poll_interval_sec",
            "ical_keywords",
            "ical_url_protected",
            "ical_url_session",
            "ical_parsed_events",
            "ical_events_for_date",
            "ical_matched",
            "timelog_refresh_generation",
            "timelog_refresh_running",
            "timelog_refresh_running_generation",
            "timelog_last_refresh_requested_at",
            "timelog_snapshot",
            "timelog_last_good",
            "timelog_day_details",
            "timelog_day_details_generation",
            "timelog_title_cache",
            "timelog_title_lookup_sequence",
            "timelog_title_lookup_inflight",
            "vacation_calendar_provider",
            "vacation_ical_url_protected",
            "vacation_ical_url_session",
            "google_calendar_oauth_protected",
            "google_calendar_oauth_session",
            "google_calendar_oauth_week_start",
            "google_calendar_oauth_delete_pending",
            "google_calendar_catalog",
            "google_calendar_catalog_error",
            "google_calendar_catalog_loading",
            "vacation_ical_poll_interval_sec",
            "vacation_ical_calendar",
            "vacation_ical_events_for_date",
            "vacation_ical_day_result",
            "vacation_ical_last_success_ts",
            "vacation_ical_last_error",
            "vacation_ical_state",
            "vacation_ical_observed_calendar_name",
            "vacation_ical_week_cache_calendar",
            "vacation_ical_week_cache",
            "flex_enabled",
            "flex_employee_number",
            "flex_detected_employee_number",
            "flex_poll_interval_sec",
            "overtime_notice_interval_sec",
            "overtime_idle_pause_enabled",
            "overtime_idle_pause_sec",
        )
        with self.__timelog_snapshot_lock, self.__vacation_ical_lock:
            return {
                name: copy.deepcopy(getattr(self, f"_Wrike__{name}"))
                for name in names
            }

    def __restore_settings_runtime_state(self, state: dict) -> None:
        if not isinstance(state, dict):
            return
        with self.__timelog_snapshot_lock, self.__vacation_ical_lock:
            for name, value in state.items():
                setattr(self, f"_Wrike__{name}", copy.deepcopy(value))
        return

    def update_settings(self, data: dict) -> tuple[bool, str | None]:
        if not isinstance(data, dict):
            return False, "invalid settings"

        provider_supplied = "vacation_calendar_provider" in data
        requested_provider = str(
            data.get(
                "vacation_calendar_provider",
                self.__vacation_calendar_provider,
            )
            or ""
        ).strip()
        if provider_supplied and requested_provider not in VACATION_CALENDAR_PROVIDERS:
            return False, "vacation_calendar_provider"
        next_provider = self.__normalized_vacation_provider(requested_provider)
        previous_runtime_state = self.__capture_settings_runtime_state()
        provider_changed = (
            next_provider != self.__normalized_vacation_provider()
        )

        token_supplied = "api_token" in data
        clear_token = bool(data.get("clear_api_token", False))
        token = str(data.get("api_token", "") or "").strip()
        daily_minutes = data.get("daily_target_minutes", self.__daily_target_minutes)
        tooltip_ms = data.get("tooltip_duration_ms", self.__tooltip_duration_ms)
        monitor_enabled = bool(data.get("monitor_enabled", self.__monitor_enabled))
        monitor_interval = data.get("monitor_interval_sec", self.__monitor_interval_sec)
        flex_enabled = bool(data.get("flex_enabled", self.__flex_enabled))
        flex_employee_number = str(
            data.get("flex_employee_number", self.__flex_employee_number) or ""
        ).strip()
        flex_poll_raw = data.get(
            "flex_poll_interval_sec",
            self.__flex_poll_interval_sec,
        )
        if "overtime_notice_interval_sec" in data:
            overtime_notice_raw = data["overtime_notice_interval_sec"]
            overtime_notice_multiplier = 1
        elif "overtime_notice_interval_min" in data:
            overtime_notice_raw = data["overtime_notice_interval_min"]
            overtime_notice_multiplier = 60
        else:
            overtime_notice_raw = self.__overtime_notice_interval_sec
            overtime_notice_multiplier = 1
        overtime_idle_pause_enabled = bool(
            data.get(
                "overtime_idle_pause_enabled",
                self.__overtime_idle_pause_enabled,
            )
        )
        if "overtime_idle_pause_sec" in data:
            overtime_idle_pause_raw = data["overtime_idle_pause_sec"]
            overtime_idle_pause_multiplier = 1
        elif "overtime_idle_pause_min" in data:
            overtime_idle_pause_raw = data["overtime_idle_pause_min"]
            overtime_idle_pause_multiplier = 60
        else:
            overtime_idle_pause_raw = self.__overtime_idle_pause_sec
            overtime_idle_pause_multiplier = 1
        clear_ical_url = bool(data.get("clear_ical_url", False))
        ical_url_supplied = "ical_url" in data
        ical_url_value = str(data.get("ical_url", "") or "").strip()
        clear_vacation_ical_url = bool(
            data.get("clear_vacation_ical_url", False)
        )
        vacation_ical_url_supplied = "vacation_ical_url" in data
        vacation_ical_url_value = str(
            data.get("vacation_ical_url", "") or ""
        ).strip()
        vacation_poll_raw = data.get(
            "vacation_ical_poll_interval_sec",
            self.__vacation_ical_poll_interval_sec,
        )
        lunch_enabled = bool(data.get("lunch_break_enabled", self.__lunch_break_enabled))
        lunch_start_raw = data.get("lunch_start_min", self.__lunch_start_min)
        lunch_end_raw = data.get("lunch_end_min", self.__lunch_end_min)
        poll_raw = data.get("ical_poll_interval_sec", self.__ical_poll_interval_sec)
        keywords_raw = data.get("break_keywords", None)

        try:
            lunch_start_val = int(lunch_start_raw)
            lunch_end_val = int(lunch_end_raw)
        except Exception:
            return False, "lunch window"
        lunch_start_val = max(0, min(1439, lunch_start_val))
        lunch_end_val = max(1, min(1440, lunch_end_val))
        if lunch_end_val <= lunch_start_val:
            return False, "lunch window"

        try:
            poll_val = int(round(float(poll_raw)))
        except Exception:
            return False, "calendar interval"
        poll_val = max(300, min(21600, poll_val))

        try:
            vacation_poll_val = int(round(float(vacation_poll_raw)))
        except Exception:
            return False, "vacation calendar interval"
        vacation_poll_val = max(300, min(21600, vacation_poll_val))

        next_keywords = None
        if keywords_raw is not None:
            parsed_terms = []
            if isinstance(keywords_raw, str):
                raw_terms = [piece for piece in keywords_raw.split(",")]
            elif isinstance(keywords_raw, list):
                raw_terms = [str(piece) for piece in keywords_raw]
            else:
                raw_terms = []
            for piece in raw_terms:
                term = piece.strip()
                if not term:
                    continue
                if len(term) > 40:
                    term = term[:40]
                parsed_terms.append(term)
                if len(parsed_terms) >= 12:
                    break
            next_keywords = parsed_terms

        ical_protected = None
        if clear_ical_url:
            ical_protected = ""
        elif ical_url_supplied and ical_url_value:
            lowered = ical_url_value.lower()
            if not (lowered.startswith("http://") or lowered.startswith("https://")):
                return False, "calendar url"
            ical_protected = self.__secret_store.protect(ical_url_value)
            if not ical_protected:
                return False, "api token protection"

        vacation_ical_protected = None
        if clear_vacation_ical_url:
            vacation_ical_protected = ""
        elif vacation_ical_url_supplied and vacation_ical_url_value:
            if not self.__is_allowed_vacation_ical_url(vacation_ical_url_value):
                return False, "vacation_ical_invalid_endpoint"
            vacation_ical_protected = self.__vacation_secret_store.protect(
                vacation_ical_url_value
            )
            if not vacation_ical_protected:
                return False, "vacation_ical_secret_protection_failed"

        try:
            daily_minutes = int(round(float(daily_minutes)))
        except Exception:
            return False, "daily target"
        if daily_minutes <= 0:
            return False, "daily target"

        try:
            tooltip_ms = int(round(float(tooltip_ms)))
        except Exception:
            return False, "tooltip"
        if tooltip_ms < 1200:
            tooltip_ms = 1200

        try:
            monitor_interval = float(monitor_interval)
        except Exception:
            return False, "monitor interval"
        if monitor_interval < 5:
            monitor_interval = 5.0

        if len(flex_employee_number) > 120:
            return False, "flex employee number"
        try:
            flex_poll_interval = float(flex_poll_raw)
        except Exception:
            return False, "flex interval"
        flex_poll_interval = max(60.0, min(21600.0, flex_poll_interval))
        try:
            overtime_notice_interval_sec = int(
                round(float(overtime_notice_raw) * overtime_notice_multiplier)
            )
        except Exception:
            return False, "overtime interval"
        overtime_notice_interval_sec = max(
            MIN_OVERTIME_INTERVAL_SEC,
            min(MAX_OVERTIME_INTERVAL_SEC, overtime_notice_interval_sec),
        )
        try:
            overtime_idle_pause_sec = int(
                round(float(overtime_idle_pause_raw) * overtime_idle_pause_multiplier)
            )
        except Exception:
            return False, "overtime idle pause interval"
        overtime_idle_pause_sec = max(
            MIN_OVERTIME_INTERVAL_SEC,
            min(MAX_OVERTIME_INTERVAL_SEC, overtime_idle_pause_sec),
        )

        overtime_notice_changed = (
            overtime_notice_interval_sec != self.__overtime_notice_interval_sec
        )

        previous_flex_configuration = (
            bool(self.__flex_enabled),
            str(self.__flex_employee_number or "").strip(),
            float(self.__flex_poll_interval_sec),
        )

        if clear_token:
            self.__set_wrike_api_token_session("")
        elif token_supplied and token:
            self.__set_wrike_api_token_session(token)
        self.__daily_target_minutes = int(daily_minutes)
        self.__tooltip_duration_ms = int(tooltip_ms)
        # Keep the committed flag visible to automatic readers while the
        # candidate is being persisted.  A failed save must never disable
        # an already queued browser job or consume its notification state.
        self.__monitor_interval_sec = float(monitor_interval)
        self.__flex_enabled = bool(flex_enabled)
        self.__flex_employee_number = flex_employee_number
        if not self.__flex_enabled or flex_employee_number:
            self.__flex_detected_employee_number = ""
        self.__flex_poll_interval_sec = float(flex_poll_interval)
        self.__overtime_notice_interval_sec = int(overtime_notice_interval_sec)
        self.__overtime_idle_pause_enabled = bool(overtime_idle_pause_enabled)
        self.__overtime_idle_pause_sec = int(overtime_idle_pause_sec)
        self.__lunch_break_enabled = bool(lunch_enabled)
        self.__lunch_start_min = int(lunch_start_val)
        self.__lunch_end_min = int(lunch_end_val)
        self.__ical_poll_interval_sec = float(poll_val)
        self.__vacation_ical_poll_interval_sec = float(vacation_poll_val)
        if provider_changed:
            self.__cancel_vacation_ical_after()
            self.__cancel_google_calendar_oauth()
            with self.__vacation_ical_lock:
                if self.__google_calendar_disconnect_owner is None:
                    self.__vacation_ical_generation += 1
                    self.__vacation_ical_fetch_owner = None
        self.__vacation_calendar_provider = next_provider
        if next_keywords is not None:
            self.__ical_keywords = list(next_keywords)
        if ical_protected is not None:
            self.__ical_url_protected = ical_protected
            if not ical_protected:
                self.__ical_url_session = ""
                self.__ical_parsed_events = []
                self.__ical_events_for_date = ""
                self.__ical_matched = []
        elif ical_url_supplied and ical_protected is None and not ical_url_value:
            pass
        if vacation_ical_protected is not None:
            with self.__vacation_ical_lock:
                self.__vacation_ical_url_protected = vacation_ical_protected
                self.__vacation_ical_url_session = (
                    vacation_ical_url_value if vacation_ical_protected else ""
                )
        elif (
            vacation_ical_url_supplied
            and not vacation_ical_url_value
            and not clear_vacation_ical_url
        ):
            pass

        if provider_changed or (
            vacation_ical_protected is not None
            and next_provider == "private_ical"
        ):
            with self.__vacation_ical_lock:
                self.__vacation_ical_calendar = {}
                self.__vacation_ical_events_for_date = ""
                self.__vacation_ical_day_result = {}
                self.__vacation_ical_observed_calendar_name = ""
                self.__vacation_ical_last_success_ts = None
                self.__vacation_ical_last_error = ""
                self.__vacation_ical_week_cache_calendar = None
                self.__vacation_ical_week_cache = {}
                self.__google_calendar_oauth_week_start = ""
            _provider, secret_present, configuration, _fingerprint = (
                self.__active_vacation_configuration()
            )
            with self.__vacation_ical_lock:
                self.__vacation_ical_state = (
                    "loading"
                    if secret_present and configuration is not None
                    else "unconfigured"
                )
        self.__monitor_last_total_minutes = None
        if not self.__save_settings(monitor_enabled=monitor_enabled):
            self.__restore_settings_runtime_state(previous_runtime_state)
            if provider_changed:
                self.__start_vacation_ical_polling()
            return False, "settings save failed"
        self.__monitor_enabled = bool(monitor_enabled)
        self.__apply_monitor_enabled_lifecycle(previous_runtime_state["monitor_enabled"])
        if overtime_notice_changed:
            self.__cancel_overtime_notice_timer()
            active_overtime = self.__overtime_active_state()
            if (
                isinstance(active_overtime, dict)
                and active_overtime.get("status") == "active"
                and not active_overtime.get("paused_at")
            ):
                self.__start_overtime_notice_timer(show_now=False)
        self.__sync_worktime_panel_idle_timeout()
        self.__restart_monitor()
        self.__start_ical_polling()
        self.__start_vacation_ical_polling()
        current_flex_configuration = (
            bool(self.__flex_enabled),
            str(self.__flex_employee_number or "").strip(),
            float(self.__flex_poll_interval_sec),
        )
        if current_flex_configuration != previous_flex_configuration:
            self.__cancel_flex_after()
            with self.__flex_schedule_lock:
                self.__flex_sync_generation += 1
                self.__flex_sync_running = False
                self.__flex_schedule_by_date = {}
                self.__flex_weekly_work_total = None
                self.__flex_weekly_synced_at = None
                self.__flex_last_success_ts = None
                self.__flex_last_error = ""
                self.__flex_last_error_code = ""
                self.__flex_login_notice_shown = False
                self.__flex_sync_deferral_logged = ""
                self.__flex_resync_pending = ""
                self.__flex_resync_pending_automatic_generation = None
                # The new configuration has no result yet: its first failure
                # must be logged even if the old one failed the same way.
                self.__flex_status_before_sync = ("unconfigured", "", "")
            if not self.__flex_enabled:
                self.__close_flex_login_window()
            self.__start_flex_polling()
        else:
            self.__schedule_flex_poll()
        self.__sync_worktime_panel_idle_timeout()
        return True, None

    def get_monitor_folder_path(self) -> list[dict]:
        return list(self.__monitor_folder_path)

    def set_monitor_folder_path(self, path: list[dict]) -> None:
        if isinstance(path, list):
            self.__monitor_folder_path = [
                f for f in path
                if isinstance(f, dict) and f.get("id")
            ]
        else:
            self.__monitor_folder_path = []
        self.__monitor_last_total_minutes = None
        self.__save_settings()
        self.__restart_monitor()
        return

    def clear_monitor_folder_path(self) -> None:
        self.__monitor_folder_path = []
        self.__monitor_last_total_minutes = None
        self.__save_settings()
        self.__restart_monitor()
        return

    def fetch_spaces(self) -> tuple[list[dict], str | None]:
        token = str(self.__wrike_api_token_session or "").strip()
        if not token:
            return [], "API 토큰이 필요합니다"
        cache_key = "__spaces__"
        cached = self.__folder_cache.get(cache_key)
        if cached is not None:
            return cached, None
        url = f"{self.__wrike_api_base}/spaces"
        data = self.__api_get_json(url, token)
        if data is None:
            if self.__wrike_api_last_error_code in {401, 403}:
                return [], "API 인증 실패"
            return [], "스페이스 조회 실패"
        items = data.get("data")
        if not isinstance(items, list):
            return [], "스페이스 데이터 형식 오류"
        result: list[dict] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("id") or "").strip()
            title = str(item.get("title") or "").strip()
            if sid and title:
                result.append({"id": sid, "title": title, "type": "space"})
        self.__folder_cache[cache_key] = result
        return result, None

    def fetch_child_folders(self, parent_id: str) -> tuple[list[dict], str | None]:
        parent_id = str(parent_id or "").strip()
        if not parent_id:
            return [], "상위 폴더 ID가 필요합니다"
        cached = self.__folder_cache.get(parent_id)
        if cached is not None:
            return cached, None
        token = str(self.__wrike_api_token_session or "").strip()
        if not token:
            return [], "API 토큰이 필요합니다"
        url = f"{self.__wrike_api_base}/folders/{parent_id}/folders"
        data = self.__api_get_json(url, token)
        if data is None:
            if self.__wrike_api_last_error_code in {401, 403}:
                return [], "API 인증 실패"
            return [], "하위 폴더 조회 실패"
        items = data.get("data")
        if not isinstance(items, list):
            return [], "폴더 데이터 형식 오류"
        self.__build_folder_tree(parent_id, items)
        return self.__folder_cache.get(parent_id, []), None

    def __build_folder_tree(self, parent_id: str, items: list) -> None:
        lookup: dict[str, dict] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            fid = str(item.get("id") or "").strip()
            title = str(item.get("title") or "").strip()
            raw_child_ids = item.get("childIds")
            child_ids = (
                [str(c) for c in raw_child_ids if c]
                if isinstance(raw_child_ids, list) else []
            )
            if fid and title:
                lookup[fid] = {
                    "id": fid,
                    "title": title,
                    "child_ids": child_ids,
                    "has_children": bool(child_ids),
                }

        all_child_ids: set[str] = set()
        for fdata in lookup.values():
            for cid in fdata["child_ids"]:
                all_child_ids.add(cid)

        for fid, fdata in lookup.items():
            children: list[dict] = []
            for cid in fdata["child_ids"]:
                child = lookup.get(cid)
                if child:
                    children.append({
                        "id": child["id"],
                        "title": child["title"],
                        "type": "folder",
                        "has_children": child["has_children"],
                    })
            self.__folder_cache[fid] = children

        if parent_id not in lookup:
            root: list[dict] = []
            for fid, fdata in lookup.items():
                if fid not in all_child_ids:
                    root.append({
                        "id": fdata["id"],
                        "title": fdata["title"],
                        "type": "folder",
                        "has_children": fdata["has_children"],
                    })
            self.__folder_cache[parent_id] = root
        return

    def suggest_folder_index(self, folders: list[dict]) -> int | None:
        if not folders:
            return None
        now = self.__lib.datetime.now()
        year_str = str(now.year)
        month_idx = max(0, min(11, int(now.month) - 1))
        month_en = self.__time_log_month_names[month_idx]
        month_kr = f"{now.month}월"
        quarter = f"Q{(now.month - 1) // 3 + 1}"
        for i, folder in enumerate(folders):
            title = str(folder.get("title") or "")
            if not title:
                continue
            if month_en.lower() in title.lower() or month_kr in title:
                return i
        for i, folder in enumerate(folders):
            title = str(folder.get("title") or "")
            if not title:
                continue
            if year_str in title:
                return i
        for i, folder in enumerate(folders):
            title = str(folder.get("title") or "")
            if not title:
                continue
            if quarter in title.upper():
                return i
        return None

    def invalidate_folder_cache(self) -> None:
        self.__folder_cache.clear()
        return

    def __get_monitor_folder_id(self) -> str:
        if not self.__monitor_folder_path:
            return ""
        last = self.__monitor_folder_path[-1]
        if not isinstance(last, dict):
            return ""
        return str(last.get("id") or "").strip()

    def validate_api_token(self, token: str) -> tuple[bool, str | None, str | None]:
        contact_id, name, contact_error = self.__resolve_contact_identity(token)
        if contact_error == "auth_failed":
            return False, None, "Wrike API 토큰이 유효하지 않습니다"
        if contact_error == "api_request_failed":
            return False, None, "Wrike 사용자 정보 조회 실패"
        if not contact_id:
            return False, None, "Wrike 사용자 정보를 찾지 못했습니다"
        return True, name or "내 계정", None

    def log_info(self, message: str) -> None:
        try:
            self.__log(str(message))
        except Exception:
            return

    def reload_settings_from_disk(self) -> tuple[bool, str | None]:
        try:
            previous_enabled = self.__monitor_enabled
            data, reason = self.__read_settings_file()
            ok, msg = self.__apply_settings_data(data, reason, allow_save=True)
            if ok:
                self.__apply_monitor_enabled_lifecycle(previous_enabled)
            self.__restart_monitor()
            self.__start_ical_polling()
            self.__start_vacation_ical_polling()
            return ok, msg
        except Exception as exc:
            self.__log_exception("settings reload failed", exc)
            return False, "설정 로드 실패"

    def __read_settings_file(self) -> tuple[dict | None, str | None]:
        path = self.__settings_path
        if not path or not self.__lib.os.path.isfile(path):
            return None, "not_found"
        try:
            with open(path, "r", encoding="utf-8") as fp:
                raw = fp.read()
        except Exception:
            return None, "read_failed"
        if not raw.strip():
            return None, "empty"
        try:
            data = json.loads(raw)
        except Exception:
            return None, "invalid"
        if not isinstance(data, dict):
            return None, "invalid"
        return data, None

    def __apply_settings_data(
        self,
        data: dict | None,
        reason: str | None,
        allow_save: bool = True,
    ) -> tuple[bool, str | None]:
        had_data = bool(data) if isinstance(data, dict) else False
        defaults = {
            "settings_version": int(self.__settings_version),
            "daily_target_minutes": int(self.__daily_target_minutes),
            "tooltip_duration_ms": int(self.__tooltip_duration_ms),
            "monitor_enabled": True,
            "monitor_interval_sec": 5.0,
            "monitor_folder_path": [],
            "lunch_break_enabled": True,
            "lunch_start_min": int(DEFAULT_LUNCH_START_MIN),
            "lunch_end_min": int(DEFAULT_LUNCH_END_MIN),
            "break_keywords": ["헬스", "운동", "gym", "fitness", "pt"],
            "ical_poll_interval_sec": 900.0,
            "vacation_ical_poll_interval_sec": 900.0,
            "vacation_calendar_provider": "private_ical",
            "vacation_ical_url_protected": "",
            "google_calendar_oauth_protected": "",
            "google_calendar_oauth_delete_pending": False,
            "flex_enabled": False,
            "flex_employee_number": "",
            "flex_poll_interval_sec": 300.0,
            "overtime_notice_interval_sec": DEFAULT_OVERTIME_NOTICE_INTERVAL_SEC,
            "overtime_idle_pause_enabled": True,
            "overtime_idle_pause_sec": DEFAULT_OVERTIME_IDLE_PAUSE_SEC,
        }
        needs_save = False
        if data is None:
            data = {}
            needs_save = True
        if reason in {"not_found", "empty", "invalid", "read_failed"}:
            needs_save = True
        if not had_data and reason is None:
            reason = "empty"

        try:
            version = int(data.get("settings_version", 0))
        except Exception:
            version = 0

        legacy_oauth_key = "vacation_google_oauth_protected"
        legacy_pending_key = "vacation_google_oauth_delete_pending"
        if "google_calendar_oauth_protected" not in data and legacy_oauth_key in data:
            data["google_calendar_oauth_protected"] = data.get(legacy_oauth_key, "")
            needs_save = True
        if "google_calendar_oauth_delete_pending" not in data and legacy_pending_key in data:
            data["google_calendar_oauth_delete_pending"] = bool(
                data.get(legacy_pending_key, False)
            )
            needs_save = True
        if legacy_oauth_key in data:
            data.pop(legacy_oauth_key, None)
            needs_save = True
        if legacy_pending_key in data:
            data.pop(legacy_pending_key, None)
            needs_save = True

        overtime_interval_migrations = (
            (
                "overtime_notice_interval_sec",
                "overtime_notice_interval_min",
                DEFAULT_OVERTIME_NOTICE_INTERVAL_SEC,
                10,
            ),
            (
                "overtime_idle_pause_sec",
                "overtime_idle_pause_min",
                DEFAULT_OVERTIME_IDLE_PAUSE_SEC,
                5,
            ),
        )
        for canonical_key, legacy_key, default_seconds, legacy_default_minutes in (
            overtime_interval_migrations
        ):
            if canonical_key not in data:
                legacy_value = data.get(legacy_key)
                if legacy_key not in data:
                    migrated_seconds = default_seconds
                else:
                    try:
                        legacy_minutes = int(legacy_value)
                    except Exception:
                        migrated_seconds = default_seconds
                    else:
                        bounded_minutes = max(1, min(120, legacy_minutes))
                        migrated_seconds = (
                            default_seconds
                            if bounded_minutes == legacy_default_minutes
                            else bounded_minutes * 60
                        )
                data[canonical_key] = migrated_seconds
                needs_save = True
            else:
                original_seconds = data[canonical_key]
                try:
                    loaded_seconds = int(original_seconds)
                except Exception:
                    loaded_seconds = default_seconds
                    needs_save = True
                else:
                    if (
                        canonical_key == "overtime_notice_interval_sec"
                        and version
                        < OVERTIME_NOTICE_INTERVAL_DEFAULT_CHANGE_SETTINGS_VERSION
                        and loaded_seconds == 30
                    ):
                        loaded_seconds = default_seconds
                        needs_save = True
                bounded_seconds = max(
                    MIN_OVERTIME_INTERVAL_SEC,
                    min(MAX_OVERTIME_INTERVAL_SEC, loaded_seconds),
                )
                if (
                    bounded_seconds != loaded_seconds
                    or original_seconds != bounded_seconds
                ):
                    needs_save = True
                data[canonical_key] = bounded_seconds
            if legacy_key in data:
                data.pop(legacy_key, None)
                needs_save = True

        for key, value in defaults.items():
            if key not in data:
                data[key] = value
                needs_save = True
        if "vacation_expected_calendar_name" in data:
            data.pop("vacation_expected_calendar_name", None)
            needs_save = True
        if "timelog_cache_token_fingerprint" in data:
            data.pop("timelog_cache_token_fingerprint", None)
            needs_save = True

        legacy_private_provider = (
            version < 9
            and str(data.get("vacation_calendar_provider", "private_ical") or "").strip()
            == "private_ical"
        )
        protected_legacy_oauth = str(
            data.get("google_calendar_oauth_protected", "") or ""
        ).strip()
        if legacy_private_provider and protected_legacy_oauth:
            try:
                legacy_oauth_text = str(
                    self.__google_calendar_oauth_secret_store.unprotect(
                        protected_legacy_oauth
                    )
                    or ""
                ).strip()
                legacy_oauth_document = json.loads(legacy_oauth_text)
            except Exception:
                legacy_oauth_text = ""
                legacy_oauth_document = None
            if (
                isinstance(legacy_oauth_document, dict)
                and legacy_oauth_document.get("schema_version") == 1
            ):
                decoded_legacy_oauth = deserialize_envelope(legacy_oauth_text)
                if isinstance(decoded_legacy_oauth, GoogleCalendarSuccess):
                    inactive_grant = clear_calendar_role(
                        decoded_legacy_oauth.value,
                        "vacation",
                    )
                    if isinstance(inactive_grant, GoogleCalendarSuccess):
                        serialized_inactive_grant = serialize_envelope(
                            inactive_grant.value
                        )
                        if isinstance(
                            serialized_inactive_grant,
                            GoogleCalendarSuccess,
                        ):
                            try:
                                protected_inactive_grant = str(
                                    self.__google_calendar_oauth_secret_store.protect(
                                        serialized_inactive_grant.value
                                    )
                                    or ""
                                ).strip()
                            except Exception:
                                protected_inactive_grant = ""
                            if protected_inactive_grant:
                                data["google_calendar_oauth_protected"] = (
                                    protected_inactive_grant
                                )
                                needs_save = True
        if version < 5:
            try:
                prev_enabled = bool(data.get("monitor_enabled", False))
                prev_interval = float(data.get("monitor_interval_sec", 300.0))
            except Exception:
                prev_enabled = False
                prev_interval = 300.0
            if (not prev_enabled) and prev_interval >= 300:
                data["monitor_enabled"] = True
                data["monitor_interval_sec"] = 5.0
        if version < int(self.__settings_version):
            data["settings_version"] = int(self.__settings_version)
            needs_save = True

        token = ""
        protected_token = str(data.get("api_token_protected", "") or "").strip()
        if protected_token:
            try:
                token = self.__secret_store.unprotect(protected_token)
            except Exception:
                token = ""
        if not token and "api_token" in data:
            try:
                token = str(data.get("api_token", "") or "").strip()
            except Exception:
                token = ""
            needs_save = True
        if token:
            self.__set_wrike_api_token_session(token)
        elif not protected_token:
            self.__set_wrike_api_token_session("")
        # v0.25.1 stored administrator-only Open API credentials.  They are no
        # longer read or used; remove the legacy keys on the next settings save
        # so a migrated installation does not retain obsolete secrets.
        legacy_flex_keys = (
            "flex_credentials_protected",
            "flex_refresh_token",
            "flex_client_id",
            "flex_client_secret",
        )
        if any(key in data for key in legacy_flex_keys):
            needs_save = True
        try:
            self.__flex_enabled = bool(data.get("flex_enabled", False))
        except Exception:
            self.__flex_enabled = False
        self.__flex_employee_number = str(
            data.get("flex_employee_number", "") or ""
        ).strip()[:120]
        self.__flex_detected_employee_number = ""
        try:
            self.__flex_poll_interval_sec = float(
                data.get("flex_poll_interval_sec", self.__flex_poll_interval_sec)
            )
        except Exception:
            self.__flex_poll_interval_sec = 300.0
        clamped_flex_poll = max(60.0, min(21600.0, self.__flex_poll_interval_sec))
        if clamped_flex_poll != self.__flex_poll_interval_sec:
            self.__flex_poll_interval_sec = clamped_flex_poll
            needs_save = True
        self.__overtime_notice_interval_sec = int(
            data.get(
                "overtime_notice_interval_sec",
                DEFAULT_OVERTIME_NOTICE_INTERVAL_SEC,
            )
        )
        try:
            self.__overtime_idle_pause_enabled = bool(
                data.get(
                    "overtime_idle_pause_enabled",
                    self.__overtime_idle_pause_enabled,
                )
            )
        except Exception:
            self.__overtime_idle_pause_enabled = True
        self.__overtime_idle_pause_sec = int(
            data.get(
                "overtime_idle_pause_sec",
                DEFAULT_OVERTIME_IDLE_PAUSE_SEC,
            )
        )
        try:
            self.__daily_target_minutes = int(data.get("daily_target_minutes", self.__daily_target_minutes))
        except Exception:
            self.__daily_target_minutes = int(self.__time_log_default_daily_minutes)
        try:
            loaded_tooltip_ms = int(
                data.get("tooltip_duration_ms", self.__tooltip_duration_ms)
            )
        except Exception:
            loaded_tooltip_ms = 1200
            needs_save = True
        self.__tooltip_duration_ms = max(1200, loaded_tooltip_ms)
        if self.__tooltip_duration_ms != loaded_tooltip_ms:
            needs_save = True
        try:
            loaded_monitor_enabled = bool(data.get("monitor_enabled", self.__monitor_enabled))
        except Exception:
            loaded_monitor_enabled = False
        try:
            self.__monitor_interval_sec = float(data.get("monitor_interval_sec", self.__monitor_interval_sec))
        except Exception:
            self.__monitor_interval_sec = float(self.__monitor_interval_sec)
        if self.__monitor_interval_sec < 5:
            self.__monitor_interval_sec = 5.0
            needs_save = True
        try:
            fp_raw = data.get("monitor_folder_path")
            if fp_raw is None:
                fp_raw = data.get("monitor_folders")
            if isinstance(fp_raw, list):
                self.__monitor_folder_path = [
                    f for f in fp_raw
                    if isinstance(f, dict) and f.get("id")
                ]
            else:
                self.__monitor_folder_path = []
        except Exception:
            self.__monitor_folder_path = []

        try:
            self.__lunch_break_enabled = bool(
                data.get("lunch_break_enabled", self.__lunch_break_enabled)
            )
        except Exception:
            pass
        try:
            self.__lunch_start_min = max(
                0, min(1439, int(data.get("lunch_start_min", self.__lunch_start_min)))
            )
        except Exception:
            self.__lunch_start_min = int(DEFAULT_LUNCH_START_MIN)
        try:
            self.__lunch_end_min = max(
                1, min(1440, int(data.get("lunch_end_min", self.__lunch_end_min)))
            )
        except Exception:
            self.__lunch_end_min = int(DEFAULT_LUNCH_END_MIN)
        if self.__lunch_end_min <= self.__lunch_start_min:
            self.__lunch_end_min = min(1440, self.__lunch_start_min + 60)
        try:
            raw_keywords = data.get("break_keywords")
            if isinstance(raw_keywords, list):
                cleaned_keywords = []
                for item in raw_keywords:
                    term = str(item or "").strip()
                    if term and len(term) <= 40:
                        cleaned_keywords.append(term)
                    if len(cleaned_keywords) >= 12:
                        break
                if cleaned_keywords:
                    self.__ical_keywords = cleaned_keywords
        except Exception:
            pass
        try:
            self.__ical_poll_interval_sec = float(
                data.get("ical_poll_interval_sec", self.__ical_poll_interval_sec)
            )
        except Exception:
            self.__ical_poll_interval_sec = 900.0
        self.__ical_poll_interval_sec = max(300.0, min(21600.0, self.__ical_poll_interval_sec))

        try:
            protected_ical_raw = str(data.get("ical_url_protected", "") or "").strip()
            if protected_ical_raw != str(self.__ical_url_protected or "").strip():
                self.__ical_url_protected = protected_ical_raw
                self.__ical_url_session = ""
                self.__ical_parsed_events = []
                self.__ical_events_for_date = ""
                self.__ical_matched = []
        except Exception:
            pass

        try:
            self.__vacation_ical_poll_interval_sec = float(
                data.get(
                    "vacation_ical_poll_interval_sec",
                    self.__vacation_ical_poll_interval_sec,
                )
            )
        except Exception:
            self.__vacation_ical_poll_interval_sec = 900.0
        self.__vacation_ical_poll_interval_sec = max(
            300.0,
            min(21600.0, self.__vacation_ical_poll_interval_sec),
        )
        loaded_provider = str(
            data.get("vacation_calendar_provider", "private_ical") or ""
        ).strip()
        if loaded_provider not in VACATION_CALENDAR_PROVIDERS:
            loaded_provider = "private_ical"
            data["vacation_calendar_provider"] = loaded_provider
            needs_save = True
        provider_changed = (
            loaded_provider != self.__normalized_vacation_provider()
        )
        try:
            protected_vacation_raw = str(
                data.get("vacation_ical_url_protected", "") or ""
            ).strip()
        except Exception:
            protected_vacation_raw = ""
        try:
            protected_oauth_raw = str(
                data.get("google_calendar_oauth_protected", "") or ""
            ).strip()
        except Exception:
            protected_oauth_raw = ""
        delete_pending_raw = bool(
            data.get("google_calendar_oauth_delete_pending", False)
        )
        private_changed = protected_vacation_raw != str(
            self.__vacation_ical_url_protected or ""
        ).strip()
        oauth_changed = (
            protected_oauth_raw
            != str(self.__google_calendar_oauth_protected or "").strip()
            or delete_pending_raw
            != bool(self.__google_calendar_oauth_delete_pending)
        )
        with self.__vacation_ical_lock:
            self.__vacation_calendar_provider = loaded_provider
            if private_changed:
                self.__vacation_ical_url_protected = protected_vacation_raw
                self.__vacation_ical_url_session = ""
            if oauth_changed:
                self.__google_calendar_oauth_protected = protected_oauth_raw
                self.__google_calendar_oauth_session = ""
                self.__google_calendar_oauth_delete_pending = (
                    delete_pending_raw
                )
            clear_active_cache = (
                provider_changed
                or (private_changed and loaded_provider == "private_ical")
                or oauth_changed
            )
            if clear_active_cache:
                self.__vacation_ical_calendar = {}
                self.__vacation_ical_events_for_date = ""
                self.__vacation_ical_day_result = {}
                self.__vacation_ical_observed_calendar_name = ""
                self.__vacation_ical_last_success_ts = None
                self.__vacation_ical_last_error = ""
                self.__google_calendar_oauth_week_start = ""
                self.__vacation_ical_week_cache_calendar = None
                self.__vacation_ical_week_cache = {}
        if clear_active_cache:
            _provider, secret_present, configuration, _fingerprint = (
                self.__active_vacation_configuration()
            )
            with self.__vacation_ical_lock:
                if secret_present and configuration is None:
                    self.__vacation_ical_state = "error"
                    self.__vacation_ical_last_error = (
                        VACATION_ERROR_SECRET_UNAVAILABLE
                    )
                elif configuration is not None:
                    self.__vacation_ical_state = "loading"
                else:
                    self.__vacation_ical_state = "unconfigured"

        if allow_save and needs_save:
            try:
                self.__save_settings(monitor_enabled=loaded_monitor_enabled)
            except Exception:
                pass
        # Publish the value read from disk after parsing/normalization; its
        # candidate must not leak to automatic readers during a repair save.
        self.__monitor_enabled = loaded_monitor_enabled

        msg = None
        if reason == "empty":
            msg = "설정 파일이 비어있어 기본값으로 복구"
        elif reason == "invalid":
            msg = "설정 파일 형식이 깨져 기본값으로 복구"
        elif reason == "not_found":
            msg = "설정 파일 없음, 기본값 생성"
        elif reason == "read_failed":
            msg = "설정 파일 읽기 실패, 기본값으로 복구"
        elif needs_save:
            msg = "설정 파일 누락 항목을 기본값으로 보정"
        return True, msg

    def __load_settings(self) -> None:
        data, reason = self.__read_settings_file()
        self.__apply_settings_data(data, reason, allow_save=True)
        return

    def __save_settings(self, *, monitor_enabled: bool | None = None) -> bool:
        token = str(self.__wrike_api_token_session or "").strip()
        payload = {
            "settings_version": int(self.__settings_version),
            "daily_target_minutes": int(self.__daily_target_minutes),
            "tooltip_duration_ms": int(self.__tooltip_duration_ms),
            "monitor_enabled": bool(
                self.__monitor_enabled if monitor_enabled is None else monitor_enabled
            ),
            "monitor_interval_sec": float(self.__monitor_interval_sec),
            "monitor_folder_path": list(self.__monitor_folder_path),
            "lunch_break_enabled": bool(self.__lunch_break_enabled),
            "lunch_start_min": int(self.__lunch_start_min),
            "lunch_end_min": int(self.__lunch_end_min),
            "break_keywords": list(self.__ical_keywords),
            "ical_poll_interval_sec": float(self.__ical_poll_interval_sec),
            "vacation_ical_poll_interval_sec": float(
                self.__vacation_ical_poll_interval_sec
            ),
            "vacation_calendar_provider": self.__normalized_vacation_provider(),
            "google_calendar_oauth_delete_pending": bool(
                self.__google_calendar_oauth_delete_pending
            ),
            "flex_enabled": bool(self.__flex_enabled),
            "flex_employee_number": str(self.__flex_employee_number or "").strip(),
            "flex_poll_interval_sec": float(self.__flex_poll_interval_sec),
            "overtime_notice_interval_sec": int(
                self.__overtime_notice_interval_sec
            ),
            "overtime_idle_pause_enabled": bool(
                self.__overtime_idle_pause_enabled
            ),
            "overtime_idle_pause_sec": int(self.__overtime_idle_pause_sec),
        }
        ical_url_now = str(self.__decode_ical_url() or "").strip()
        if ical_url_now:
            protected_ical = self.__secret_store.protect(ical_url_now)
            if not protected_ical:
                self.__log("settings save skipped: ical url protection failed")
                return False
            payload["ical_url_protected"] = protected_ical
        elif str(self.__ical_url_protected or "").strip():
            payload["ical_url_protected"] = ""
        vacation_url_now = str(self.__vacation_ical_url_session or "").strip()
        protected_vacation = str(
            self.__vacation_ical_url_protected or ""
        ).strip()
        if vacation_url_now:
            if not self.__is_allowed_vacation_ical_url(vacation_url_now):
                self.__log("settings save skipped: vacation calendar url invalid")
                return False
            if not protected_vacation:
                protected_vacation = self.__vacation_secret_store.protect(
                    vacation_url_now
                )
                if not protected_vacation:
                    self.__log(
                        "settings save skipped: vacation calendar protection failed"
                    )
                    return False
        payload["vacation_ical_url_protected"] = protected_vacation
        oauth_session = str(self.__google_calendar_oauth_session or "").strip()
        protected_oauth = str(
            self.__google_calendar_oauth_protected or ""
        ).strip()
        if oauth_session:
            envelope_result = deserialize_envelope(oauth_session)
            if not isinstance(envelope_result, GoogleCalendarSuccess):
                self.__log("settings save skipped: oauth envelope invalid")
                return False
            canonical_result = serialize_envelope(envelope_result.value)
            if not isinstance(canonical_result, GoogleCalendarSuccess):
                self.__log("settings save skipped: oauth envelope invalid")
                return False
            oauth_session = canonical_result.value
            try:
                protected_oauth = str(
                    self.__google_calendar_oauth_secret_store.protect(
                        oauth_session
                    )
                    or ""
                ).strip()
            except Exception:
                protected_oauth = ""
            if not protected_oauth:
                self.__log("settings save skipped: oauth protection failed")
                return False
        payload["google_calendar_oauth_protected"] = protected_oauth
        if token:
            protected_token = self.__secret_store.protect(token)
            if not protected_token:
                self.__log("settings save skipped: api token protection failed")
                return False
            payload["api_token_protected"] = protected_token
        temp_path = None
        fd = -1
        try:
            settings_parent = self.__lib.os.path.dirname(
                self.__lib.os.path.abspath(self.__settings_path)
            )
            self.__lib.os.makedirs(settings_parent, exist_ok=True)
            prefix = f".{self.__lib.os.path.basename(self.__settings_path)}."
            fd, temp_path = tempfile.mkstemp(
                prefix=prefix,
                suffix=".tmp",
                dir=settings_parent,
            )
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fp:
                fd = -1
                json.dump(
                    payload,
                    fp,
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                    allow_nan=False,
                )
                fp.write("\n")
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(temp_path, self.__settings_path)
            temp_path = None
            self.__vacation_ical_url_protected = protected_vacation
            self.__google_calendar_oauth_protected = protected_oauth
            return True
        except Exception as exc:
            self.__log_exception("settings save failed", exc)
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if temp_path is not None:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
        return False

    def __normalize_authoritative_timelog_entry(
        self,
        item,
        week_start,
        week_end,
    ) -> dict | None:
        if type(item) is not dict:
            return None
        raw_id = item.get("id")
        if type(raw_id) is not str or not raw_id.strip():
            return None
        raw_tracked_date = item.get("trackedDate")
        if type(raw_tracked_date) is not str:
            return None
        try:
            tracked_day = datetime.strptime(
                raw_tracked_date,
                "%Y-%m-%d",
            ).date()
        except Exception:
            return None
        if tracked_day.isoformat() != raw_tracked_date:
            return None
        if tracked_day < week_start or tracked_day > week_end:
            return None

        duration_field = None
        for candidate in ("hours", "trackedHours", "minutes"):
            if candidate in item:
                duration_field = candidate
                break
        if duration_field is None:
            return None
        raw_duration = item.get(duration_field)
        if type(raw_duration) not in {int, float}:
            return None
        try:
            duration = float(raw_duration)
        except (OverflowError, ValueError):
            return None
        if not math.isfinite(duration) or duration < 0:
            return None
        scaled = duration if duration_field == "minutes" else duration * 60.0
        if not math.isfinite(scaled) or scaled < 0:
            return None
        try:
            minutes = int(round(scaled))
        except (OverflowError, ValueError):
            return None
        if minutes < 0:
            return None

        normalized = dict(item)
        normalized["id"] = raw_id.strip()
        normalized["trackedDate"] = raw_tracked_date
        normalized["_authoritative_minutes"] = minutes
        return normalized

    def __authoritative_timelog_entry_is_valid(
        self,
        item,
        week_start,
        week_end,
    ) -> bool:
        return self.__normalize_authoritative_timelog_entry(
            item,
            week_start,
            week_end,
        ) is not None

    def __query_authoritative_timelogs_week(
        self,
        token: str,
        contact_id: str,
        week_dates: list,
    ) -> tuple[list[dict] | None, str | None]:
        token = str(token or "").strip()
        contact_id = str(contact_id or "").strip()
        if not token:
            return None, "api_token_missing"
        if not contact_id:
            return None, "contact_not_found"
        if not week_dates or len(week_dates) != 7:
            return None, "week_dates_empty"
        try:
            week_start = week_dates[0].date()
            week_end = week_dates[-1].date()
        except Exception:
            return None, "week_dates_empty"

        encoded_contact_id = urllib.parse.quote(contact_id, safe="")
        contact_url = (
            f"{self.__wrike_api_base}/contacts/{encoded_contact_id}/timelogs"
        )
        base_params = {
            "trackedDate": json.dumps(
                {
                    "start": week_start.isoformat(),
                    "end": week_end.isoformat(),
                },
                separators=(",", ":"),
            ),
            "pageSize": str(int(self.__wrike_api_page_size)),
            "plainText": "true",
        }
        try:
            max_pages = max(1, int(self.__wrike_api_max_pages))
        except Exception:
            max_pages = 10
        self.__wrike_api_last_error_code = 0
        page = 0
        next_token = ""
        seen_page_tokens: set[str] = set()
        seen_entry_ids: set[str] = set()
        items: list[dict] = []
        expected_total: int | None = None

        while True:
            page += 1
            params = dict(base_params)
            if next_token:
                params["nextPageToken"] = next_token
            full_url = f"{contact_url}?{urllib.parse.urlencode(params)}"
            payload = self.__api_get_json(full_url, token)
            if payload is None:
                if self.__wrike_api_last_error_code in {401, 403}:
                    return None, "auth_failed"
                return None, "request_failed"
            if not isinstance(payload, dict):
                return None, "invalid_response"
            data_items = payload.get("data")
            if not isinstance(data_items, list):
                return None, "invalid_response"
            if page == 1:
                # Only the first page of a paginated (or empty) result carries
                # the total result count.
                raw_total = payload.get("responseSize")
                if type(raw_total) is int and raw_total >= 0:
                    expected_total = raw_total
            for item in data_items:
                normalized = self.__normalize_authoritative_timelog_entry(
                    item,
                    week_start,
                    week_end,
                )
                if normalized is None:
                    return None, "invalid_response"
                entry_id = normalized["id"]
                if entry_id in seen_entry_ids:
                    continue
                seen_entry_ids.add(entry_id)
                items.append(normalized)

            # Wrike answers an empty result with ``data: []``,
            # ``responseSize: 0`` and a ``nextPageToken`` that it rejects with
            # HTTP 400 ``invalid_parameter`` when followed.  A week without
            # timelogs (every Monday until the first entry) must therefore end
            # here as an authoritative zero instead of failing.  The same
            # rule stops before a trailing token once the announced total has
            # been collected.
            if expected_total is not None and len(seen_entry_ids) >= expected_total:
                break
            # An empty page and a page without a token are both Wrike's end
            # of the result.  They are trusted even when fewer unique entries
            # arrived than the first page announced (entries deleted between
            # page requests, duplicates across pages): failing closed on that
            # mismatch could pin the week to an error again.  The shortfall is
            # recorded in the success log line below.
            if not data_items:
                break
            if "nextPageToken" not in payload:
                break
            following_token = payload["nextPageToken"]
            if (
                not isinstance(following_token, str)
                or not following_token
                or following_token.strip() != following_token
            ):
                return None, "invalid_response"
            if following_token in seen_page_tokens:
                return None, "pagination_cycle"
            if page >= max_pages:
                return None, "pagination_limit"
            seen_page_tokens.add(following_token)
            next_token = following_token

        shortfall = (
            f", announced {expected_total}"
            if expected_total is not None and len(items) < expected_total
            else ""
        )
        self.__log_authoritative_timelogs(
            f"authoritative contact timelogs: {len(items)} entries, {page} pages"
            f"{shortfall}"
        )
        return items, None

    def __log_authoritative_timelogs(self, line: str) -> None:
        # The query runs on every monitor tick, so the same result would fill
        # the log. Only this line is paced; errors and stage lines are not.
        now = self.__lib.datetime.now()
        last = self.__authoritative_timelog_logged
        if isinstance(last, tuple) and last[0] == line:
            try:
                elapsed = (now - last[1]).total_seconds()
                # A clock set back is not "recent": the line is written again.
                recent = 0 <= elapsed < AUTHORITATIVE_TIMELOG_LOG_REPEAT_SECONDS
            except Exception:
                recent = False
            if recent:
                return
        self.__authoritative_timelog_logged = (line, now)
        self.__log(line)

    def __query_timelogs_week(self, token: str, contact_id: str, week_dates: list) -> list[dict] | None:
        if not token or not contact_id or not week_dates:
            return None

        folder_id = self.__get_monitor_folder_id()
        if folder_id:
            return self.__query_timelogs_by_folders(
                token, contact_id, [folder_id], week_dates
            )

        week_start = week_dates[0].date()
        week_end = week_dates[-1].date()

        contact_url = f"{self.__wrike_api_base}/contacts/{contact_id}/timelogs"
        tracked_date_filter = json.dumps({
            "start": week_start.isoformat(),
            "end": week_end.isoformat(),
        })
        range_params = {
            "trackedDate": tracked_date_filter,
        }
        timelogs = self.__api_get_list(contact_url, token, dict(range_params))
        if timelogs is not None:
            self.__log(f"api timelogs via trackedDate range: {len(timelogs)}")
            return timelogs
        if self.__wrike_api_last_error_code in {401, 403}:
            return None
        self.__log("api trackedDate range failed, fallback to per-day query")
        return self.__query_timelogs_by_day(token, contact_url, week_dates)

    def __query_timelogs_by_folders(
        self, token: str, contact_id: str, folder_ids: list[str], week_dates: list
    ) -> list[dict] | None:
        week_start = week_dates[0].date()
        week_end = week_dates[-1].date()
        tracked_date_filter = json.dumps({
            "start": week_start.isoformat(),
            "end": week_end.isoformat(),
        })
        all_timelogs: list[dict] = []
        seen_ids: set[str] = set()
        for folder_id in folder_ids:
            url = f"{self.__wrike_api_base}/folders/{folder_id}/timelogs"
            params = {
                "trackedDate": tracked_date_filter,
                "me": "true",
                "descendants": "true",
            }
            timelogs = self.__api_get_list(url, token, dict(params))
            if timelogs is None:
                if self.__wrike_api_last_error_code in {401, 403}:
                    return None
                self.__log(f"folder {folder_id} timelog query failed, skipping")
                continue
            for item in timelogs:
                if not isinstance(item, dict):
                    continue
                item_id = str(item.get("id") or "")
                if item_id and item_id in seen_ids:
                    continue
                if item_id:
                    seen_ids.add(item_id)
                all_timelogs.append(item)
        self.__log(
            f"folder timelogs: {len(all_timelogs)} entries from {len(folder_ids)} folders"
        )
        return all_timelogs

    def __query_timelogs_by_tracked_date(
        self, token: str, contact_url: str, tracked_date: str
    ) -> list[dict] | None:
        params = {
            "trackedDate": tracked_date,
        }
        return self.__api_get_list(contact_url, token, dict(params))

    def __query_timelogs_by_day(self, token: str, contact_url: str, week_dates: list) -> list[dict] | None:
        items: list[dict] = []
        for day in week_dates:
            try:
                day_str = day.date().isoformat()
            except Exception:
                continue
            data = self.__query_timelogs_by_tracked_date(token, contact_url, day_str)
            if data is None:
                return None
            items.extend(data)
        self.__log(f"api timelogs via day: {len(items)}")
        return items

    def __api_get_list(self, url: str, token: str, params: dict | None) -> list[dict] | None:
        full_url = f"{url}?{urllib.parse.urlencode(params)}" if params else url
        data = self.__api_get_json(full_url, token)
        if data is None:
            return None
        items = data.get("data") if isinstance(data, dict) else None
        if isinstance(items, list):
            return items
        return []

    def __tracked_date_is_after(self, timelogs: list[dict], start_date, end_date) -> bool:
        if not timelogs:
            return False
        for item in timelogs:
            if not isinstance(item, dict):
                continue
            tracked = item.get("trackedDate") or item.get("date") or ""
            date_key = self.__normalize_date_key(tracked)
            if date_key is None:
                continue
            if date_key > start_date and date_key <= end_date:
                return True
        return False

    def __api_get_paginated(
        self,
        url: str,
        token: str,
        params: dict | None,
        max_pages: int | None = None,
    ) -> list[dict] | None:
        items: list[dict] = []
        page = 0
        next_token = None
        params = params or {}
        while True:
            page += 1
            if max_pages and page > max_pages:
                break
            if next_token:
                params["nextPageToken"] = next_token
            full_url = f"{url}?{urllib.parse.urlencode(params)}" if params else url
            data = self.__api_get_json(full_url, token)
            if data is None:
                return None
            data_items = data.get("data") if isinstance(data, dict) else None
            if isinstance(data_items, list):
                items.extend(data_items)
            next_token = ""
            if isinstance(data, dict):
                next_token = str(data.get("nextPageToken") or "").strip()
            if not next_token:
                break
        return items

    def __api_get_json(self, url: str, token: str) -> dict | None:
        headers = {"Authorization": f"Bearer {token}"}
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.__wrike_api_timeout_sec) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            try:
                self.__wrike_api_last_error_code = int(exc.code)
            except Exception:
                self.__wrike_api_last_error_code = 0
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                body = ""
            self.__log(f"api http error: {exc.code} {exc.reason} {body[:200]}")
            return None
        except Exception as exc:
            self.__log_exception("api request failed", exc)
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception as exc:
            self.__log_exception("api json parse failed", exc)
            return None

    def __aggregate_timelogs(self, timelogs: list[dict], week_dates: list) -> list[dict]:
        by_date = {}
        for day in week_dates:
            try:
                by_date[day.date()] = 0
            except Exception:
                continue

        for item in timelogs:
            if type(item) is not dict:
                raise ValueError("timelog entry must be an object")
            tracked = item.get("trackedDate") or item.get("date") or ""
            date_key = self.__normalize_date_key(tracked)
            if date_key is None or date_key not in by_date:
                continue
            if "_authoritative_minutes" in item:
                minutes = item.get("_authoritative_minutes")
                if type(minutes) is not int or minutes < 0:
                    raise ValueError("authoritative minutes must be nonnegative int")
            else:
                duration_field = None
                for candidate in ("hours", "trackedHours", "minutes"):
                    if candidate in item:
                        duration_field = candidate
                        break
                if duration_field is None:
                    raise ValueError("timelog duration is missing")
                raw_duration = item.get(duration_field)
                if type(raw_duration) not in {int, float}:
                    raise ValueError("timelog duration must be a JSON number")
                try:
                    duration = float(raw_duration)
                except (OverflowError, ValueError) as exc:
                    raise ValueError("timelog duration cannot be converted") from exc
                if not math.isfinite(duration) or duration < 0:
                    raise ValueError("timelog duration must be finite and nonnegative")
                scaled = duration if duration_field == "minutes" else duration * 60.0
                if not math.isfinite(scaled) or scaled < 0:
                    raise ValueError("scaled timelog duration is invalid")
                try:
                    minutes = int(round(scaled))
                except (OverflowError, ValueError) as exc:
                    raise ValueError("timelog duration cannot be converted") from exc
            by_date[date_key] = int(by_date.get(date_key, 0)) + int(minutes)

        first_dt_by_date = {}
        for item in timelogs:
            if not isinstance(item, dict):
                continue
            tracked = item.get("trackedDate") or item.get("date") or ""
            entry_date_key = self.__normalize_date_key(tracked)
            if entry_date_key is None:
                continue
            candidate = clock_in_candidate(item)
            if candidate is None:
                continue
            previous = first_dt_by_date.get(entry_date_key)
            if previous is None or candidate < previous:
                first_dt_by_date[entry_date_key] = candidate

        days = []
        for day in week_dates:
            date_key = day.date()
            minutes = int(by_date.get(date_key, 0))
            days.append({
                "date": day,
                "minutes": minutes,
                "raw": "",
                "first_dt": first_dt_by_date.get(date_key),
            })
        return days

    def __normalize_date_key(self, value: str):
        raw = str(value or "").strip()
        if not raw:
            return None
        if "T" in raw:
            raw = raw.split("T", maxsplit=1)[0]
        if raw.endswith("Z"):
            raw = raw[:-1]
        try:
            return self.__lib.datetime.strptime(raw, "%Y-%m-%d").date()
        except Exception:
            return None

    def __ensure_playwright_ready(self) -> bool:
        self.__configure_playwright_env()
        if self.__playwright_checked:
            return bool(self.__playwright_ready)
        self.__playwright_checked = True
        try:
            import playwright  # noqa: F401
            if self.__ensure_playwright_browsers_installed():
                self.__playwright_ready = True
                return True
            self.__playwright_ready = False
            return False
        except Exception:
            pass
        if not self.__try_install_playwright():
            self.__playwright_ready = False
            return False
        try:
            import playwright  # noqa: F401
            if self.__ensure_playwright_browsers_installed():
                self.__playwright_ready = True
                return True
            self.__playwright_ready = False
            return False
        except Exception as exc:
            self.__log_exception("playwright import after install failed", exc)
            self.__playwright_ready = False
            return False

    def __launch_playwright_context(self, playwright_obj, user_data_dir: str):
        try:
            return playwright_obj.chromium.launch_persistent_context(
                user_data_dir,
                headless=False,
            )
        except Exception as exc:
            if self.__is_playwright_missing_browser_error(exc):
                if self.__is_frozen_runtime():
                    self.__log("playwright bundled browser missing in frozen runtime")
                    return None
                self.__log("playwright browser missing, installing chromium")
                if self.__install_playwright_browsers():
                    try:
                        return playwright_obj.chromium.launch_persistent_context(
                            user_data_dir,
                            headless=False,
                        )
                    except Exception as retry_exc:
                        self.__log_exception("playwright retry failed", retry_exc)
                        return None
            self.__log_exception("playwright launch failed", exc)
            return None

    def __is_playwright_missing_browser_error(self, exc: Exception) -> bool:
        msg = str(exc or "")
        if "Executable doesn't exist" in msg:
            return True
        if "playwright install" in msg:
            return True
        return False

    def __ensure_playwright_browsers_installed(self) -> bool:
        self.__configure_playwright_env()
        if self.__has_playwright_chromium():
            return True
        if self.__is_frozen_runtime():
            self.__log("playwright browser install skipped in frozen runtime; using bundled assets")
            return True
        return self.__install_playwright_browsers()

    def __install_playwright_browsers(self) -> bool:
        cmd = self.__build_python_module_command("playwright", ["install", "chromium"])
        if cmd is None:
            return False
        return self.__run_install_cmd(cmd)

    def __has_playwright_chromium(self) -> bool:
        base = self.__lib.os.getenv("PLAYWRIGHT_BROWSERS_PATH")
        if base == "0":
            base = self.__playwright_package_local_browsers_path()
        elif not base or base == "1":
            base = self.__lib.os.getenv("LOCALAPPDATA") or self.__lib.os.getenv("APPDATA")
            if base:
                base = self.__lib.os.path.join(base, "ms-playwright")
        if not base or not self.__lib.os.path.isdir(base):
            return False
        try:
            entries = self.__lib.os.listdir(base)
        except Exception:
            return False
        for entry in entries:
            if not str(entry).startswith("chromium-"):
                continue
            root = self.__lib.os.path.join(base, entry)
            cand1 = self.__lib.os.path.join(root, "chrome-win64", "chrome.exe")
            cand2 = self.__lib.os.path.join(root, "chrome-win", "chrome.exe")
            if self.__lib.os.path.isfile(cand1) or self.__lib.os.path.isfile(cand2):
                return True
        return False

    def __playwright_package_local_browsers_path(self) -> str | None:
        try:
            import playwright

            package_dir = self.__lib.os.path.dirname(
                self.__lib.os.path.abspath(str(playwright.__file__))
            )
        except Exception:
            package_dir = ""

        if not package_dir:
            meipass = str(getattr(self.__lib.sys, "_MEIPASS", "") or "").strip()
            if not meipass:
                return None
            package_dir = self.__lib.os.path.join(meipass, "playwright")

        return self.__lib.os.path.join(
            package_dir,
            "driver",
            "package",
            ".local-browsers",
        )

    def __try_install_playwright(self) -> bool:
        if self.__is_frozen_runtime():
            self.__log("playwright package install skipped in frozen runtime")
            return False

        uv_path = shutil.which("uv")
        if not uv_path:
            self.__log("uv not found for playwright install")
            return False

        if not self.__run_install_cmd([uv_path, "pip", "install", "playwright"]):
            return False
        cmd = self.__build_python_module_command("playwright", ["install", "chromium"])
        if cmd is None:
            return False
        if not self.__run_install_cmd(cmd):
            return False
        return True

    def __is_frozen_runtime(self) -> bool:
        return is_frozen_runtime(self.__lib.sys)

    def __build_python_module_command(self, module: str, args: list[str]) -> list[str] | None:
        return build_python_module_command(
            module,
            args,
            sys_module=self.__lib.sys,
            log=self.__log,
        )

    def __configure_playwright_env(self) -> None:
        try:
            if self.__is_frozen_runtime():
                self.__lib.os.environ["PLAYWRIGHT_BROWSERS_PATH"] = "0"
            else:
                self.__lib.os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "0")
        except Exception:
            return

    def __run_install_cmd(self, argv: list[str]) -> bool:
        try:
            creationflags = 0
            if hasattr(self.__lib.subprocess, "CREATE_NO_WINDOW"):
                creationflags |= self.__lib.subprocess.CREATE_NO_WINDOW
            if hasattr(self.__lib.subprocess, "DETACHED_PROCESS"):
                creationflags |= self.__lib.subprocess.DETACHED_PROCESS
            result = self.__lib.subprocess.run(
                argv,
                capture_output=True,
                text=True,
                creationflags=creationflags,
            )
        except Exception as exc:
            self.__log_exception("install cmd failed", exc)
            return False
        self.__log(f"cmd: {argv!r} rc={result.returncode}")
        if result.stdout:
            self.__log(result.stdout.strip()[:500])
        if result.stderr:
            self.__log(result.stderr.strip()[:500])
        return int(result.returncode) == 0

    def __error_with_log(self, message: str) -> str:
        try:
            self.__log(f"error: {message}")
        except Exception:
            pass
        path = self.__time_log_log_path
        if path:
            return f"{message}\n로그: {path}"
        return message

    def __log(self, message: str) -> None:
        try:
            self.__lib.os.makedirs(self.__time_log_config_dir, exist_ok=True)
        except Exception:
            return
        try:
            ts = self.__lib.datetime.now().isoformat(timespec="seconds")
        except Exception:
            ts = "time"
        line = f"[{ts}] {message}\n"
        try:
            with _WRIKE_LOG_LOCK:
                try:
                    # Same size cap and backups as runtime.jsonl. The size is
                    # what the text-mode write puts on disk. A rotation that
                    # fails must not cost the line.
                    rotate_log_file(
                        self.__time_log_log_path,
                        len(line.replace("\n", os.linesep).encode("utf-8")),
                    )
                except Exception:
                    pass
                with open(self.__time_log_log_path, "a", encoding="utf-8") as fp:
                    fp.write(line)
        except Exception:
            return

    def __log_exception(self, title: str, exc: Exception) -> None:
        try:
            self.__log(f"{title}: {exc!r}")
            tb = traceback.format_exc()
            if tb:
                self.__log(tb.strip())
        except Exception:
            return
