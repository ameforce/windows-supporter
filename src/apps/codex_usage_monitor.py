from __future__ import annotations

from src.apps.codex_usage_urls import (
    CURRENT_CODEX_USAGE_URL,
    canonicalize_codex_usage_url,
    build_codex_login_entry_url,
    is_codex_usage_url,
    are_equivalent_codex_usage_urls,
)

from dataclasses import dataclass, replace
import json
import os
import re
import shutil
import stat
import threading
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from src.apps.codex_usage_playwright_session import (
    CodexUsagePlaywrightSession,
    PlaywrightSessionConfig,
)
from src.apps.codex_usage_browser_types import (
    BrowserOperationResult,
    BrowserRuntimeStatus,
    BrowserState,
    is_credit_only_usage_probe,
)
from src.utils.LibConnector import LibConnector
from src.utils.ToolTip import ToolTip
from src.apps.codex_local_usage import LocalCodexUsageSnapshot
from src.apps.codex_api_credit import (
    API_CREDIT_BILLING_URL,
    API_CREDIT_PAGE_PROBE_SCRIPT,
    API_CREDIT_UNREADABLE_REASON,
    ApiCreditReading,
    ApiCreditStatus,
    format_api_credit_text,
    normalize_api_credit_balance,
    normalize_api_credit_status,
    reading_from_payload,
)
from src.apps.ai_usage_contracts import (
    UsageErrorType,
    normalize_usage_error_type,
    project_usage_provider_status,
)


def _is_non_reparse_descendant(candidate: str, boundary: str) -> bool:
    target = os.path.abspath(candidate)
    root = os.path.abspath(boundary)
    try:
        if os.path.normcase(os.path.commonpath((target, root))) != os.path.normcase(root):
            return False
        if os.path.normcase(target) == os.path.normcase(root):
            return False
        real_target = os.path.realpath(target)
        real_root = os.path.realpath(root)
        if os.path.normcase(os.path.commonpath((real_target, real_root))) != os.path.normcase(
            real_root
        ):
            return False
        relative = os.path.relpath(target, root)
    except (OSError, ValueError):
        return False
    current = root
    for part in ("", *relative.split(os.sep)):
        if part:
            current = os.path.join(current, part)
        if not os.path.lexists(current):
            continue
        try:
            info = os.lstat(current)
        except OSError:
            return False
        attributes = int(getattr(info, "st_file_attributes", 0) or 0)
        reparse_flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0) or 0)
        if stat.S_ISLNK(info.st_mode) or (reparse_flag and attributes & reparse_flag):
            return False
    return True


USAGE_METRIC_KEYS = (
    "five_hour_limit",
    "weekly_limit",
    "gpt_5_3_codex_spark_five_hour_limit",
    "gpt_5_3_codex_spark_weekly_limit",
    "monthly_limit",
    "remaining_credit",
)

USAGE_LIMIT_METRIC_KEYS = USAGE_METRIC_KEYS[:-1]

USAGE_HISTORY_MAX_SAMPLES = 5
USAGE_HISTORY_WINDOW_SECONDS = 15 * 60
USAGE_SNAPSHOT_CONTRACT_VERSION = 2

USAGE_RESET_AT_KEYS = (
    "five_hour_limit_reset_at",
    "weekly_limit_reset_at",
    "gpt_5_3_codex_spark_five_hour_limit_reset_at",
    "gpt_5_3_codex_spark_weekly_limit_reset_at",
    "monthly_limit_reset_at",
)

USAGE_HISTORY_KEYS = (
    "captured_at",
    *USAGE_LIMIT_METRIC_KEYS,
    *USAGE_RESET_AT_KEYS,
)

USAGE_SNAPSHOT_META_KEYS = (
    "captured_at",
    "five_hour_limit_reset_at",
    "weekly_limit_reset_at",
    "gpt_5_3_codex_spark_five_hour_limit_reset_at",
    "gpt_5_3_codex_spark_weekly_limit_reset_at",
    "monthly_limit_reset_at",
)

# The OpenAI Platform API credit balance travels with the snapshot but is not a
# usage metric: it never feeds history, change alerts or the usable-cache check.
USAGE_SNAPSHOT_API_CREDIT_KEYS = (
    "api_credit_balance",
    "api_credit_captured_at",
    "api_credit_status",
)

USAGE_LIMIT_RESET_AT_KEY_BY_METRIC: dict[str, str] = {
    "five_hour_limit": "five_hour_limit_reset_at",
    "weekly_limit": "weekly_limit_reset_at",
    "gpt_5_3_codex_spark_five_hour_limit": (
        "gpt_5_3_codex_spark_five_hour_limit_reset_at"
    ),
    "gpt_5_3_codex_spark_weekly_limit": (
        "gpt_5_3_codex_spark_weekly_limit_reset_at"
    ),
    "monthly_limit": "monthly_limit_reset_at",
}

FIVE_HOUR_RESET_MAX_OFFSET_SECONDS = 36 * 60 * 60

USAGE_FIVE_HOUR_METRIC_KEYS = (
    "five_hour_limit",
    "gpt_5_3_codex_spark_five_hour_limit",
)

USAGE_FIVE_HOUR_RESET_AT_KEYS = (
    "five_hour_limit_reset_at",
    "gpt_5_3_codex_spark_five_hour_limit_reset_at",
)

USAGE_METRIC_LABELS: dict[str, str] = {
    "five_hour_limit": "5시간 사용 한도",
    "weekly_limit": "주간 사용 한도",
    "gpt_5_3_codex_spark_five_hour_limit": "gpt-5.3-codex-spark 5시간 사용 한도",
    "gpt_5_3_codex_spark_weekly_limit": "gpt-5.3-codex-spark 주간 사용 한도",
    "monthly_limit": "월간 사용 한도",
    "remaining_credit": "남은 크레딧",
}

USAGE_METRIC_SHORT_LABELS: dict[str, str] = {
    "five_hour_limit": "5시간 사용 한도",
    "weekly_limit": "주간 사용 한도",
    "gpt_5_3_codex_spark_five_hour_limit": "gpt-5.3-codex-spark 5시간 사용 한도",
    "gpt_5_3_codex_spark_weekly_limit": "gpt-5.3-codex-spark 주간 사용 한도",
    "monthly_limit": "월간 사용 한도",
    "remaining_credit": "남은 크레딧",
}

USAGE_RESET_TOOLTIP_INDENT = "      "

USAGE_RESET_LABELS: dict[str, str] = {
    "five_hour_limit_reset_at": "5시간 한도",
    "weekly_limit_reset_at": "주간 한도",
    "gpt_5_3_codex_spark_five_hour_limit_reset_at": "gpt-5.3-codex-spark 5시간 한도",
    "gpt_5_3_codex_spark_weekly_limit_reset_at": "gpt-5.3-codex-spark 주간 한도",
    "monthly_limit_reset_at": "월간 한도",
}

USAGE_LIMIT_RESET_MIN_FORWARD_JUMP_SECONDS = 3600
# Reset timestamps can disappear when a usage window has fully replenished.
USAGE_LIMIT_RESET_COMPLETE_PERCENT = 99.0
USAGE_LIMIT_RESET_MIN_PERCENTAGE_POINT_JUMP = 5.0
USAGE_LIMIT_RESET_MAX_INFERENCE_GAP_SECONDS = 15 * 60

class _RefreshableTooltipLines(list):
    def __init__(self, rows, refresh):
        super().__init__(rows)
        self.refresh = refresh
        return


_USAGE_PAGE_PROBE_TEMPLATE = r"""
async () => {
  const normalize = (value) =>
    String(value || '')
      .replace(/\r/g, '\n')
      .split('\n')
      .map((line) => line.trim().replace(/\s+/g, ' '))
      .filter(Boolean)
      .join(' ')
      .trim();
  // Inactive analytics panels remain mounted. Only rendered text owns current usage.
  const isVisible = (node) => Boolean(node && node.getClientRects().length
    && !['hidden', 'collapse'].includes(getComputedStyle(node).visibility));
  const renderedText = (node) => !isVisible(node) ? ''
    : (typeof node.innerText === 'string' ? node.innerText : (node.textContent || ''));
  const normalizeToken = (value) =>
    normalize(value).toLowerCase().replace(/[\s:：\-_|\t]/g, '');
  const valuePattern = /(\d+(?:\.\d+)?\s*\/\s*\d+(?:\.\d+)?)|(\d+(?:\.\d+)?\s*%)/;
  const headingTags = new Set(['H1', 'H2', 'H3', 'H4', 'H5', 'H6']);
  const aliases = __USAGE_METRIC_ALIASES__;
  const tabs = new URLSearchParams(location.search).getAll('tab');
  const legacyUsageRoute = location.origin === 'https://chatgpt.com'
    && location.pathname === '/' && location.hash.toLowerCase() === '#settings/usage'
    && (!tabs.length || (tabs.length === 1 && tabs[0] === 'overview'));
  const legacyUsagePanel = legacyUsageRoute
    ? Array.from(document.querySelectorAll('[role="dialog"] [role="tabpanel"][data-state="active"][id$="-content-Usage"]'))
      .find((panel) => isVisible(panel)) : null;
  // Legacy settings sit outside the background chat main. Never inspect that
  // chat or another settings panel while waiting for the active usage panel.
  const scope = legacyUsageRoute ? legacyUsagePanel : document.querySelector('main') || document.body;
  if (!scope) {
    return { url: location.href, title: document.title, mainText: '', metricBlocks: [] };
  }
  const metricAliases = Object.entries(aliases).flatMap(([key, values]) =>
    (Array.isArray(values) ? values : []).map((alias) => ({
      key,
      alias,
      aliasToken: normalizeToken(alias),
      aliasLower: normalize(alias).toLowerCase(),
    }))
  );
  const getMetricKey = (text) => {
    const raw = normalize(text).toLowerCase();
    const token = normalizeToken(text);
    if (!token) return '';
    let bestKey = '';
    let bestLength = -1;
    let bestIndex = Number.MAX_SAFE_INTEGER;
    for (const candidate of metricAliases) {
      if (!candidate.aliasToken) continue;
      let index = raw.indexOf(candidate.aliasLower);
      if (index < 0) {
        index = token.indexOf(candidate.aliasToken);
      }
      if (index < 0) continue;
      const aliasLength = candidate.aliasToken.length;
      if (aliasLength > bestLength || (aliasLength === bestLength && index < bestIndex)) {
        bestKey = candidate.key;
        bestLength = aliasLength;
        bestIndex = index;
      }
    }
    return bestKey;
  };
  const collectValueCandidates = (boundary, labelText) => {
    const values = [];
    const seen = new Set();
    const nodes = [boundary, ...Array.from(boundary.querySelectorAll('*'))];
    for (const node of nodes) {
      const text = normalize(renderedText(node));
      if (!text || text === normalize(labelText) || text.length > 80) continue;
      if (!/[0-9]/.test(text)) continue;
      if (!seen.has(text)) {
        seen.add(text);
        values.push(text);
      }
    }
    return values;
  };
  const resetMarkerPattern = /(reset|resets|resetting|refresh|renews|renewal|초기화|재설정|갱신)/i;
  const toIsoFromLocalParts = (year, month, day, ampm, hour, minute, second = 0) => {
    let h = Number(hour);
    if (!Number.isFinite(h)) return '';
    const marker = String(ampm || '').trim();
    if (marker === '오후' && h < 12) h += 12;
    if (marker === '오전' && h === 12) h = 0;
    const date = new Date(
      Number(year),
      Number(month) - 1,
      Number(day),
      h,
      Number(minute),
      Number(second) || 0,
      0
    );
    return Number.isNaN(date.getTime()) ? '' : date.toISOString();
  };
  const parseKoreanResetIso = (value) => {
    const raw = normalize(value);
    if (!raw) return '';
    // The settings overview puts the exact instant in a localized title.
    const full = raw.match(/(\d{4})년\s*(\d{1,2})월\s*(\d{1,2})일(?:\s*[가-힣]+요일)?\s*(오전|오후)\s*(\d{1,2})시\s*(\d{1,2})분(?:\s*(\d{1,2})초)?\s*GMT([+-])(\d{1,2})(?::(\d{2}))?/);
    if (full) {
      let hour = Number(full[5]) % 12 + (full[4] === '오후' ? 12 : 0);
      const offset = (Number(full[9]) * 60 + Number(full[10] || 0)) * (full[8] === '-' ? -1 : 1);
      return new Date(Date.UTC(Number(full[1]), Number(full[2]) - 1, Number(full[3]), hour,
        Number(full[6]), Number(full[7] || 0)) - offset * 60000).toISOString();
    }
    let match = raw.match(/(\d{4})\.\s*(\d{1,2})\.\s*(\d{1,2})\.\s*(오전|오후)\s*(\d{1,2}):(\d{2})(?::(\d{2}))?/);
    if (match) {
      return toIsoFromLocalParts(match[1], match[2], match[3], match[4], match[5], match[6], match[7] || 0);
    }
    match = raw.match(/(오전|오후)\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(?:초기화|재설정|갱신)?/);
    if (!match) return '';
    const now = new Date();
    let h = Number(match[2]);
    if (match[1] === '오후' && h < 12) h += 12;
    if (match[1] === '오전' && h === 12) h = 0;
    const date = new Date(
      now.getFullYear(),
      now.getMonth(),
      now.getDate(),
      h,
      Number(match[3]),
      Number(match[4] || 0),
      0
    );
    if (date.getTime() < now.getTime() - 60000) {
      date.setDate(date.getDate() + 1);
    }
    return Number.isNaN(date.getTime()) ? '' : date.toISOString();
  };
  const parseResetIso = (value) => {
    const raw = normalize(value);
    if (!raw) return '';
    const isoMatch = raw.match(/\d{4}-\d{2}-\d{2}[T ]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?/);
    const candidates = [];
    if (isoMatch) candidates.push(isoMatch[0].replace(' ', 'T'));
    const koreanIso = parseKoreanResetIso(raw);
    if (koreanIso) return koreanIso;
    candidates.push(raw.replace(/^(resets?|resetting|renews|refreshes)\s*(at|on)?\s*/i, '').trim());
    for (const candidate of candidates) {
      if (!candidate) continue;
      const parsed = Date.parse(candidate);
      if (!Number.isNaN(parsed)) return new Date(parsed).toISOString();
    }
    return '';
  };
  const countMetricLabels = (node) => {
    if (!node) return 0;
    let count = getMetricKey(renderedText(node)) ? 1 : 0;
    if (!node.querySelectorAll) return count;
    for (const child of Array.from(node.querySelectorAll('*'))) {
      if (getMetricKey(renderedText(child))) {
        count += 1;
      }
    }
    return count;
  };
  const cleanProfileName = (value) => {
    let text = normalize(value);
    if (!text || text.length > 96) return '';
    text = text
      .replace(/^(profile|account|user|menu|open|프로필|계정|사용자|메뉴)\s*[:：-]?\s*/i, '')
      .replace(/\s*(profile|account|menu|프로필|계정|메뉴)\s*$/i, '')
      .replace(/\s+(pro|plus|team|enterprise|free)$/i, '')
      .trim();
    if (!text || text.length > 40) return '';
    const lowered = text.toLowerCase();
    if (/@/.test(text) || /^\+?\d[\d\s().-]{5,}$/.test(text)) return '';
    if (/^(open|close|menu|settings?|profile|account|user|button|toggle|pro|plus|team|enterprise|free)$/i.test(lowered)) return '';
    if (/^(열기|닫기|메뉴|설정|프로필|계정|사용자|버튼|지정)$/.test(text)) return '';
    if (/(메뉴\s*열기|프로필\s*메뉴|알림\s*열기|사용자\s*지정|그룹화\s*기준)/.test(text)) return '';
    if (/(log in|sign in|logout|log out|로그인|로그아웃|설정|settings)/i.test(lowered)) return '';
    return text;
  };
  const fetchIdentityJson = async (path, headers = {}) => {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 2500);
    try {
      const response = await fetch(path, {
        credentials: 'include',
        cache: 'no-store',
        redirect: 'error',
        headers,
        signal: controller.signal,
      });
      return { status: response.status, data: response.ok ? await response.json() : null };
    } finally {
      clearTimeout(timeout);
    }
  };
  const collectSessionIdentity = async () => {
    const identity = { profileName: '', accountId: '', planType: '', authenticated: false };
    try {
      const result = await fetchIdentityJson('/api/auth/session');
      const session = result.data;
      if (!session || typeof session !== 'object') return identity;
      const user = session.user && typeof session.user === 'object' ? session.user : {};
      const account = session.account && typeof session.account === 'object' ? session.account : {};
      identity.accountId = String(
        account.id || account.account_id || account.accountId
        || session.account_id || session.accountId
        || user.account_id || user.accountId || ''
      ).trim();
      identity.planType = String(
        account.planType || account.plan_type || session.planType || session.plan_type || ''
      ).trim();
      const userId = typeof user.id === 'string' ? user.id.trim() : '';
      identity.authenticated = Boolean(userId && identity.accountId);
      if (!userId || typeof session.accessToken !== 'string' || !session.accessToken) {
        return identity;
      }
      // ChatGPT's editable profile is separate from the login provider's name.
      // Resolve it for this exact session user, without opening a menu or trusting caches.
      const profileResult = await fetchIdentityJson(
        '/backend-api/calpico/chatgpt/profile/' + encodeURIComponent(userId),
        { Authorization: 'Bearer ' + session.accessToken }
      );
      const profile = profileResult.data;
      if (profileResult.status === 404) {
        identity.profileName = cleanProfileName(user.displayName || user.name || '');
      } else if (profile && profile.user_id === userId) {
        const customName = typeof profile.display_name === 'string'
          ? normalize(profile.display_name) : '';
        identity.profileName = customName && customName.length <= 96
          ? customName : cleanProfileName(user.displayName || user.name || '');
      }
    } catch (_) {
      // Preserve usage collection and the last verified name on transient identity errors.
    }
    return identity;
  };
  const metersByNode = new WeakMap();
  const visibleMeters = (node) => {
    if (!metersByNode.has(node)) {
      metersByNode.set(node, Array.from(node.querySelectorAll('progress, [role="progressbar"]')).filter(isVisible));
    }
    return metersByNode.get(node);
  };
  // Slash dates in a reset row also match the numeric usage ratio.
  const isResetRow = (text) =>
    resetMarkerPattern.test(text) && !text.includes('%') && !getMetricKey(text);
  const hasOwnHeading = (node) => {
    if (getMetricKey(renderedText(node))) return true;
    // Even an unknown card can have a title followed by a complete meter row.
    const children = Array.from(node.children);
    const row = children.find(child => visibleMeters(child).length && valuePattern.test(renderedText(child)));
    if (!row) return false;
    return children.slice(0, children.indexOf(row)).some(child => {
      const title = normalize(renderedText(child));
      return title && !valuePattern.test(title) && !resetMarkerPattern.test(title);
    });
  };
  // A short common parent can name just one known limit while the first
  // percentage and reset belong to another, newly renamed card.
  const spansCards = (node, text) => {
    if (visibleMeters(node).length > 1) return true;
    if (!valuePattern.test(text)) return false;
    if (/불러오는\s*중|\bloading\b/i.test(text)) return true;
    // A card can show both used and remaining. Follow the reading through
    // wrappers and look for a separate period title, even before it loads.
    let branch = node;
    while (branch) {
      const children = Array.from(branch.children);
      const readings = children.filter(child => {
        const childText = renderedText(child);
        return valuePattern.test(childText) && !isResetRow(childText);
      });
      if (readings.length > 1) return readings.some(child => getMetricKey(renderedText(child)));
      const [reading] = readings;
      if (!reading) break;
      // A heading such as "Plan limits" alone does not identify a period.
      if (children.some(child => child !== reading && getMetricKey(renderedText(child)))
          && hasOwnHeading(reading)) return true;
      branch = reading;
    }
    return false;
  };
  const collectResetCandidates = (boundary, labelEl) => {
    const resetCandidates = [];
    const resetAtCandidates = [];
    const seen = new Set();
    const seenIso = new Set();
    const add = (value, allowWithoutMarker = false) => {
      const text = normalize(value);
      if (!text || text.length > 180 || !/[0-9]/.test(text)) return;
      if (!allowWithoutMarker && !resetMarkerPattern.test(text)) return;
      if (!seen.has(text)) {
        seen.add(text);
        resetCandidates.push(text);
      }
      const iso = parseResetIso(text);
      if (iso && !seenIso.has(iso)) {
        seenIso.add(iso);
        resetAtCandidates.push(iso);
      }
    };
    const addNodeTree = (node, allowWithoutMarker = false) => {
      if (!isVisible(node)) return;
      add(renderedText(node), allowWithoutMarker);
      if (node.getAttribute) {
        add(node.getAttribute('datetime') || '', allowWithoutMarker);
        add(node.getAttribute('title') || '', allowWithoutMarker || resetMarkerPattern.test(renderedText(node)));
        add(node.getAttribute('aria-label') || '', allowWithoutMarker);
      }
      if (!node.querySelectorAll) return;
      for (const child of Array.from(node.querySelectorAll('*'))) {
        if (!isVisible(child)) continue;
        add(renderedText(child), allowWithoutMarker);
        if (!child.getAttribute) continue;
        add(child.getAttribute('datetime') || '', allowWithoutMarker);
        add(child.getAttribute('title') || '', allowWithoutMarker || resetMarkerPattern.test(renderedText(child)));
        add(child.getAttribute('aria-label') || '', allowWithoutMarker);
      }
    };
    const timeNodes = Array.from(boundary.querySelectorAll('time'));
    for (const node of timeNodes) {
      addNodeTree(node, true);
    }
    addNodeTree(boundary, false);
    // Some cards put the deadline one row below the meter. Never search
    // through the other cards or the reset-credit section for that row.
    if (visibleMeters(boundary).length) {
      const parent = boundary.parentElement;
      if (!resetAtCandidates.length && parent && !spansCards(parent, renderedText(parent))) {
        for (const sibling of parent.children) {
          if (sibling === boundary) continue;
          const text = normalize(renderedText(sibling));
          if (isResetRow(text)) addNodeTree(sibling);
        }
      }
      return { reset_candidates: resetCandidates, reset_at_candidates: resetAtCandidates };
    }
    let current = labelEl;
    for (let depth = 0; current && current !== scope && depth < 5; depth += 1) {
      const parent = current.parentElement;
      if (!parent) break;
      const parentText = normalize(renderedText(parent));
      if (spansCards(parent, parentText)) break;
      if (parentText && parentText.length <= 360 && countMetricLabels(parent) <= 3) {
        addNodeTree(parent, false);
      }
      const siblings = Array.from(parent.children || []);
      const index = siblings.indexOf(current);
      const start = Math.max(0, index - 2);
      const end = Math.min(siblings.length - 1, index + 2);
      for (let i = start; i <= end; i += 1) {
        const sibling = siblings[i];
        const text = normalize(renderedText(sibling));
        if (text && text.length <= 260 && countMetricLabels(sibling) <= 1) {
          addNodeTree(sibling, false);
        }
      }
      current = parent;
    }
    return {
      reset_candidates: resetCandidates,
      reset_at_candidates: resetAtCandidates,
    };
  };
  const findBoundary = (labelEl) => {
    let boundary = labelEl;
    let current = labelEl;
    while (current && current !== scope) {
      const text = normalize(renderedText(current));
      if (text && text.length <= 260 && valuePattern.test(text)) {
        if (spansCards(current, text)) break;
        const labelsInside = Array.from(current.querySelectorAll('*'))
          .map((el) => getMetricKey(renderedText(el)))
          .filter(Boolean);
        if (labelsInside.length <= 2) {
          boundary = current;
          break;
        }
      }
      current = current.parentElement;
    }
    return boundary;
  };
  const findHeading = (boundary) => {
    let current = boundary;
    while (current && current !== scope) {
      const heading = Array.from(current.children || []).find((child) => isVisible(child) && headingTags.has(child.tagName));
      if (heading) return normalize(renderedText(heading));
      current = current.parentElement;
    }
    return '';
  };
  const metricBlocks = [];
  const seen = new Set();
  // Ancestors are visited first. A meter inside a named card (notably
  // Spark) must not introduce a second limit through its generic aria-label.
  const labeledMeters = new Set();
  const elements = [scope, ...Array.from(scope.querySelectorAll('*'))];
  for (const element of elements) {
    const text = normalize(renderedText(element));
    if (!text || text.length > 120) continue;
    let label = text;
    let metricKey = getMetricKey(text);
    if (!metricKey && valuePattern.test(text)) {
      const meters = visibleMeters(element);
      if (meters.length === 1 && !labeledMeters.has(meters[0])) {
        label = normalize(meters[0].getAttribute('aria-label'));
        metricKey = getMetricKey(label);
      }
    }
    if (!metricKey) continue;
    const boundary = findBoundary(element);
    const blockText = normalize(renderedText(boundary));
    if (!blockText || spansCards(boundary, blockText)) continue;
    const [meter] = visibleMeters(boundary);
    if (meter) {
      // A loading neighbor may supply the only heading in a shared parent.
      // Only a matching period can own the meter, including a model-specific
      // title paired with its generic period label.
      const meterKey = getMetricKey(meter.getAttribute('aria-label'));
      if (meterKey && metricKey !== meterKey && !metricKey.endsWith('_' + meterKey)) continue;
      if (metricKey !== 'remaining_credit') labeledMeters.add(meter);
    }
    const dedupeKey = `${metricKey}::${blockText}`;
    if (seen.has(dedupeKey)) continue;
    seen.add(dedupeKey);
    const resetInfo = collectResetCandidates(boundary, element);
    metricBlocks.push({
      metric_key: metricKey,
      label_text: label,
      block_text: blockText,
      heading_text: findHeading(boundary),
      value_candidates: collectValueCandidates(boundary, text),
      reset_candidates: resetInfo.reset_candidates,
      reset_at_candidates: resetInfo.reset_at_candidates,
      boundary_tag: boundary.tagName || '',
      boundary_role: boundary.getAttribute ? (boundary.getAttribute('role') || '') : '',
    });
  }
  const hasLimit = metricBlocks.some((block) => block.metric_key !== 'remaining_credit');
  const creditAmount = /(?:\d[\d,.]*\s*(?:크레딧\s*남음|credits?\s*remaining))|(?:(?:남은|잔여)\s*크레딧|remaining\s*credits?)\s*:?\s*\d/i;
  const creditsOnly = Boolean(legacyUsagePanel && !hasLimit
    && legacyUsagePanel.getAttribute('aria-busy') !== 'true'
    && !legacyUsagePanel.querySelector('[aria-busy="true"], [role="progressbar"]')
    && metricBlocks.some((block) => block.metric_key === 'remaining_credit' && creditAmount.test(block.block_text)));
  // Ordinary overview credit cards can arrive before limits. Only the exact
  // legacy balance view is complete without a limit, and it still needs identity.
  const sessionIdentity = hasLimit || creditsOnly
    ? await collectSessionIdentity() : { profileName: '', accountId: '', planType: '', authenticated: false };
  return {
    url: location.href,
    title: document.title,
    mainText: normalize(renderedText(scope)),
    profileName: sessionIdentity.profileName,
    accountId: creditsOnly && !sessionIdentity.authenticated ? '' : sessionIdentity.accountId,
    planType: sessionIdentity.planType,
    creditsOnly,
    metricBlocks,
  };
}
"""

USAGE_METRIC_ALIASES: dict[str, tuple[str, ...]] = {
    "five_hour_limit": (
        "5시간 사용 한도",
        "5시간 단위 한도",
        "5시간한도",
        "5-hour usage limit",
        "5 hour usage limit",
        "5h usage limit",
        "5-hour limit",
    ),
    "weekly_limit": (
        "주간 사용 한도",
        "주간한도",
        "weekly usage limit",
        "weekly limit",
    ),
    "monthly_limit": (
        "월 사용 한도",
        "월간 사용 한도",
        "월간한도",
        "monthly usage limit",
        "monthly limit",
    ),
    "gpt_5_3_codex_spark_five_hour_limit": (
        "gpt-5.3-codex-spark 5시간 사용 한도",
        "gpt-5.3-codex-spark 5시간 단위 한도",
        "gpt-5.3 codex spark 5시간 사용 한도",
        "gpt-5.3-codex-spark 5-hour usage limit",
        "gpt-5.3-codex-spark 5-hour limit",
        "gpt-5.3 codex spark 5-hour usage limit",
        "gpt-5.3-codex-spark 5 hour usage limit",
    ),
    "gpt_5_3_codex_spark_weekly_limit": (
        "gpt-5.3-codex-spark 주간 사용 한도",
        "gpt-5.3 codex spark 주간 사용 한도",
        "gpt-5.3-codex-spark weekly usage limit",
        "gpt-5.3 codex spark weekly usage limit",
        "gpt-5.3-codex-spark weekly limit",
    ),
    "remaining_credit": (
        "남은 크레딧",
        "잔여 크레딧",
        "크레딧 남음",
        "remaining credit",
        "credits remaining",
    ),
}

# The browser and the snapshot parser must recognize the same card titles.
USAGE_PAGE_PROBE_SCRIPT = _USAGE_PAGE_PROBE_TEMPLATE.replace(
    "__USAGE_METRIC_ALIASES__", json.dumps(USAGE_METRIC_ALIASES, ensure_ascii=False)
)


def normalize_usage_value(value: str) -> str:
    text = str(value or "").replace("\r", "\n")
    parts: list[str] = []
    for line in text.split("\n"):
        cleaned = " ".join(str(line).strip().split())
        if cleaned:
            parts.append(cleaned)
    return " ".join(parts).strip()


_PROFILE_NAME_REJECT_EXACT_PATTERN = re.compile(
    r"^(?:"
    r"open|close|menu|settings?|profile|account|user|button|toggle|"
    r"my|your|edit|switch|view|"
    r"pro|plus|team|enterprise|free|"
    r"열기|닫기|메뉴|설정|프로필|계정|사용자|버튼|지정|내|나의"
    r")$",
    re.IGNORECASE,
)

_PROFILE_NAME_REJECT_FRAGMENT_PATTERN = re.compile(
    r"(?:"
    r"log in|sign in|logout|log out|settings|"
    r"(?:account|profile|user)\s+menu|"
    r"로그인|로그아웃|설정|메뉴\s*열기|프로필\s*메뉴|알림\s*열기|"
    r"계정\s*메뉴|사용자\s*지정|그룹화\s*기준"
    r")",
    re.IGNORECASE,
)


def sanitize_profile_name(value: Any, *, verified: bool = False) -> str:
    text = normalize_usage_value(str(value or ""))
    if not text or len(text) > 96:
        return ""
    if verified:
        # Structured, identity-bound names are literal user data, not menu labels.
        return text
    text = re.sub(
        r"^(?:account|profile|user)\s+menu\s*[:：\-]?\s*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"^(?:계정|프로필|사용자)\s*메뉴\s*[:：\-]?\s*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"^(?:my|your|edit|switch|view|open)\s+(?:account|profile)\s*[:：\-]?\s*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"^(?:내|나의)\s*(?:계정|프로필)\s*[:：\-]?\s*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"^(profile|account|user|menu|open|프로필|계정|사용자|메뉴)\s*[:：-]?\s*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"\s*(profile|account|menu|프로필|계정|메뉴)\s*$",
        "",
        text,
        flags=re.IGNORECASE,
    ).strip()
    text = re.sub(
        r"\s+(pro|plus|team|enterprise|free)$",
        "",
        text,
        flags=re.IGNORECASE,
    ).strip()
    if not text or len(text) > 40:
        return ""
    if "@" in text:
        return ""
    if re.fullmatch(r"\+?\d[\d\s().-]{5,}", text):
        return ""
    if _PROFILE_NAME_REJECT_EXACT_PATTERN.search(text):
        return ""
    if _PROFILE_NAME_REJECT_FRAGMENT_PATTERN.search(text):
        return ""
    return text


def _normalize_match_token(text: str) -> str:
    raw = normalize_usage_value(text).lower()
    for token in (" ", ":", "：", "-", "_", "|", "\t"):
        raw = raw.replace(token, "")
    return raw


_RESET_AT_PATTERN = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{1,2}:\d{2}"
    r"(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?"
)

_KOREAN_DOTTED_DATETIME_PATTERN = re.compile(
    r"(\d{4})\.\s*(\d{1,2})\.\s*(\d{1,2})\.\s*"
    r"(오전|오후)\s*(\d{1,2}):(\d{2})(?::(\d{2}))?"
)

_KOREAN_TIME_PATTERN = re.compile(
    r"(오전|오후)\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(?:초기화|재설정|갱신)?"
)

_ENGLISH_MONTH_DATETIME_PATTERN = re.compile(
    r"(?:resets?|resetting|renews|refreshes)?\s*"
    r"([A-Za-z]{3,9})\s+(\d{1,2}),\s*(\d{4})\s+"
    r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM)",
    re.IGNORECASE,
)

_ENGLISH_TIME_PATTERN = re.compile(
    r"(?:resets?|resetting|renews|refreshes)?\s*"
    r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM)",
    re.IGNORECASE,
)

_ENGLISH_MONTHS: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_KOREA_TZ = timezone(timedelta(hours=9), name="KST")


def _find_alias_in_line(line: str, aliases: tuple[str, ...]) -> tuple[str | None, int]:
    line_text = str(line or "")
    line_match = _normalize_match_token(line_text)
    lowered = normalize_usage_value(line_text).lower()
    if not line_match:
        return None, -1

    best_alias: str | None = None
    best_idx = -1
    best_length = -1
    for alias in sorted(aliases, key=len, reverse=True):
        alias_text = str(alias or "").strip()
        if not alias_text:
            continue
        alias_match = _normalize_match_token(alias_text)
        if not alias_match:
            continue
        idx = lowered.find(alias_text.lower())
        if idx < 0:
            idx = line_match.find(alias_match)
        if idx < 0:
            continue
        alias_length = len(alias_match)
        if alias_length > best_length or (alias_length == best_length and idx < best_idx):
            best_alias = alias_text
            best_idx = idx
            best_length = alias_length
    return best_alias, best_idx


def _find_metric_alias_in_line(line: str) -> tuple[str | None, str | None, int]:
    best_key: str | None = None
    best_alias: str | None = None
    best_idx = -1
    best_length = -1
    for key in USAGE_METRIC_KEYS:
        alias, idx = _find_alias_in_line(line, USAGE_METRIC_ALIASES.get(key, ()))
        if alias is None:
            continue
        alias_length = len(_normalize_match_token(alias))
        if alias_length > best_length or (alias_length == best_length and idx < best_idx):
            best_key = key
            best_alias = alias
            best_idx = idx
            best_length = alias_length
    return best_key, best_alias, best_idx


def _line_contains_any_usage_label(line: str) -> bool:
    key, _, _ = _find_metric_alias_in_line(line)
    return key is not None


def _format_remaining_percent(value: float) -> str:
    clamped = max(0.0, min(100.0, float(value)))
    rendered = f"{clamped:.4f}".rstrip("0").rstrip(".")
    return f"{rendered}%"


def _metric_value_is_explicitly_used(value: str) -> bool:
    text = normalize_usage_value(value)
    return bool(
        re.search(r"\bused\b\s*[:：-]?\s*\d+(?:\.\d+)?\s*%", text, re.IGNORECASE)
        or re.search(
            r"\d+(?:\.\d+)?\s*%\s*(?:used\b|사용(?:됨)?|소진(?:됨)?)",
            text,
            re.IGNORECASE,
        )
    )


def _normalize_metric_candidate(key: str, value: str) -> str:
    text = normalize_usage_value(value)
    if not text:
        return ""
    try:
        import re
    except Exception:
        return ""

    if key in USAGE_LIMIT_METRIC_KEYS:
        ratio = re.search(r"(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)", text)
        if ratio:
            used = float(ratio.group(1))
            limit = float(ratio.group(2))
            if limit <= 0.0:
                return ""
            return _format_remaining_percent(100.0 - (used / limit * 100.0))
        percent = re.search(r"(\d+(?:\.\d+)?)\s*%", text)
        if percent:
            if text.count("%") > 1:
                remaining = re.search(
                    r"(\d+(?:\.\d+)?)\s*%\s*(?:남음|remaining\b|left\b)", text, re.IGNORECASE
                )
                if remaining:
                    return _format_remaining_percent(float(remaining.group(1)))
            parsed = float(percent.group(1))
            if _metric_value_is_explicitly_used(text):
                parsed = 100.0 - parsed
            return _format_remaining_percent(parsed)
        return ""

    if key == "remaining_credit":
        if "%" in text or "/" in text:
            return ""
        number = re.search(r"\d[\d,]*", text)
        if not number:
            return ""
        return number.group(0).replace(",", "")

    return text


def _migrate_legacy_snapshot_payload(value: Any) -> dict[str, Any]:
    payload = dict(value) if isinstance(value, dict) else {}
    for metric_key in USAGE_LIMIT_METRIC_KEYS:
        raw_value = normalize_usage_value(payload.get(metric_key, ""))
        if re.search(r"\d+(?:\.\d+)?\s*/\s*\d+(?:\.\d+)?", raw_value):
            payload[metric_key] = _normalize_metric_candidate(metric_key, raw_value)
            continue
        payload[metric_key] = ""
        reset_key = USAGE_LIMIT_RESET_AT_KEY_BY_METRIC.get(metric_key, "")
        if reset_key:
            payload[reset_key] = ""
    return payload


def parse_usage_metrics_from_text(raw_text: str) -> dict[str, str]:
    text = str(raw_text or "")
    if not text.strip():
        return {}

    lines: list[str] = []
    for line in text.replace("\r", "\n").split("\n"):
        norm = normalize_usage_value(line)
        if norm:
            lines.append(norm)

    if not lines:
        return {}

    parsed: dict[str, str] = {}

    for idx, line in enumerate(lines):
        key, alias, start_idx = _find_metric_alias_in_line(line)
        if key is None or alias is None or key in parsed:
            continue

        value = ""
        if start_idx >= 0:
            cut = start_idx + len(alias)
            inline_candidate = line[cut:].strip(" :：-|")
            value = _normalize_metric_candidate(key, inline_candidate)
        if not value:
            j = idx + 1
            while j < len(lines):
                candidate = normalize_usage_value(lines[j])
                if not candidate:
                    j += 1
                    continue
                if _line_contains_any_usage_label(candidate):
                    break
                candidate_value = _normalize_metric_candidate(key, candidate)
                if candidate_value:
                    value = candidate_value
                    break
                j += 1
        value = _normalize_metric_candidate(key, value)
        if value:
            parsed[key] = value

    # Fallback: robust colon parsing over the full flattened text.
    if len(parsed) < len(USAGE_METRIC_KEYS):
        for line in lines:
            key, alias, start_idx = _find_metric_alias_in_line(line)
            if key is None or alias is None or key in parsed or start_idx < 0:
                continue
            cut = start_idx + len(alias)
            inline_candidate = line[cut:].strip(" :：-|")
            value = _normalize_metric_candidate(key, inline_candidate)
            if value:
                parsed[key] = value

    return parsed


def _find_metric_key_for_label(text: str) -> str | None:
    key, _, _ = _find_metric_alias_in_line(text)
    return key


def _normalize_value_candidates(raw_value: Any) -> list[str]:
    if isinstance(raw_value, list):
        values = raw_value
    elif raw_value is None:
        values = []
    else:
        values = [raw_value]
    normalized: list[str] = []
    seen: set[str] = set()
    for item in values:
        text = normalize_usage_value(str(item or ""))
        if not text or text in seen:
            continue
        seen.add(text)
        normalized.append(text)
    return normalized


def _usage_metric_alias_occurrences(value: str) -> list[tuple[int, int, str]]:
    text = normalize_usage_value(value)
    if not text:
        return []
    lowered = text.lower()
    raw_matches: list[tuple[int, int, str]] = []
    for key in USAGE_METRIC_KEYS:
        for alias in sorted(USAGE_METRIC_ALIASES.get(key, ()), key=len, reverse=True):
            needle = normalize_usage_value(alias).lower()
            if not needle:
                continue
            start = 0
            while True:
                idx = lowered.find(needle, start)
                if idx < 0:
                    break
                raw_matches.append((idx, idx + len(needle), key))
                start = idx + 1

    raw_matches.sort(key=lambda item: (-(item[1] - item[0]), item[0], item[2]))
    selected: list[tuple[int, int, str]] = []
    for start, end, key in raw_matches:
        if any(not (end <= used_start or start >= used_end) for used_start, used_end, _ in selected):
            continue
        selected.append((start, end, key))
    selected.sort(key=lambda item: (item[0], item[1], item[2]))
    return selected


def _text_has_other_usage_metric(value: str, metric_key: str) -> bool:
    return any(
        key != metric_key
        for _, _, key in _usage_metric_alias_occurrences(value)
    )


def _usage_metric_label_keys(value: str) -> set[str]:
    """Metrics named in ``value``, matched like card labels are classified.

    Labels are classified on the separator-free token (_find_alias_in_line),
    where "5시간 한도" matches the "5시간한도" alias; the spaced search in
    _usage_metric_alias_occurrences misses such text. Overlaps resolve to the
    longest alias, so a Spark label does not also count as the main limit.
    """
    token = _normalize_match_token(value)
    if not token:
        return set()
    matches: list[tuple[int, int, str]] = []
    for key in USAGE_METRIC_KEYS:
        for alias in USAGE_METRIC_ALIASES.get(key, ()):
            needle = _normalize_match_token(alias)
            if not needle:
                continue
            start = token.find(needle)
            while start >= 0:
                matches.append((start, start + len(needle), key))
                start = token.find(needle, start + 1)
    matches.sort(key=lambda item: (-(item[1] - item[0]), item[0], item[2]))
    selected: list[tuple[int, int, str]] = []
    for start, end, key in matches:
        if any(start < used_end and used_start < end for used_start, used_end, _ in selected):
            continue
        selected.append((start, end, key))
    return {key for _, _, key in selected}


def _scoped_reset_candidate_fragments(value: str, metric_key: str) -> list[str]:
    text = normalize_usage_value(value)
    if not text:
        return []
    occurrences = _usage_metric_alias_occurrences(text)
    if not occurrences:
        return [text]

    fragments: list[str] = []
    for index, (start, _end, key) in enumerate(occurrences):
        if key != metric_key:
            continue
        next_start = len(text)
        for following_start, _following_end, _following_key in occurrences[index + 1:]:
            if following_start > start:
                next_start = following_start
                break
        fragment = text[start:next_start].strip(" \t:-|")
        if fragment:
            fragments.append(fragment)
    return fragments


def _append_reset_candidates_for_metric(
    output: list[str],
    raw_value: Any,
    metric_key: str,
    *,
    block_has_other_metric: bool,
    allow_unscoped: bool,
) -> None:
    seen = set(output)
    for candidate in _normalize_value_candidates(raw_value):
        occurrences = _usage_metric_alias_occurrences(candidate)
        if occurrences:
            fragments = _scoped_reset_candidate_fragments(candidate, metric_key)
        elif bool(allow_unscoped) and not bool(block_has_other_metric):
            fragments = [candidate]
        else:
            fragments = []
        for fragment in fragments:
            if fragment and fragment not in seen:
                seen.add(fragment)
                output.append(fragment)
    return


def _reset_candidate_fragments_for_metric(raw_block: dict[str, Any], metric_key: str) -> list[str]:
    block_text = normalize_usage_value(raw_block.get("block_text", ""))
    block_has_other_metric = _text_has_other_usage_metric(block_text, metric_key)
    candidates: list[str] = []
    _append_reset_candidates_for_metric(
        candidates,
        raw_block.get("reset_at_candidates", []),
        metric_key,
        block_has_other_metric=block_has_other_metric,
        allow_unscoped=True,
    )
    _append_reset_candidates_for_metric(
        candidates,
        raw_block.get("reset_candidates", []),
        metric_key,
        block_has_other_metric=block_has_other_metric,
        allow_unscoped=True,
    )
    _append_reset_candidates_for_metric(
        candidates,
        [
            raw_block.get("block_text", ""),
            raw_block.get("heading_text", ""),
        ],
        metric_key,
        block_has_other_metric=block_has_other_metric,
        allow_unscoped=True,
    )
    return candidates


def _reset_value_matches_metric_window(
    metric_key: str,
    reset_at: str,
    captured_at: str,
) -> bool:
    if not str(metric_key or "").endswith("five_hour_limit"):
        return True
    base = _parse_base_reset_datetime(captured_at)
    parsed = _parse_base_reset_datetime(reset_at)
    if base is None or parsed is None:
        return True
    seconds = int((parsed - base).total_seconds())
    return (
        -FIVE_HOUR_RESET_MAX_OFFSET_SECONDS
        <= seconds
        <= FIVE_HOUR_RESET_MAX_OFFSET_SECONDS
    )


def _sanitize_snapshot_reset_payload(data: dict[str, Any] | None) -> dict[str, str]:
    payload = data if isinstance(data, dict) else {}
    cleaned = {key: normalize_usage_value(payload.get(key, "")) for key in USAGE_METRIC_KEYS}
    cleaned["captured_at"] = normalize_usage_value(payload.get("captured_at", ""))
    for metric_key, reset_key in USAGE_LIMIT_RESET_AT_KEY_BY_METRIC.items():
        reset_at = normalize_usage_value(payload.get(reset_key, ""))
        if reset_at and not _reset_value_matches_metric_window(
            metric_key,
            reset_at,
            cleaned["captured_at"],
        ):
            reset_at = ""
        cleaned[reset_key] = reset_at
    captured_at = cleaned["captured_at"]
    main_five_hour_reset = cleaned.get("five_hour_limit_reset_at", "")
    if (
        main_five_hour_reset
        and cleaned.get("gpt_5_3_codex_spark_five_hour_limit_reset_at", "")
        == main_five_hour_reset
        and _reset_value_matches_metric_window(
            "five_hour_limit",
            main_five_hour_reset,
            captured_at,
        )
    ):
        cleaned["gpt_5_3_codex_spark_five_hour_limit_reset_at"] = ""

    five_hour_scale_resets = {
        reset_at
        for reset_at in (
            cleaned.get("five_hour_limit_reset_at", ""),
            cleaned.get("gpt_5_3_codex_spark_five_hour_limit_reset_at", ""),
        )
        if reset_at
        and _reset_value_matches_metric_window(
            "five_hour_limit",
            reset_at,
            captured_at,
        )
    }
    for weekly_reset_key in (
        "weekly_limit_reset_at",
        "gpt_5_3_codex_spark_weekly_limit_reset_at",
    ):
        reset_at = cleaned.get(weekly_reset_key, "")
        if reset_at and reset_at in five_hour_scale_resets:
            cleaned[weekly_reset_key] = ""
    return cleaned


def _semantic_block_metric_key(raw_block: dict[str, Any]) -> str:
    """Return the metric a probe block labels, or "" when it labels none.

    The probe emits every short text that contains a metric alias. Text that
    names several limits describes limits instead of labelling one limit
    card, e.g. the reset-credit description "재설정을 사용해 5시간 한도, 주간
    한도 또는 둘 다를 복원하세요." shown to weekly-only plans. Classifying it by
    its longest alias invented a 5-hour limit those plans do not have.
    """
    label_text = raw_block.get("label_text", "")
    if len(_usage_metric_label_keys(label_text)) > 1:
        return ""
    key = str(_find_metric_key_for_label(label_text) or "")
    if not key:
        block_text = raw_block.get("block_text", "")
        if len(_usage_metric_label_keys(block_text)) > 1:
            # The probe's own metric_key is the same longest-alias guess.
            return ""
        key = str(_find_metric_key_for_label(block_text) or "")
    if not key:
        key = normalize_usage_value(raw_block.get("metric_key", ""))
    return key if key in USAGE_METRIC_KEYS else ""


def _semantic_block_metric_value(raw_block: dict[str, Any], key: str) -> str:
    candidates = _normalize_value_candidates(raw_block.get("value_candidates", []))
    if not candidates:
        block_text = normalize_usage_value(raw_block.get("block_text", ""))
        if block_text:
            candidates = [block_text]
    for candidate in candidates:
        value = _normalize_metric_candidate(key, candidate)
        if value:
            return value
    return ""


def extract_usage_metrics_from_semantic_blocks(raw_blocks: Any) -> dict[str, str]:
    if not isinstance(raw_blocks, list):
        return {}
    parsed: dict[str, str] = {}
    for raw_block in raw_blocks:
        if not isinstance(raw_block, dict):
            continue
        key = _semantic_block_metric_key(raw_block)
        if not key or key in parsed:
            continue
        value = _semantic_block_metric_value(raw_block, key)
        if value:
            parsed[key] = value
    return parsed


def extract_reported_usage_metric_keys_from_semantic_blocks(raw_blocks: Any) -> tuple[str, ...]:
    if not isinstance(raw_blocks, list):
        return ()
    reported: set[str] = set()
    for raw_block in raw_blocks:
        if not isinstance(raw_block, dict):
            continue
        key = _semantic_block_metric_key(raw_block)
        if key:
            reported.add(key)
    return tuple(key for key in USAGE_METRIC_KEYS if key in reported)


def _normalize_reset_at_candidate(value: str) -> str:
    text = normalize_usage_value(value)
    if not text:
        return ""
    if _RESET_AT_PATTERN.fullmatch(text):
        return text
    match = _RESET_AT_PATTERN.search(text)
    if match is None:
        return ""
    return normalize_usage_value(match.group(0))


def _coerce_korean_ampm_hour(marker: str, hour: int) -> int:
    if marker == "오후" and hour < 12:
        return hour + 12
    if marker == "오전" and hour == 12:
        return 0
    return hour


def _coerce_english_ampm_hour(marker: str, hour: int) -> int:
    normalized = str(marker or "").strip().upper()
    if normalized == "PM" and hour < 12:
        return hour + 12
    if normalized == "AM" and hour == 12:
        return 0
    return hour


def _format_reset_datetime_for_storage(value: datetime) -> str:
    return value.astimezone(_KOREA_TZ).strftime("%Y-%m-%dT%H:%M:%S+09:00")


def _parse_base_reset_datetime(value: str) -> datetime | None:
    normalized = _normalize_reset_at_candidate(value)
    if not normalized:
        return None
    try:
        parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=_KOREA_TZ)
        return parsed.astimezone(_KOREA_TZ)
    except Exception:
        return None


def _build_korean_datetime(
    year: int,
    month: int,
    day: int,
    marker: str,
    hour: int,
    minute: int,
    second: int,
) -> datetime | None:
    try:
        return datetime(
            int(year),
            int(month),
            int(day),
            _coerce_korean_ampm_hour(str(marker), int(hour)),
            int(minute),
            int(second),
            tzinfo=_KOREA_TZ,
        )
    except Exception:
        return None


def _build_english_datetime(
    year: int,
    month: int,
    day: int,
    marker: str,
    hour: int,
    minute: int,
    second: int,
) -> datetime | None:
    try:
        return datetime(
            int(year),
            int(month),
            int(day),
            _coerce_english_ampm_hour(str(marker), int(hour)),
            int(minute),
            int(second),
            tzinfo=_KOREA_TZ,
        )
    except Exception:
        return None


def _normalize_korean_reset_candidate(value: str, base_at: str = "") -> str:
    text = normalize_usage_value(value)
    if not text:
        return ""
    match = _KOREAN_DOTTED_DATETIME_PATTERN.search(text)
    if match is not None:
        parsed = _build_korean_datetime(
            int(match.group(1)),
            int(match.group(2)),
            int(match.group(3)),
            str(match.group(4)),
            int(match.group(5)),
            int(match.group(6)),
            int(match.group(7) or 0),
        )
        return _format_reset_datetime_for_storage(parsed) if parsed is not None else ""

    base = _parse_base_reset_datetime(base_at)
    if base is None:
        return ""
    match = _KOREAN_TIME_PATTERN.search(text)
    if match is None:
        return ""
    parsed = _build_korean_datetime(
        base.year,
        base.month,
        base.day,
        str(match.group(1)),
        int(match.group(2)),
        int(match.group(3)),
        int(match.group(4) or 0),
    )
    if parsed is None:
        return ""
    if parsed < base - timedelta(minutes=1):
        parsed = parsed + timedelta(days=1)
    return _format_reset_datetime_for_storage(parsed)


def _normalize_english_reset_candidate(value: str, base_at: str = "") -> str:
    text = normalize_usage_value(value)
    if not text:
        return ""
    match = _ENGLISH_MONTH_DATETIME_PATTERN.search(text)
    if match is not None:
        month = _ENGLISH_MONTHS.get(str(match.group(1) or "").lower(), 0)
        if not month:
            return ""
        parsed = _build_english_datetime(
            int(match.group(3)),
            month,
            int(match.group(2)),
            str(match.group(7)),
            int(match.group(4)),
            int(match.group(5)),
            int(match.group(6) or 0),
        )
        return _format_reset_datetime_for_storage(parsed) if parsed is not None else ""

    base = _parse_base_reset_datetime(base_at)
    if base is None:
        return ""
    match = _ENGLISH_TIME_PATTERN.search(text)
    if match is None:
        return ""
    parsed = _build_english_datetime(
        base.year,
        base.month,
        base.day,
        str(match.group(4)),
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3) or 0),
    )
    if parsed is None:
        return ""
    if parsed < base - timedelta(minutes=1):
        parsed = parsed + timedelta(days=1)
    return _format_reset_datetime_for_storage(parsed)


def extract_usage_reset_info_from_semantic_blocks(
    raw_blocks: Any,
    captured_at: str = "",
) -> dict[str, str]:
    if not isinstance(raw_blocks, list):
        return {}
    parsed: dict[str, str] = {}
    for raw_block in raw_blocks:
        if not isinstance(raw_block, dict):
            continue
        metric_key = _semantic_block_metric_key(raw_block)
        reset_key = USAGE_LIMIT_RESET_AT_KEY_BY_METRIC.get(metric_key, "")
        if not reset_key or reset_key in parsed:
            continue
        # A limit's value and its reset belong to the same card. A block that
        # only names the limit collects nearby deadlines (reset-credit expiry,
        # other cards) that are not that limit's reset.
        if not _semantic_block_metric_value(raw_block, metric_key):
            continue
        candidates = _reset_candidate_fragments_for_metric(raw_block, metric_key)
        for candidate in candidates:
            value = _normalize_reset_at_candidate(candidate)
            if not value:
                value = _normalize_korean_reset_candidate(candidate, captured_at)
            if not value:
                value = _normalize_english_reset_candidate(candidate, captured_at)
            if value and _reset_value_matches_metric_window(metric_key, value, captured_at):
                parsed[reset_key] = value
                break
    return parsed


@dataclass
class UsageSnapshot:
    five_hour_limit: str = ""
    weekly_limit: str = ""
    gpt_5_3_codex_spark_five_hour_limit: str = ""
    gpt_5_3_codex_spark_weekly_limit: str = ""
    monthly_limit: str = ""
    remaining_credit: str = ""
    captured_at: str = ""
    five_hour_limit_reset_at: str = ""
    weekly_limit_reset_at: str = ""
    gpt_5_3_codex_spark_five_hour_limit_reset_at: str = ""
    gpt_5_3_codex_spark_weekly_limit_reset_at: str = ""
    monthly_limit_reset_at: str = ""
    reported_metric_keys: tuple[str, ...] = ()
    api_credit_balance: str = ""
    api_credit_captured_at: str = ""
    api_credit_status: str = ""

    @classmethod
    def from_metrics(
        cls,
        metrics: dict[str, str] | None,
        captured_at: str = "",
        reset_info: dict[str, str] | None = None,
        reported_metric_keys: tuple[str, ...] | None = None,
    ) -> "UsageSnapshot":
        data = metrics or {}
        reset_data = reset_info or {}
        payload = {
            **{key: data.get(key, "") for key in USAGE_METRIC_KEYS},
            "captured_at": captured_at,
            **{key: reset_data.get(key, "") for key in USAGE_RESET_AT_KEYS},
        }
        snapshot = cls.from_dict(payload)
        snapshot.reported_metric_keys = tuple(
            key for key in USAGE_METRIC_KEYS if key in set(reported_metric_keys or ())
        )
        return snapshot

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "UsageSnapshot":
        payload = _sanitize_snapshot_reset_payload(data)
        raw = data if isinstance(data, dict) else {}
        return cls(
            five_hour_limit=_normalize_metric_candidate(
                "five_hour_limit", payload.get("five_hour_limit", "")
            ),
            weekly_limit=_normalize_metric_candidate(
                "weekly_limit", payload.get("weekly_limit", "")
            ),
            gpt_5_3_codex_spark_five_hour_limit=_normalize_metric_candidate(
                "gpt_5_3_codex_spark_five_hour_limit",
                payload.get("gpt_5_3_codex_spark_five_hour_limit", "")
            ),
            gpt_5_3_codex_spark_weekly_limit=_normalize_metric_candidate(
                "gpt_5_3_codex_spark_weekly_limit",
                payload.get("gpt_5_3_codex_spark_weekly_limit", "")
            ),
            monthly_limit=_normalize_metric_candidate(
                "monthly_limit", payload.get("monthly_limit", "")
            ),
            remaining_credit=normalize_usage_value(payload.get("remaining_credit", "")),
            captured_at=normalize_usage_value(payload.get("captured_at", "")),
            five_hour_limit_reset_at=normalize_usage_value(
                payload.get("five_hour_limit_reset_at", "")
            ),
            weekly_limit_reset_at=normalize_usage_value(
                payload.get("weekly_limit_reset_at", "")
            ),
            gpt_5_3_codex_spark_five_hour_limit_reset_at=normalize_usage_value(
                payload.get("gpt_5_3_codex_spark_five_hour_limit_reset_at", "")
            ),
            gpt_5_3_codex_spark_weekly_limit_reset_at=normalize_usage_value(
                payload.get("gpt_5_3_codex_spark_weekly_limit_reset_at", "")
            ),
            monthly_limit_reset_at=normalize_usage_value(
                payload.get("monthly_limit_reset_at", "")
            ),
            api_credit_balance=normalize_api_credit_balance(
                raw.get("api_credit_balance", "")
            ),
            api_credit_captured_at=normalize_usage_value(
                raw.get("api_credit_captured_at", "")
            ),
            api_credit_status=normalize_api_credit_status(
                raw.get("api_credit_status", "")
            ),
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "five_hour_limit": normalize_usage_value(self.five_hour_limit),
            "weekly_limit": normalize_usage_value(self.weekly_limit),
            "gpt_5_3_codex_spark_five_hour_limit": normalize_usage_value(
                self.gpt_5_3_codex_spark_five_hour_limit
            ),
            "gpt_5_3_codex_spark_weekly_limit": normalize_usage_value(
                self.gpt_5_3_codex_spark_weekly_limit
            ),
            "monthly_limit": normalize_usage_value(self.monthly_limit),
            "remaining_credit": normalize_usage_value(self.remaining_credit),
            "captured_at": normalize_usage_value(self.captured_at),
            "five_hour_limit_reset_at": normalize_usage_value(
                self.five_hour_limit_reset_at
            ),
            "weekly_limit_reset_at": normalize_usage_value(self.weekly_limit_reset_at),
            "gpt_5_3_codex_spark_five_hour_limit_reset_at": normalize_usage_value(
                self.gpt_5_3_codex_spark_five_hour_limit_reset_at
            ),
            "gpt_5_3_codex_spark_weekly_limit_reset_at": normalize_usage_value(
                self.gpt_5_3_codex_spark_weekly_limit_reset_at
            ),
            "monthly_limit_reset_at": normalize_usage_value(
                self.monthly_limit_reset_at
            ),
            "api_credit_balance": normalize_api_credit_balance(
                self.api_credit_balance
            ),
            "api_credit_captured_at": normalize_usage_value(
                self.api_credit_captured_at
            ),
            "api_credit_status": normalize_api_credit_status(self.api_credit_status),
        }

    def metrics(self) -> dict[str, str]:
        payload = self.to_dict()
        for key in (*USAGE_SNAPSHOT_META_KEYS, *USAGE_SNAPSHOT_API_CREDIT_KEYS):
            payload.pop(key, None)
        return payload

    def has_any_metric(self) -> bool:
        return any(bool(v) for v in self.metrics().values())

    def with_api_credit(
        self,
        reading: ApiCreditReading,
        *,
        captured_at: str,
    ) -> "UsageSnapshot":
        """Copy carrying this read of the API credit page.

        A failed read has no balance of its own: the merge keeps the last known
        one beside the new status.
        """
        succeeded = reading.status is ApiCreditStatus.OK
        return replace(
            self,
            api_credit_balance=reading.balance if succeeded else "",
            api_credit_captured_at=normalize_usage_value(captured_at) if succeeded else "",
            api_credit_status=reading.status.value,
        )

    def with_api_credit_of(self, other: "UsageSnapshot") -> "UsageSnapshot":
        return replace(
            self,
            api_credit_balance=other.api_credit_balance,
            api_credit_captured_at=other.api_credit_captured_at,
            api_credit_status=other.api_credit_status,
        )


def reconcile_snapshot_with_local_codex_usage(
    current: UsageSnapshot,
    local: LocalCodexUsageSnapshot | None,
    *,
    now: datetime | None = None,
    web_account_id: str = "",
    web_plan_type: str = "",
) -> UsageSnapshot:
    if local is None:
        return current
    local_account_id = str(local.account_id or "").strip()
    normalized_web_account_id = str(web_account_id or "").strip()
    if not local_account_id or not normalized_web_account_id:
        return current
    if local_account_id != normalized_web_account_id:
        return current
    local_plan_type = str(local.plan_type or "").strip().lower()
    normalized_web_plan_type = str(web_plan_type or "").strip().lower()
    if (
        local_plan_type
        and normalized_web_plan_type
        and local_plan_type != normalized_web_plan_type
    ):
        return current
    current_at = _parse_base_reset_datetime(current.captured_at)
    local_at = _parse_base_reset_datetime(local.captured_at)
    reference_at = now or current_at
    if current_at is None or local_at is None or reference_at is None:
        return current
    if abs((local_at - current_at).total_seconds()) > 5 * 60:
        return current
    if abs((reference_at - local_at).total_seconds()) > 5 * 60:
        return current

    local_values = {
        "five_hour_limit": local.five_hour_limit,
        "weekly_limit": local.weekly_limit,
    }
    local_resets = {
        "five_hour_limit": local.five_hour_limit_reset_at,
        "weekly_limit": local.weekly_limit_reset_at,
    }
    current_payload = current.to_dict()
    if not local.reported_metric_keys:
        return current
    for metric_key in local.reported_metric_keys:
        reset_key = USAGE_LIMIT_RESET_AT_KEY_BY_METRIC.get(metric_key, "")
        current_reset = _parse_base_reset_datetime(str(current_payload.get(reset_key, "")))
        local_reset = _parse_base_reset_datetime(local_resets.get(metric_key, ""))
        if current_reset is None or local_reset is None:
            return current
        if abs((current_reset - local_reset).total_seconds()) > 2 * 60:
            return current

    metrics = current.metrics()
    reset_info = {
        key: str(current_payload.get(key, "") or "") for key in USAGE_RESET_AT_KEYS
    }
    for metric_key in ("five_hour_limit", "weekly_limit"):
        reset_key = USAGE_LIMIT_RESET_AT_KEY_BY_METRIC[metric_key]
        if metric_key in local.reported_metric_keys:
            metrics[metric_key] = local_values[metric_key]
            reset_info[reset_key] = local_resets[metric_key]
        else:
            metrics[metric_key] = ""
            reset_info[reset_key] = ""
    reported = tuple(
        key
        for key in USAGE_METRIC_KEYS
        if (
            key in local.reported_metric_keys
            or key not in ("five_hour_limit", "weekly_limit")
            and key in current.reported_metric_keys
        )
    )
    return UsageSnapshot.from_metrics(
        metrics,
        captured_at=local.captured_at,
        reset_info=reset_info,
        reported_metric_keys=reported,
    ).with_api_credit_of(current)


@dataclass
class UsageChange:
    key: str
    label: str
    before: str
    after: str


@dataclass
class UsageLimitReset:
    key: str
    label: str
    previous_reset_at: str
    new_reset_at: str
    detected_by: str = "reset_at"


def merge_snapshot_with_previous(
    current: UsageSnapshot,
    previous: UsageSnapshot | None,
) -> UsageSnapshot:
    prev = previous if isinstance(previous, UsageSnapshot) else None
    if prev is None:
        return current
    merged = _sanitize_snapshot_reset_payload(current.to_dict())
    prev_payload = _sanitize_snapshot_reset_payload(prev.to_dict())
    reported_metric_keys = tuple(
        key for key in USAGE_METRIC_KEYS if key in set(current.reported_metric_keys)
    )
    has_reported_metric_contract = bool(reported_metric_keys)
    fresh_metric_keys = {key for key in reported_metric_keys if merged.get(key)}
    for key in USAGE_METRIC_KEYS:
        if not merged.get(key) and (
            not has_reported_metric_contract or key in reported_metric_keys
        ):
            merged[key] = prev_payload.get(key, "")
    for key in USAGE_SNAPSHOT_META_KEYS:
        if key == "captured_at":
            continue
        metric_key = next(
            (
                candidate
                for candidate, reset_key in USAGE_LIMIT_RESET_AT_KEY_BY_METRIC.items()
                if reset_key == key
            ),
            "",
        )
        if has_reported_metric_contract and metric_key not in reported_metric_keys:
            merged[key] = ""
            continue
        # A freshly observed value and its reset belong to the same window.
        # After a manual reset the page may report 100% without a deadline;
        # borrowing the previous window's deadline would fabricate freshness.
        # A window with no value at all has no deadline to carry either.
        if (
            not merged.get(key)
            and metric_key not in fresh_metric_keys
            and merged.get(metric_key)
        ):
            merged[key] = prev_payload.get(key, "")
    if not merged.get("captured_at"):
        merged["captured_at"] = prev_payload.get("captured_at", "")
    snapshot = UsageSnapshot.from_dict(merged)
    snapshot.reported_metric_keys = reported_metric_keys
    (
        snapshot.api_credit_balance,
        snapshot.api_credit_captured_at,
        snapshot.api_credit_status,
    ) = _merged_api_credit(current, prev)
    return snapshot


def _merged_api_credit(
    current: UsageSnapshot,
    previous: UsageSnapshot,
) -> tuple[str, str, str]:
    """Balance, read time and status after folding a collect into the last snapshot.

    The balance is read on its own, slower cadence, so most collects carry no
    reading: the last answer is kept as it was. A read that failed keeps the last
    known balance (with its own read time) beside the new status.
    """
    if not current.api_credit_status:
        return (
            previous.api_credit_balance,
            previous.api_credit_captured_at,
            previous.api_credit_status,
        )
    if current.api_credit_status != ApiCreditStatus.OK.value:
        return (
            previous.api_credit_balance,
            previous.api_credit_captured_at,
            current.api_credit_status,
        )
    return (
        current.api_credit_balance,
        current.api_credit_captured_at,
        current.api_credit_status,
    )


def _with_kept_api_credit(
    current: UsageSnapshot,
    previous: UsageSnapshot,
) -> UsageSnapshot:
    balance, captured_at, status = _merged_api_credit(current, previous)
    return replace(
        current,
        api_credit_balance=balance,
        api_credit_captured_at=captured_at,
        api_credit_status=status,
    )


def compute_usage_changes(
    previous: UsageSnapshot | None,
    current: UsageSnapshot,
) -> list[UsageChange]:
    if previous is None or not previous.has_any_metric():
        return []
    changes: list[UsageChange] = []
    prev_payload = previous.to_dict()
    curr_payload = current.to_dict()
    for key in USAGE_METRIC_KEYS:
        before = normalize_usage_value(prev_payload.get(key, ""))
        after = normalize_usage_value(curr_payload.get(key, ""))
        if before == after:
            continue
        if not after:
            # Missing parse is treated conservatively as no change.
            continue
        changes.append(
            UsageChange(
                key=key,
                label=USAGE_METRIC_LABELS.get(key, key),
                before=before,
                after=after,
            )
        )
    return changes


def compute_usage_limit_resets(
    baselines: dict[str, str] | None,
    current: UsageSnapshot,
    *,
    previous: UsageSnapshot | None = None,
    observed_snapshot: UsageSnapshot | None = None,
    now: datetime | None = None,
) -> list[UsageLimitReset]:
    if not isinstance(current, UsageSnapshot) or not current.has_any_metric():
        return []
    observed = (
        observed_snapshot
        if isinstance(observed_snapshot, UsageSnapshot)
        else current
    )
    now_dt = now if isinstance(now, datetime) else datetime.now(timezone.utc)
    now_ts = now_dt.timestamp()
    resets: list[UsageLimitReset] = []
    baseline_map = baselines if isinstance(baselines, dict) else {}
    observed_payload = observed.to_dict()
    prev_payload = previous.to_dict() if isinstance(previous, UsageSnapshot) else {}
    current_at = _parse_base_reset_datetime(observed.captured_at)
    previous_at = _parse_base_reset_datetime(previous.captured_at) if isinstance(
        previous, UsageSnapshot
    ) else None
    observation_at = current_at or now_dt
    measured_keys = _measured_limit_metric_keys(observed)
    previous_measured_keys = _measured_limit_metric_keys(previous)
    for metric_key in USAGE_METRIC_KEYS:
        reset_key = USAGE_LIMIT_RESET_AT_KEY_BY_METRIC.get(metric_key, "")
        if not reset_key:
            continue
        if metric_key not in measured_keys:
            # Only a window this observation measured can have reset. A
            # deadline without the window's value may belong to anything
            # else on the page (a reset-credit expiry on weekly-only plans).
            continue
        baseline_raw = normalize_usage_value(baseline_map.get(metric_key, ""))
        new_raw = normalize_usage_value(observed_payload.get(reset_key, ""))
        if baseline_raw and new_raw and baseline_raw != new_raw:
            baseline_dt = _parse_base_reset_datetime(baseline_raw)
            new_dt = _parse_base_reset_datetime(new_raw)
            if (
                baseline_dt is not None
                and new_dt is not None
                and baseline_dt.timestamp() <= now_ts
                and (new_dt - baseline_dt).total_seconds()
                >= float(USAGE_LIMIT_RESET_MIN_FORWARD_JUMP_SECONDS)
            ):
                resets.append(
                    UsageLimitReset(
                        key=metric_key,
                        label=USAGE_METRIC_LABELS.get(metric_key, metric_key),
                        previous_reset_at=baseline_raw,
                        new_reset_at=new_raw,
                    )
                )
                continue
        if observed.reported_metric_keys and metric_key not in set(
            observed.reported_metric_keys
        ):
            continue
        previous_percent = _parse_usage_limit_remaining_percent(
            metric_key, prev_payload.get(metric_key, "")
        )
        current_percent = _parse_usage_limit_remaining_percent(
            metric_key, observed_payload.get(metric_key, "")
        )
        if (
            current_percent is None
            or current_percent < USAGE_LIMIT_RESET_COMPLETE_PERCENT
        ):
            continue

        scheduled_reset_raw = baseline_raw
        if not scheduled_reset_raw and metric_key in previous_measured_keys:
            scheduled_reset_raw = normalize_usage_value(prev_payload.get(reset_key, ""))
        scheduled_reset_at = _parse_base_reset_datetime(scheduled_reset_raw)
        # A real replenishment can precede an advertised deadline. Malformed
        # deadlines are not evidence that the provider reset the window.
        if (scheduled_reset_raw and scheduled_reset_at is None) or (
            new_raw and _parse_base_reset_datetime(new_raw) is None
        ):
            continue
        scheduled_reset_elapsed = bool(
            scheduled_reset_at is not None
            and scheduled_reset_at <= observation_at
        )
        rapid_full_replenishment = False
        if (
            previous_percent is not None
            and previous_percent < USAGE_LIMIT_RESET_COMPLETE_PERCENT
            and previous_at is not None
            and current_at is not None
        ):
            elapsed_seconds = (current_at - previous_at).total_seconds()
            rapid_full_replenishment = bool(
                0 < elapsed_seconds <= USAGE_LIMIT_RESET_MAX_INFERENCE_GAP_SECONDS
                and current_percent - previous_percent
                >= USAGE_LIMIT_RESET_MIN_PERCENTAGE_POINT_JUMP
            )
        if not (
            (not new_raw and scheduled_reset_elapsed)
            or rapid_full_replenishment
        ):
            continue
        resets.append(
            UsageLimitReset(
                key=metric_key,
                label=USAGE_METRIC_LABELS.get(metric_key, metric_key),
                previous_reset_at=scheduled_reset_raw,
                new_reset_at=new_raw,
                detected_by="usage_replenished",
            )
        )
    return resets


def _measured_limit_metric_keys(snapshot: UsageSnapshot | None) -> set[str]:
    """Limit windows ``snapshot`` measured, i.e. with a remaining percentage."""
    if not isinstance(snapshot, UsageSnapshot):
        return set()
    payload = snapshot.to_dict()
    return {
        metric_key
        for metric_key in USAGE_LIMIT_RESET_AT_KEY_BY_METRIC
        if _parse_usage_limit_remaining_percent(metric_key, payload.get(metric_key, ""))
        is not None
    }


def normalize_limit_reset_state(
    value: Any, *, previous: UsageSnapshot | None = None,
) -> dict[str, dict[str, Any]]:
    """Read the small, account-scoped observation state from older/newer files."""
    if not isinstance(value, dict):
        if not isinstance(previous, UsageSnapshot):
            return {}
        payload = previous.to_dict()
        value = {
            key: {
                "captured_at": previous.captured_at,
                "remaining_percent": _parse_usage_limit_remaining_percent(key, payload[key]),
            }
            for key in _measured_limit_metric_keys(previous)
        }
    result: dict[str, dict[str, Any]] = {}
    for key in USAGE_LIMIT_RESET_AT_KEY_BY_METRIC:
        raw = value.get(key)
        if not isinstance(raw, dict):
            continue
        captured_at = _parse_base_reset_datetime(raw.get("captured_at", ""))
        percent = raw.get("remaining_percent")
        if (
            captured_at is None
            or isinstance(percent, bool)
            or not isinstance(percent, (int, float))
            or not 0 <= percent <= 100
        ):
            continue
        item: dict[str, Any] = {
            "captured_at": captured_at.isoformat(),
            "remaining_percent": float(percent),
            "latched": raw.get("latched") is True,
            "low_samples": 1 if raw.get("low_samples") == 1 else 0,
        }
        pending = raw.get("pending")
        if isinstance(pending, dict):
            pending_at = _parse_base_reset_datetime(pending.get("captured_at", ""))
            prior = pending.get("previous_reset_at", "")
            if pending_at is not None and isinstance(prior, str) and (
                not prior or _parse_base_reset_datetime(prior) is not None
            ):
                item["pending"] = {
                    "captured_at": pending_at.isoformat(),
                    "previous_reset_at": prior,
                }
        result[key] = item
    return result


def observe_usage_limit_resets(
    baselines: dict[str, str],
    current: UsageSnapshot,
    *,
    reset_state: dict[str, dict[str, Any]],
    previous: UsageSnapshot | None = None,
    observed_snapshot: UsageSnapshot | None = None,
    now: datetime | None = None,
) -> list[UsageLimitReset]:
    """Confirm irregular replenishment and latch each observed reset once.

    A scheduled rollover is already a strong signal. A percentage-only reset
    needs a second fresh full reading; a single transient spike cannot alert.
    Only measured values advance this state, never values backfilled for UI.
    Two fresh depleted readings rearm it for a later independent reset.
    """
    observed = observed_snapshot if isinstance(observed_snapshot, UsageSnapshot) else current
    payload = observed.to_dict()
    observed_at = _parse_base_reset_datetime(observed.captured_at)
    observation_at = observed_at or now or datetime.now(timezone.utc)
    measured = _measured_limit_metric_keys(observed)
    candidates = compute_usage_limit_resets(
        baselines, current, previous=previous, observed_snapshot=observed, now=now
    )
    scheduled: dict[str, UsageLimitReset] = {}
    for item in candidates:
        prior_deadline = _parse_base_reset_datetime(item.previous_reset_at)
        if item.detected_by == "reset_at" or (
            not item.new_reset_at
            and prior_deadline is not None
            and prior_deadline <= observation_at
        ):
            scheduled[item.key] = item

    resets: list[UsageLimitReset] = []
    stale_keys: set[str] = set()
    for key, reset_key in USAGE_LIMIT_RESET_AT_KEY_BY_METRIC.items():
        state = reset_state.get(key, {})
        if key not in measured:
            state.pop("pending", None)
            state["low_samples"] = 0
            continue
        percent = _parse_usage_limit_remaining_percent(key, payload.get(key, ""))
        last_at = _parse_base_reset_datetime(state.get("captured_at", ""))
        # Replayed/out-of-order samples cannot confirm or rearm an alert, nor
        # move its deadline. Real collectors timestamp each successful scrape.
        if observed_at is not None and last_at is not None and observed_at <= last_at:
            stale_keys.add(key)
            continue
        gap = (observed_at - last_at).total_seconds() if observed_at and last_at else None
        recent = gap is not None and 0 < gap <= USAGE_LIMIT_RESET_MAX_INFERENCE_GAP_SECONDS
        full = percent is not None and percent >= USAGE_LIMIT_RESET_COMPLETE_PERCENT
        event = scheduled.get(key)
        if event is not None and not (
            state.get("latched") and event.detected_by == "usage_replenished"
        ):
            resets.append(event)
            state.update(latched=True, low_samples=0)
            state.pop("pending", None)
        elif observed_at is not None:
            old_reset = normalize_usage_value(baselines.get(key, ""))
            new_reset = normalize_usage_value(payload.get(reset_key, ""))
            valid_deadlines = all(
                not value or _parse_base_reset_datetime(value) is not None
                for value in (old_reset, new_reset)
            )
            pending = state.pop("pending", None)
            if state.get("latched"):
                if (
                    percent is not None
                    and percent <= 100 - USAGE_LIMIT_RESET_MIN_PERCENTAGE_POINT_JUMP
                ):
                    low_samples = (int(state.get("low_samples", 0)) if recent else 0) + 1
                    state["low_samples"] = low_samples
                    if low_samples >= 2:
                        state.update(latched=False, low_samples=0)
                else:
                    state["low_samples"] = 0
            elif full and valid_deadlines:
                pending_at = _parse_base_reset_datetime(
                    pending.get("captured_at", "") if isinstance(pending, dict) else ""
                )
                if (
                    pending_at is not None
                    and 0 < (observed_at - pending_at).total_seconds()
                    <= USAGE_LIMIT_RESET_MAX_INFERENCE_GAP_SECONDS
                ):
                    resets.append(UsageLimitReset(
                        key=key,
                        label=USAGE_METRIC_LABELS.get(key, key),
                        previous_reset_at=pending["previous_reset_at"],
                        new_reset_at=new_reset,
                        detected_by="usage_replenished",
                    ))
                    state.update(latched=True, low_samples=0)
                else:
                    before = state.get("remaining_percent")
                    if (
                        recent
                        and isinstance(before, (int, float))
                        and before < USAGE_LIMIT_RESET_COMPLETE_PERCENT
                        and percent - before >= USAGE_LIMIT_RESET_MIN_PERCENTAGE_POINT_JUMP
                    ):
                        state["pending"] = {
                            "captured_at": observed_at.isoformat(),
                            "previous_reset_at": old_reset,
                        }
        if observed_at is not None:
            state.update(captured_at=observed_at.isoformat(), remaining_percent=percent)
            reset_state[key] = state

    # Existing deadline lifecycle still owns absence/retirement semantics.
    saved_stale = {key: baselines.get(key) for key in stale_keys}
    advance_limit_reset_baselines(
        baselines, current, resets=resets, observed_snapshot=observed,
        previous_snapshot=previous,
    )
    for key, value in saved_stale.items():
        if value is None:
            baselines.pop(key, None)
        else:
            baselines[key] = value
    for key in list(reset_state):
        if (
            observed.reported_metric_keys
            and key not in observed.reported_metric_keys
            and key not in _measured_limit_metric_keys(previous)
        ):
            reset_state.pop(key, None)
    return resets


def advance_limit_reset_baselines(
    baselines: dict[str, str],
    snapshot: UsageSnapshot,
    resets: list[UsageLimitReset] | None = None,
    *,
    observed_snapshot: UsageSnapshot | None = None,
    previous_snapshot: UsageSnapshot | None = None,
) -> None:
    """Advance per-metric reset baselines in place after an observation.

    Shared by every provider that alerts on usage-limit resets so the
    baseline contract (only move forward, drop a stale deadline after a
    timestamp-less inferred reset) cannot drift between providers.

    A baseline is the deadline of a window the provider measured. It is set
    or advanced only from an observation carrying that window's value.
    Deadlines are read from ``observed_snapshot`` when given, so a value
    backfilled from an earlier snapshot cannot vouch for a deadline observed
    without a value. The baseline is dropped when the page reports its
    windows without this one and ``previous_snapshot`` (the last committed
    snapshot) had no value for it either, so a single partial page cannot
    erase the deadline a real reset is compared against.
    """
    if not isinstance(snapshot, UsageSnapshot) or not isinstance(baselines, dict):
        return
    source = observed_snapshot if isinstance(observed_snapshot, UsageSnapshot) else snapshot
    payload = source.to_dict()
    measured_keys = _measured_limit_metric_keys(source)
    previously_measured_keys = _measured_limit_metric_keys(previous_snapshot)
    reported_keys = set(source.reported_metric_keys)
    inferred_reset_keys_without_timestamp = {
        item.key
        for item in (resets or [])
        if isinstance(item, UsageLimitReset)
        and item.detected_by == "usage_replenished"
        and not normalize_usage_value(
            payload.get(
                USAGE_LIMIT_RESET_AT_KEY_BY_METRIC.get(item.key, ""),
                "",
            )
        )
    }
    for metric_key, reset_key in USAGE_LIMIT_RESET_AT_KEY_BY_METRIC.items():
        if metric_key not in measured_keys:
            if (
                reported_keys
                and metric_key not in reported_keys
                and metric_key not in previously_measured_keys
            ):
                # The page lists the windows it has and this one has been
                # gone since the last commit: no deadline is left to compare
                # a later window against.
                baselines.pop(metric_key, None)
            # Otherwise (a label without a value, or one page missing the
            # card) keep the known deadline until the window is measured.
            continue
        new_raw = normalize_usage_value(payload.get(reset_key, ""))
        if not new_raw:
            if metric_key in inferred_reset_keys_without_timestamp:
                # Drop the stale deadline so it cannot re-alert when the
                # provider later begins reporting a post-reset deadline.
                baselines.pop(metric_key, None)
            continue
        baseline_raw = normalize_usage_value(baselines.get(metric_key, ""))
        if not baseline_raw:
            baselines[metric_key] = new_raw
            continue
        baseline_dt = _parse_base_reset_datetime(baseline_raw)
        new_dt = _parse_base_reset_datetime(new_raw)
        if new_dt is None:
            continue
        if baseline_dt is None or new_dt > baseline_dt:
            baselines[metric_key] = new_raw
    return


def _parse_usage_limit_remaining_percent(metric_key: str, value: Any) -> float | None:
    normalized = _normalize_metric_candidate(metric_key, str(value or ""))
    match = re.fullmatch(r"(\d+(?:\.\d+)?)%", normalized)
    if match is None:
        return None
    try:
        percentage = float(match.group(1))
    except (TypeError, ValueError):
        return None
    if not 0.0 <= percentage <= 100.0:
        return None
    return percentage


class _UnavailableBrowserSession:
    def __init__(self, error: str = "browser_session_create_failed") -> None:
        self.__error = str(error or "browser_session_create_failed")

    def collect(self) -> BrowserOperationResult:
        return BrowserOperationResult(error=self.__error)

    def open_login(self) -> BrowserOperationResult:
        return BrowserOperationResult(error=self.__error)

    def poll_login(self) -> BrowserOperationResult:
        return BrowserOperationResult(error=self.__error)

    def close_session(self) -> None:
        return

    def request_cancel(self) -> bool:
        return True

    def shutdown(self) -> bool:
        return True

    def get_runtime_status(self) -> BrowserRuntimeStatus:
        return BrowserRuntimeStatus(BrowserState.FAILED, False, self.__error)


class CodexUsageMonitor:
    def __init__(
        self,
        config_dir: str | None = None,
        profile_dir: str | None = None,
        notification_sink=None,
        suppress_normal_tooltips: bool = False,
        local_usage_provider: Callable[[], LocalCodexUsageSnapshot | None] | None = None,
        browser_session_factory: Callable[
            [PlaywrightSessionConfig], CodexUsagePlaywrightSession
        ]
        | None = None,
        unrecoverable_timeout_handler: Callable[[], bool] | None = None,
        managed_profile_root: str | None = None,
    ) -> None:
        self.__lib = LibConnector()
        self.__root = None
        self.__event_queue = None
        self.__ui_thread_id: int | None = None
        self.__notification_sink = notification_sink if callable(notification_sink) else None
        self.__suppress_normal_tooltips = bool(suppress_normal_tooltips)
        self.__alert_label_provider: Callable[[], str] | None = None
        self.__limit_reset_sound_policy_provider: Callable[[], tuple[bool, bool]] | None = None
        self.__external_scheduler = False
        self.__local_usage_provider = local_usage_provider
        self.__browser_session_factory = browser_session_factory
        self.__browser_session_recovery_required = False
        self.__unrecoverable_timeout_handler = unrecoverable_timeout_handler

        self.__monitor_after_id = None
        self.__monitor_running = False
        self.__startup_warmup_running = False
        self.__worker_epoch = 0
        self.__active_tooltip = None
        self.__pending_change_tooltip_changes: dict[str, UsageChange] = {}
        self.__pending_limit_reset_events: dict[str, UsageLimitReset] = {}
        # Pending resets whose fanfare already played while the tooltip waits.
        self.__pending_limit_reset_sounded_keys: set[str] = set()
        self.__limit_reset_baselines: dict[str, str] = {}
        self.__limit_reset_state: dict[str, dict[str, Any]] = {}
        self.__limit_reset_lock = threading.RLock()
        self.__pending_change_tooltip_snapshot: UsageSnapshot | None = None
        self.__pending_change_tooltip_input_tick: int | None = None
        self.__pending_change_tooltip_after_id = None
        self.__pending_change_tooltip_poll_ms = 500
        self.__failure_count = 0
        self.__retry_failure_limit = 3
        self.__last_error_type = UsageErrorType.NONE
        self.__collect_inflight = False
        self.__collect_inflight_source = ""
        self.__collect_started_ts = 0.0
        self.__next_collect_due_ts = 0.0
        self.__manual_query_waiting_result = False
        self.__manual_query_state_lock = threading.Lock()
        self.__pending_login_after_id = None
        self.__pending_login_poll_until_ts = 0.0
        self.__pending_login_poll_interval_sec = 8.0
        self.__pending_login_poll_window_sec = 900.0
        self.__pending_login_poll_reason = ""
        self.__pending_login_error_count = 0
        self.__pending_login_error_max_retries = 6
        self.__pending_login_busy_retry_delay_sec = 15.0
        self.__pending_login_max_retry_delay_sec = 60.0
        self.__monitor_state = "idle"
        self.__session_state = "logged_out"
        self.__profile_name = ""
        self.__profile_name_verified = False
        self.__account_id = ""
        self.__auth_attention_required = False
        self.__auth_attention_reason = ""
        self.__auth_attention_source = ""
        self.__logout_in_progress = False
        self.__collect_cancel_event = threading.Event()
        self.__release_wait_timeout_sec = 50.0
        self.__release_poll_interval_sec = 0.1
        self.__last_login_notice_ts = 0.0
        self.__login_notice_cooldown_sec = 600.0
        self.__last_playwright_notice_ts = 0.0
        self.__playwright_notice_cooldown_sec = 1800.0
        self.__profile_in_use_detected = False
        # A background Cloudflare edge challenge with a usable cached snapshot
        # is retried on the environment backoff instead of pinning OUT.
        self.__edge_challenge_backoff = False
        # Consecutive environmental refusals (profile lock, edge challenge).
        # Kept apart from ``__failure_count`` so a long WAIT does not use up
        # the transient retry budget that decides ``retry_exhausted``.
        self.__environment_failure_streak = 0
        self.__collect_lock = threading.Lock()
        # The OpenAI Platform sign-in window holds the collect lock like a login.
        self.__api_credit_login_active = False
        self.__api_credit_login_thread: threading.Thread | None = None
        self.__api_credit_login_window_sec = 600.0
        self.__api_credit_login_poll_interval_sec = 3.0

        self.__settings_version = 1
        self.__enabled = True
        self.__interval_sec = 90.0
        self.__min_interval_sec = 10.0
        self.__tooltip_duration_ms = 7000
        self.__limit_reset_sound_enabled = True
        self.__limit_reset_sound_while_away = True
        self.__usage_url = CURRENT_CODEX_USAGE_URL
        self.__navigation_timeout_ms = 30000
        self.__login_timeout_sec = 180.0
        self.__korea_tz = timezone(timedelta(hours=9), name="KST")

        self.__last_snapshot = UsageSnapshot()
        self.__usage_history: list[dict[str, str]] = []
        self.__snapshot_backfill_allowed = True

        base_dir = self.__lib.os.getenv("APPDATA")
        if not base_dir:
            base_dir = self.__lib.os.getenv("LOCALAPPDATA")
        if not base_dir:
            base_dir = self.__lib.os.path.expanduser("~")
        local_base = self.__lib.os.getenv("LOCALAPPDATA") or base_dir

        normalized_config_dir = str(config_dir or "").strip()
        if normalized_config_dir:
            self.__config_dir = normalized_config_dir
        else:
            self.__config_dir = self.__lib.os.path.join(base_dir, "windows-supporter")
        self.__settings_path = self.__lib.os.path.join(
            self.__config_dir,
            "codex_usage_settings.json",
        )
        self.__state_path = self.__lib.os.path.join(
            self.__config_dir,
            "codex_usage_state.json",
        )
        self.__log_path = self.__lib.os.path.join(self.__config_dir, "codex_usage.log")
        self.__default_profile_dir = self.__lib.os.path.join(
            local_base,
            "windows-supporter",
            "chatgpt-profile",
        )
        normalized_managed_profile_root = str(managed_profile_root or "").strip()
        self.__managed_profile_root = (
            normalized_managed_profile_root
            if normalized_managed_profile_root
            else self.__lib.os.path.dirname(self.__default_profile_dir)
        )
        normalized_profile_dir = str(profile_dir or "").strip()
        if normalized_profile_dir:
            self.__profile_dir = normalized_profile_dir
        else:
            self.__profile_dir = self.__default_profile_dir

        self.__load_settings()
        self.__load_state()
        self.__refresh_session_state_from_profile()
        self.__browser_session = self.__create_browser_session()
        return

    def attach(self, root, event_queue=None, start_monitor: bool = True) -> None:
        self.__root = root
        self.__event_queue = event_queue
        self.__ui_thread_id = threading.get_ident()
        self.__external_scheduler = not bool(start_monitor)
        self.__refresh_session_state_from_profile()
        if bool(start_monitor):
            self.__restart_monitor()
            return
        self.__clear_monitor_schedule()
        return

    def shutdown(self) -> bool:
        supports_cancel = callable(
            getattr(self.__browser_session, "request_cancel", None)
        )
        cancelled = self.request_collect_cancel()
        # The cancel ends the sign-in wait at once. Let its last log line and state
        # write finish before a deleted profile's folder is renamed away.
        self.__join_api_credit_login(5.0)
        shutdown_succeeded = bool(cancelled)
        if bool(supports_cancel or not cancelled):
            shutdown_succeeded = self.__browser_session.shutdown() is True
        try:
            self.__worker_epoch = int(self.__worker_epoch) + 1
        except Exception:
            self.__worker_epoch = 1
        self.__hide_active_tooltip()
        self.__root = None
        self.__event_queue = None
        self.__ui_thread_id = None
        return bool(cancelled and shutdown_succeeded)

    def request_collect_cancel(self) -> bool:
        self.__request_collect_cancel()
        self.__pause_background_monitor()
        self.__cancel_pending_login_poll()
        request_cancel = getattr(self.__browser_session, "request_cancel", None)
        if callable(request_cancel):
            return bool(request_cancel())
        return self.__browser_session.shutdown() is True

    def set_notification_sink(self, notification_sink=None, suppress_normal_tooltips: bool = True) -> None:
        self.__notification_sink = notification_sink if callable(notification_sink) else None
        self.__suppress_normal_tooltips = bool(suppress_normal_tooltips)
        return

    def set_alert_label_provider(self, provider: Callable[[], str] | None) -> None:
        # The profile manager owns the label shown on the profile card; alerts
        # use the same label so the user can tell which profile was reset.
        self.__alert_label_provider = provider if callable(provider) else None
        return

    def __resolve_alert_label(self) -> str:
        provider = self.__alert_label_provider
        if provider is None:
            return ""
        try:
            return str(provider() or "").strip()
        except Exception:
            return ""

    def set_limit_reset_sound_policy_provider(
        self,
        provider: Callable[[], tuple[bool, bool]] | None,
    ) -> None:
        # The profile manager owns the reset-sound switches of the AI usage
        # settings tab; they are read when an alert fires, so a change applies
        # to every profile without restarting it.
        self.__limit_reset_sound_policy_provider = provider if callable(provider) else None
        return

    def __resolve_limit_reset_sound_policy(self) -> tuple[bool, bool]:
        provider = self.__limit_reset_sound_policy_provider
        if provider is not None:
            try:
                enabled, while_away = provider()
                return bool(enabled), bool(while_away)
            except Exception:
                pass
        return bool(self.__limit_reset_sound_enabled), bool(self.__limit_reset_sound_while_away)

    def __set_usage_url(self, value: str) -> tuple[bool, str | None]:
        previous = str(getattr(self, "_CodexUsageMonitor__usage_url", "") or "")
        candidate = canonicalize_codex_usage_url(value)
        if bool(self.__browser_session_recovery_required):
            self.__usage_url = candidate
            try:
                replacement = self.__create_browser_session()
            except Exception:
                self.__usage_url = previous
                self.__browser_session = _UnavailableBrowserSession()
                return False, "browser_session_create_failed"
            self.__browser_session = replacement
            self.__browser_session_recovery_required = False
            return True, None
        if previous and previous != candidate and hasattr(
            self, "_CodexUsageMonitor__browser_session"
        ):
            old_session = self.__browser_session
            try:
                shutdown_succeeded = old_session.shutdown() is True
            except Exception:
                shutdown_succeeded = False
            if not shutdown_succeeded:
                return False, "browser_session_shutdown_failed"
            self.__usage_url = candidate
            try:
                replacement = self.__create_browser_session()
            except Exception:
                self.__usage_url = previous
                try:
                    self.__browser_session = self.__create_browser_session()
                except Exception:
                    self.__browser_session = _UnavailableBrowserSession()
                    self.__browser_session_recovery_required = True
                return False, "browser_session_create_failed"
            self.__browser_session = replacement
            return True, None
        self.__usage_url = candidate
        return True, None

    def __create_browser_session(self) -> CodexUsagePlaywrightSession:
        config = PlaywrightSessionConfig(
            profile_dir=str(self.__profile_dir),
            usage_url=str(self.__usage_url),
            probe_script=USAGE_PAGE_PROBE_SCRIPT,
            navigation_timeout_ms=int(self.__navigation_timeout_ms),
            command_timeout_sec=max(45.0, float(self.__login_timeout_sec) + 15.0),
            login_url=build_codex_login_entry_url(str(self.__usage_url)),
            api_credit_url=API_CREDIT_BILLING_URL,
            api_credit_probe_script=API_CREDIT_PAGE_PROBE_SCRIPT,
        )
        factory = self.__browser_session_factory
        if factory is not None:
            return factory(config)
        return CodexUsagePlaywrightSession(
            config,
            log_sink=self.__log,
            unrecoverable_timeout_handler=self.__unrecoverable_timeout_handler,
        )

    def get_settings_snapshot(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.__enabled),
            "interval_sec": float(self.__interval_sec),
            "tooltip_duration_ms": int(self.__tooltip_duration_ms),
            "limit_reset_sound_enabled": bool(self.__limit_reset_sound_enabled),
            "limit_reset_sound_while_away": bool(self.__limit_reset_sound_while_away),
            "usage_url": str(self.__usage_url),
            "collection_mode": "playwright",
            "settings_path": str(self.__settings_path),
            "state_path": str(self.__state_path),
            "profile_dir": str(self.__profile_dir),
        }

    def update_settings(self, data: dict[str, Any]) -> tuple[bool, str | None]:
        if not isinstance(data, dict):
            return False, "invalid settings"
        enabled = bool(data.get("enabled", self.__enabled))
        usage_url = normalize_usage_value(data.get("usage_url", self.__usage_url))
        if not usage_url:
            usage_url = self.__usage_url
        try:
            interval_sec = float(data.get("interval_sec", self.__interval_sec))
        except Exception:
            return False, "interval"
        try:
            tooltip_ms = int(data.get("tooltip_duration_ms", self.__tooltip_duration_ms))
        except Exception:
            return False, "tooltip"
        min_interval = float(getattr(self, "_CodexUsageMonitor__min_interval_sec", 10.0) or 10.0)
        if interval_sec < min_interval:
            interval_sec = min_interval
        if tooltip_ms < 1200:
            tooltip_ms = 1200
        url_updated, url_error = self.__set_usage_url(usage_url)
        if not url_updated:
            return False, url_error
        self.__enabled = enabled
        self.__interval_sec = float(interval_sec)
        self.__tooltip_duration_ms = int(tooltip_ms)
        self.__limit_reset_sound_enabled = bool(
            data.get("limit_reset_sound_enabled", self.__limit_reset_sound_enabled)
        )
        self.__limit_reset_sound_while_away = bool(
            data.get("limit_reset_sound_while_away", self.__limit_reset_sound_while_away)
        )
        self.__refresh_session_state_from_profile()
        self.__save_settings()
        if bool(self.__external_scheduler):
            self.__clear_monitor_schedule()
        else:
            self.__restart_monitor()
        return True, None

    def release_profile_session(self) -> tuple[bool, str]:
        acquired = False
        terminal_session = self.__browser_session
        self.__logout_in_progress = True
        self.__set_monitor_state("cancelling")
        self.request_collect_cancel()
        self.__pause_background_monitor()
        self.__cancel_pending_login_poll()
        try:
            self.__worker_epoch = int(self.__worker_epoch) + 1
        except Exception:
            self.__worker_epoch = 1
        wait_timeout = float(self.__release_wait_timeout_sec)
        if wait_timeout < 0.2:
            wait_timeout = 0.2
        poll_interval = float(self.__release_poll_interval_sec)
        if poll_interval <= 0.0:
            poll_interval = 0.05
        start_ts = 0.0
        try:
            start_ts = float(self.__lib.time.monotonic())
        except Exception:
            start_ts = 0.0

        while True:
            acquired = self.__acquire_collect_lock_non_blocking()
            if acquired:
                break
            now = 0.0
            try:
                now = float(self.__lib.time.monotonic())
            except Exception:
                now = start_ts + wait_timeout + 1.0
            if (now - start_ts) >= wait_timeout:
                self.__set_monitor_state("idle")
                self.__logout_in_progress = False
                self.__clear_collect_cancel()
                return (
                    False,
                    "진행 중인 조회를 중단하지 못했습니다. 잠시 후 다시 시도해 주세요.",
                )
            try:
                self.__lib.time.sleep(poll_interval)
            except Exception:
                pass

        try:
            if terminal_session.shutdown() is not True:
                return (
                    False,
                    "브라우저 세션을 종료하지 못했습니다. 잠시 후 다시 시도해 주세요.",
                )
            try:
                replacement_session = self.__create_browser_session()
            except Exception as exc:
                self.__browser_session_recovery_required = True
                self.__log_exception("recreate browser session after release failed", exc)
                return (
                    False,
                    "브라우저 세션을 다시 준비하지 못했습니다. 잠시 후 다시 시도해 주세요.",
                )
            ok, message = self.__clear_profile_directory()
            if not ok:
                self.__browser_session = replacement_session
                self.__browser_session_recovery_required = False
                return False, message
            self.__browser_session = replacement_session
            self.__browser_session_recovery_required = False
            self.__last_snapshot = UsageSnapshot()
            self.__usage_history = []
            # Reset deadlines belong to the released account's windows; the
            # next login may bind another account.
            self.__limit_reset_baselines = {}
            self.__limit_reset_state = {}
            self.__snapshot_backfill_allowed = False
            self.__set_session_state("logged_out")
            self.__profile_name = ""
            self.__profile_name_verified = False
            self.__account_id = ""
            self.__clear_auth_attention()
            self.__save_state()
            self.__failure_count = 0
            self.__edge_challenge_backoff = False
            # A logged-out profile is never re-probed, so a WAIT left from
            # before the logout would never clear.
            self.__profile_in_use_detected = False
            self.__environment_failure_streak = 0
            self.__manual_query_waiting_result = False
            self.__pause_background_monitor()
            return (
                True,
                message or "로그아웃되었습니다. 다시 사용하려면 로그인 후 조회해 주세요.",
            )
        except Exception as exc:
            self.__log_exception("release profile session failed", exc)
            return False, "로그아웃 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요."
        finally:
            if acquired:
                try:
                    self.__collect_lock.release()
                except Exception:
                    pass
            self.__logout_in_progress = False
            self.__set_monitor_state("idle")
            self.__clear_collect_cancel()

    def __clear_profile_directory(self) -> tuple[bool, str]:
        profile_dir = str(self.__profile_dir or "").strip()
        if not profile_dir:
            return False, "로그인 세션 경로를 확인하지 못했습니다."
        if not self.__is_managed_profile_directory(profile_dir):
            self.__log(f"profile directory delete rejected path={profile_dir!r}")
            return False, "앱이 관리하는 로그인 세션 경로만 삭제할 수 있습니다."
        try:
            if not self.__lib.os.path.isdir(profile_dir):
                return True, "이미 로그아웃된 상태입니다."
        except Exception:
            return False, "로그인 세션 경로 확인 중 오류가 발생했습니다."
        try:
            shutil.rmtree(profile_dir)
            return True, "로그아웃되었습니다."
        except Exception as exc:
            self.__log_exception("profile directory delete failed", exc)

        stamp = "0"
        try:
            stamp = str(int(float(self.__lib.time.time())))
        except Exception:
            stamp = "0"
        moved_path = f"{profile_dir}.released-{stamp}"
        try:
            if self.__lib.os.path.exists(moved_path):
                shutil.rmtree(moved_path, ignore_errors=True)
        except Exception:
            pass
        try:
            self.__lib.os.replace(profile_dir, moved_path)
            try:
                shutil.rmtree(moved_path, ignore_errors=True)
            except Exception:
                pass
            return True, "로그아웃되었습니다."
        except Exception as exc:
            self.__log_exception("profile directory rename failed", exc)
            return (
                False,
                "로그인 세션 폴더가 사용 중입니다. 관련 창을 닫고 다시 시도해 주세요.",
            )

    def __is_managed_profile_directory(self, profile_dir: str) -> bool:
        target = self.__normalize_local_path(profile_dir)
        default = self.__normalize_local_path(getattr(self, "_CodexUsageMonitor__default_profile_dir", ""))
        if not target or not default:
            return False
        try:
            leaf = self.__lib.os.path.basename(target)
            parent_dir = self.__lib.os.path.dirname(target)
            managed_parent = self.__normalize_local_path(
                getattr(self, "_CodexUsageMonitor__managed_profile_root", "")
            )
            if not managed_parent:
                managed_parent = self.__normalize_local_path(
                    self.__lib.os.path.dirname(default)
                )
            relative = self.__lib.os.path.relpath(target, managed_parent)
            relative_parts = [
                part.lower()
                for part in relative.replace("\\", "/").split("/")
                if part
            ]
            if (
                len(relative_parts) == 3
                and relative_parts[0] == "ai-profiles"
                and re.fullmatch(r"profile_[0-9a-f]{32}", relative_parts[1])
                and relative_parts[2] == "codex"
            ):
                return _is_non_reparse_descendant(target, managed_parent)
            parent = self.__lib.os.path.basename(parent_dir)
            allowed_leafs = {
                "chatgpt-profile",
                "chatgpt-profile-account-1",
                "chatgpt-profile-account-2",
            }
            if leaf.lower() not in allowed_leafs:
                return False
            if self.__normalize_local_path(parent_dir) != managed_parent:
                return False
            if parent.lower() != "windows-supporter":
                return False
        except Exception:
            return False
        return _is_non_reparse_descendant(target, managed_parent)

    def __normalize_local_path(self, value: str) -> str:
        raw = str(value or "").strip()
        if not raw:
            return ""
        try:
            raw = self.__lib.os.path.abspath(raw)
        except Exception:
            pass
        try:
            raw = self.__lib.os.path.normpath(raw)
        except Exception:
            pass
        try:
            raw = self.__lib.os.path.normcase(raw)
        except Exception:
            raw = raw.lower()
        return raw.rstrip("\\/")

    def __set_monitor_state(self, state: str) -> None:
        normalized = normalize_usage_value(state).lower()
        if normalized not in {"idle", "running", "cancelling"}:
            normalized = "idle"
        self.__monitor_state = normalized
        return

    def __set_session_state(self, state: str) -> None:
        normalized = normalize_usage_value(state).lower()
        if normalized not in {"logged_in", "logged_out"}:
            normalized = "logged_out"
        self.__session_state = normalized
        return

    def __set_profile_name(self, value: Any, *, verified: bool = False) -> None:
        self.__profile_name = sanitize_profile_name(value, verified=verified)
        self.__profile_name_verified = bool(verified and self.__profile_name)
        return

    def __probe_identity_matches_bound_account(self, incoming_account_id: Any) -> bool:
        # Account identity, not the display name, owns cross-account rejection.
        # The display name can change at any time on the provider side and must
        # be adopted from a fresh scrape of the same bound session.
        incoming = normalize_usage_value(incoming_account_id)
        existing = normalize_usage_value(self.__account_id)
        if not incoming or not existing:
            return True
        return incoming == existing

    def __bind_probe_identity(self, *, account_id: Any, profile_name: Any) -> None:
        normalized_account = normalize_usage_value(account_id)
        if normalized_account:
            self.__account_id = normalized_account
        # The current probe emits names only from the identity-bound profile API
        # or its explicit session fallback; it no longer reads names from the DOM.
        sanitized_name = sanitize_profile_name(profile_name, verified=True)
        if sanitized_name:
            self.__profile_name = sanitized_name
            self.__profile_name_verified = True
        return

    def __set_auth_attention(self, reason: str, source: str = "") -> None:
        self.__auth_attention_required = True
        self.__auth_attention_reason = normalize_usage_value(reason).lower() or "unknown"
        self.__auth_attention_source = normalize_usage_value(source).lower()
        return

    def __clear_auth_attention(self) -> None:
        self.__auth_attention_required = False
        self.__auth_attention_reason = ""
        self.__auth_attention_source = ""
        return

    def __is_deferred_background_auth_source(self, source: str) -> bool:
        return normalize_usage_value(source).lower() in {
            "auto_monitor",
            "monitor_tick",
        }

    def __should_defer_background_auth_error(self, error: str, source: str) -> bool:
        reason = normalize_usage_value(error).lower()
        if reason not in {"login_required", "cloudflare_challenge"}:
            return False
        if not self.__is_deferred_background_auth_source(source):
            return False
        try:
            return bool(self.__last_snapshot.has_any_metric())
        except Exception:
            return False

    def __is_logged_in_session(self) -> bool:
        return str(self.__session_state) == "logged_in"

    def __has_profile_session(self) -> bool:
        profile_dir = str(self.__profile_dir or "").strip()
        if not profile_dir:
            return False
        try:
            if not self.__lib.os.path.isdir(profile_dir):
                return False
        except Exception:
            return False
        try:
            return bool(self.__lib.os.listdir(profile_dir))
        except Exception:
            return False

    def __refresh_session_state_from_profile(self) -> None:
        if not self.__has_profile_session():
            self.__set_session_state("logged_out")
        return

    def __should_run_background_collection(self) -> bool:
        # A refused profile lock (``profile_in_use``) is not a reason to stop
        # background collection: the lock is transient on Windows, so the
        # profile keeps being re-probed on a backoff instead of waiting for a
        # restart (see ``__environment_retry_after_sec``).
        return bool(
            self.__enabled
            and self.__is_logged_in_session()
            and not bool(self.__auth_attention_required)
            and not bool(self.__logout_in_progress)
            and not self.__is_collect_cancel_requested()
        )

    def __get_background_collect_block_reason(self) -> str:
        if not bool(self.__enabled):
            return "disabled"
        if bool(self.__logout_in_progress):
            return "logout_in_progress"
        if not self.__is_logged_in_session():
            return "logged_out"
        if bool(self.__auth_attention_required):
            reason = normalize_usage_value(self.__auth_attention_reason).lower()
            return reason or "auth_attention_required"
        return ""

    def __environment_retry_after_sec(self) -> float:
        """Backoff before re-probing after an environmental refusal.

        Used for a refused Chrome profile lock and for a background Cloudflare
        edge challenge: neither is an account problem, so the profile keeps
        being probed, starting at 30 s (or the collect interval if longer)
        and doubling per consecutive failure up to 15 minutes.
        """

        base = max(30.0, float(self.__interval_sec))
        exponent = max(0, min(int(self.__environment_failure_streak) - 1, 5))
        # Never probe a refused profile more often than a healthy one.
        return float(min(base * (2**exponent), max(15 * 60, base)))

    def __request_collect_cancel(self) -> None:
        try:
            self.__collect_cancel_event.set()
        except Exception:
            pass
        return

    def __clear_collect_cancel(self) -> None:
        try:
            self.__collect_cancel_event.clear()
        except Exception:
            pass
        return

    def __is_collect_cancel_requested(self) -> bool:
        if bool(self.__logout_in_progress):
            return True
        try:
            return bool(self.__collect_cancel_event.is_set())
        except Exception:
            return False

    def __acquire_collect_lock_non_blocking(self) -> bool:
        try:
            return bool(self.__collect_lock.acquire(blocking=False))
        except TypeError:
            try:
                return bool(self.__collect_lock.acquire(False))
            except Exception:
                return False
        except Exception:
            return False

    def __pause_background_monitor(self) -> None:
        root = self.__root
        after_id = self.__monitor_after_id
        self.__monitor_after_id = None
        self.__next_collect_due_ts = 0.0
        self.__monitor_running = False
        self.__startup_warmup_running = False
        self.__set_monitor_state("idle")
        if root is not None and after_id is not None:
            self.__post_tk_cleanup(
                lambda root=root, after_id=after_id: root.after_cancel(after_id)
            )
        return

    def __clear_monitor_schedule(self) -> None:
        root = self.__root
        after_id = self.__monitor_after_id
        self.__monitor_after_id = None
        self.__next_collect_due_ts = 0.0
        if root is not None and after_id is not None:
            self.__post_tk_cleanup(
                lambda root=root, after_id=after_id: root.after_cancel(after_id)
            )
        return

    def __pause_monitor_countdown_for_manual_query(self) -> None:
        self.__clear_monitor_schedule()
        return

    def __reset_monitor_countdown_after_manual_query(self) -> None:
        self.__clear_monitor_schedule()
        if bool(self.__external_scheduler):
            return
        if not self.__should_run_background_collection():
            return
        if bool(self.__monitor_running or self.__startup_warmup_running):
            return
        self.__schedule_monitor_tick(initial_delay_sec=self.__interval_sec)
        return

    def __resume_background_monitor_if_needed(self) -> None:
        if bool(self.__external_scheduler):
            return
        if not self.__should_run_background_collection():
            return
        if self.__monitor_after_id is not None:
            return
        if bool(self.__monitor_running or self.__startup_warmup_running):
            return
        self.__schedule_monitor_tick(initial_delay_sec=self.__interval_sec)
        return

    def get_last_snapshot(self) -> UsageSnapshot:
        return UsageSnapshot.from_dict(self.__last_snapshot.to_dict())

    def get_runtime_status(self) -> dict[str, Any]:
        now = 0.0
        try:
            now = float(self.__lib.time.monotonic())
        except Exception:
            now = 0.0
        pending_login_active = bool(
            self.__pending_login_after_id is not None
            or (
                float(self.__pending_login_poll_until_ts or 0.0) > 0.0
                and float(self.__pending_login_poll_until_ts or 0.0) > now
            )
        )
        pending_login_remaining: float | None = None
        if pending_login_active:
            until_ts = float(self.__pending_login_poll_until_ts or 0.0)
            if until_ts > 0.0:
                pending_login_remaining = max(0.0, until_ts - now)
        browser_runtime = self.__browser_session.get_runtime_status()
        browser_state = str(browser_runtime.state)
        login_window_open = bool(browser_runtime.login_window_open)
        if browser_state == "profile_in_use":
            self.__profile_in_use_detected = True
        remain: float | None = None
        if (
            self.__should_run_background_collection()
            and not self.__profile_in_use_detected
            and not self.__collect_inflight
        ):
            due = float(self.__next_collect_due_ts or 0.0)
            if due > 0.0:
                remain = max(0.0, due - now)
        monitor_state = str(self.__monitor_state or "idle")
        if self.__logout_in_progress:
            monitor_state = "cancelling"
        elif self.__collect_inflight:
            monitor_state = "running"
        elif self.__profile_in_use_detected:
            monitor_state = "paused_profile_in_use"
        elif self.__auth_attention_required:
            monitor_state = "paused_auth_required"
        has_usable_cache = bool(self.__last_snapshot.has_any_metric())
        effective_error_type = self.__last_error_type
        if self.__profile_in_use_detected:
            effective_error_type = UsageErrorType.PROFILE_IN_USE
        elif self.__auth_attention_required or self.__session_state == "logged_out":
            effective_error_type = UsageErrorType.AUTH
        provider_status = project_usage_provider_status(
            has_usable_cache=has_usable_cache,
            error_type=effective_error_type,
            failure_count=self.__failure_count,
            retry_limit=self.__retry_failure_limit,
            collect_inflight=self.__collect_inflight,
        )
        freshness = (
            "stale"
            if has_usable_cache and provider_status != "ready"
            else "fresh"
            if has_usable_cache and provider_status == "ready"
            else "unavailable"
        )
        can_login = bool(
            (
                self.__session_state == "logged_out"
                or self.__auth_attention_required
            )
            and not self.__logout_in_progress
            and not self.__collect_inflight
            and not login_window_open
        )
        can_logout = bool(
            (
                self.__session_state == "logged_in"
                or self.__collect_inflight
                or login_window_open
            )
            and not self.__logout_in_progress
        )
        can_login_api_credit = bool(
            self.__enabled
            and not self.__logout_in_progress
            and not self.__collect_inflight
            and not self.__profile_in_use_detected
            and not login_window_open
            and not pending_login_active
        )
        return {
            "enabled": bool(self.__enabled),
            "collect_inflight": bool(self.__collect_inflight),
            "collect_source": str(self.__collect_inflight_source or ""),
            "collection_mode": "playwright",
            "monitor_running": bool(self.__monitor_running),
            "startup_warmup_running": bool(self.__startup_warmup_running),
            "next_collect_in_sec": remain,
            "next_collect_estimated": False,
            "failure_count": int(self.__failure_count),
            "retry_failure_limit": int(self.__retry_failure_limit),
            "retry_exhausted": bool(
                self.__last_error_type
                not in {
                    UsageErrorType.NONE,
                    UsageErrorType.AUTH,
                    UsageErrorType.PROFILE_IN_USE,
                    UsageErrorType.DOM_DRIFT,
                    UsageErrorType.UNSUPPORTED_CONTRACT,
                }
                and self.__failure_count >= self.__retry_failure_limit
                and not has_usable_cache
            ),
            "retry_after_sec": (
                float(min(self.__interval_sec * (2 ** max(0, min(self.__failure_count - 1, 4))), 15 * 60))
                if provider_status == "retrying"
                else self.__environment_retry_after_sec()
                if monitor_state == "paused_profile_in_use"
                or bool(self.__edge_challenge_backoff)
                else None
            ),
            "provider_status": provider_status,
            "last_error_type": self.__last_error_type.value,
            "freshness": freshness,
            "last_snapshot_is_stale": freshness == "stale",
            "session_state": str(self.__session_state or "logged_out"),
            "profile_name": str(self.__profile_name or ""),
            "profile_session_present": bool(self.__has_profile_session()),
            "monitor_state": monitor_state,
            "browser_state": browser_state,
            "login_window_open": login_window_open,
            "browser_last_error": str(browser_runtime.last_error or ""),
            "browser_retry_attempt": max(
                0, int(getattr(browser_runtime, "retry_attempt", 0) or 0)
            ),
            "browser_retry_max": max(
                0, int(getattr(browser_runtime, "retry_max", 0) or 0)
            ),
            "auth_attention_required": bool(self.__auth_attention_required),
            "auth_attention_reason": str(self.__auth_attention_reason or ""),
            "auth_attention_source": str(self.__auth_attention_source or ""),
            "logout_in_progress": bool(self.__logout_in_progress),
            "pending_login_poll_active": pending_login_active,
            "pending_login_poll_reason": str(self.__pending_login_poll_reason or ""),
            "pending_login_poll_remaining_sec": pending_login_remaining,
            "pending_login_error_count": max(0, int(self.__pending_login_error_count)),
            "pending_login_error_max_retries": max(
                0, int(self.__pending_login_error_max_retries)
            ),
            "profile_in_use": bool(self.__profile_in_use_detected),
            "auto_monitoring_active": bool(self.__should_run_background_collection()),
            "can_login": can_login,
            "can_logout": can_logout,
            "api_credit_login_active": bool(self.__api_credit_login_active),
            "can_login_api_credit": can_login_api_credit,
            "usage_history": self.__get_usage_history_snapshot(),
        }
    def format_captured_at_for_display(self, value: str) -> str:
        return self.__format_timestamp_display(str(value or ""))

    def format_reset_at_for_display(self, value: str, key: str = "") -> str:
        return self.__format_reset_at_display(str(value or ""), key=key)

    def show_current_status(self, force_refresh: bool = True, source: str = "manual_query") -> None:
        root = self.__root
        if root is None:
            return
        worker_epoch = int(self.__worker_epoch)
        source_key = normalize_usage_value(source).lower()
        if source_key not in {"manual_query", "manual_login", "auto_monitor"}:
            source_key = "manual_query"
        if source_key == "manual_login":
            self.__cancel_pending_login_poll()
        is_manual_surface = source_key in {"manual_query", "manual_login"}
        if source_key == "auto_monitor" and bool(force_refresh):
            block_reason = self.__get_background_collect_block_reason()
            if block_reason:
                self.__set_monitor_state("idle")
                self.__log(
                    f"collect skip source=auto_monitor reason={block_reason}"
                )
                return

        def worker() -> None:
            snapshot = None if bool(force_refresh) else self.get_last_snapshot()
            error = None

            def post_terminal(callback) -> None:
                if not bool(is_manual_surface):
                    return
                if bool(force_refresh):
                    self.__ui_post_coalesced(
                        self.__reset_monitor_countdown_after_manual_query,
                        callback,
                    )
                    return
                self.__ui_post(callback)

            try:
                if bool(self.__logout_in_progress):
                    post_terminal(
                        lambda: self.__show_tooltip(
                            "로그아웃 진행 중입니다. 완료 후 다시 시도해 주세요."
                        )
                    )
                    return
                if bool(force_refresh):
                    on_acquired = None
                    if source_key == "manual_login":
                        on_acquired = self.__show_manual_login_started_tooltip
                    elif source_key == "manual_query":
                        on_acquired = self.__show_manual_collect_started_tooltip
                    refreshed, error = self.__collect_snapshot_guarded(
                        source=source_key,
                        on_acquired=on_acquired,
                    )
                    if source_key == "auto_monitor" and error not in {
                        "collect_busy",
                        "collect_cancelled",
                        "profile_in_use",
                    }:
                        # A scheduled re-probe of a lock-paused profile reached
                        # the browser without a refused profile lock, so the
                        # pause no longer describes the profile.
                        self.__profile_in_use_detected = False
                    if error == "collect_busy":
                        if bool(self.__profile_in_use_detected):
                            latest = self.get_last_snapshot()
                            if latest is not None and latest.has_any_metric():
                                post_terminal(
                                    lambda: self.__show_snapshot_tooltip(
                                        latest,
                                        title="Codex 최근 사용량 (자동 조회 일시중지)",
                                    )
                                )
                            else:
                                post_terminal(
                                    lambda: self.__show_tooltip(
                                        "다른 Chrome 세션에서 프로필을 사용 중이라 자동 조회를 잠시 건너뜁니다."
                                    )
                                )
                            return
                        if source_key == "manual_login":
                            post_terminal(self.__show_busy_login_tooltip)
                        else:
                            self.__set_manual_query_pending_result()
                            post_terminal(self.__show_busy_collect_tooltip)
                        return
                    if error == "collect_cancelled":
                        post_terminal(lambda: self.__show_tooltip("조회가 취소되었습니다."))
                        return
                    self.__consume_manual_query_pending_result()
                    if (
                        error is not None
                        # A refused profile lock has its own backoff streak.
                        and error != "profile_in_use"
                        and bool(
                            source_key == "auto_monitor" and self.__external_scheduler
                        )
                    ):
                        self.__failure_count = min(self.__failure_count + 1, 8)
                    if error is not None:
                        self.__handle_collect_error(error, source=source_key)
                    if refreshed is not None:
                        if not self.__is_worker_epoch_current(worker_epoch):
                            return
                        self.__set_session_state("logged_in")
                        self.__clear_auth_attention()
                        previous = self.__previous_snapshot_for_backfill(
                            allow_previous_backfill=source_key != "manual_login"
                        )
                        merged = merge_snapshot_with_previous(refreshed, previous)
                        if self.__should_reset_usage_history_for_commit(
                            allow_previous_backfill=source_key != "manual_login"
                        ):
                            self.__usage_history = []
                        self.__commit_merged_snapshot(
                            merged,
                            previous=previous,
                            observed_snapshot=refreshed,
                        )
                        # The committed copy also holds a balance kept across sign-in.
                        snapshot = self.get_last_snapshot()
                        self.__profile_in_use_detected = False
                        self.__edge_challenge_backoff = False
                        self.__environment_failure_streak = 0
                        self.__failure_count = 0
                        self.__last_error_type = UsageErrorType.NONE
                        self.__resume_background_monitor_if_needed()
                if error == "profile_in_use":
                    latest = self.get_last_snapshot()
                    if latest is not None and latest.has_any_metric():
                        post_terminal(
                            lambda: self.__show_snapshot_tooltip(
                                latest,
                                title="Codex 최근 사용량 (자동 조회 일시중지)",
                            )
                        )
                        return
                    post_terminal(
                        lambda: self.__show_tooltip(
                            "다른 Chrome 세션에서 프로필을 사용 중이라 자동 조회를 잠시 건너뜁니다."
                        )
                    )
                    return
                if snapshot is not None and snapshot.has_any_metric():
                    post_terminal(
                        lambda: self.__show_snapshot_tooltip(
                            snapshot,
                            title="Codex 현재 사용량",
                        )
                    )
                    return
                msg = (
                    "사용량 정보를 가져오지 못했습니다. 잠시 후 다시 시도해 주세요."
                    if error is None
                    else f"사용량 조회 실패: {self.__describe_collect_error_for_user(error)}"
                )
                post_terminal(lambda: self.__show_tooltip(msg))
            except Exception as exc:
                self.__log_exception("manual status query failed", exc)
                post_terminal(
                    lambda: self.__show_tooltip(
                        "사용량 조회 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요."
                    )
                )
            return

        if bool(self.__external_scheduler):
            worker()
            return
        try:
            threading.Thread(target=worker, daemon=True).start()
        except Exception as exc:
            self.__log_exception("manual status worker start failed", exc)
            self.__ui_post(
                lambda: self.__show_tooltip(
                    "사용량 조회 작업을 시작하지 못했습니다. 잠시 후 다시 시도해 주세요."
                )
            )
        return

    def login_api_credit(self) -> bool:
        """Open the OpenAI Platform sign-in window to read the API credit balance.

        Returns False when the request cannot start now. The window closes itself
        once the balance is visible; progress is reported through tooltips.
        """
        if (
            self.__root is None
            or self.__is_collect_cancel_requested()
            or self.__is_pending_login_poll_active()
        ):
            return False
        worker_epoch = int(self.__worker_epoch)
        try:
            thread = threading.Thread(
                target=self.__api_credit_login_worker,
                args=(worker_epoch,),
                daemon=True,
                name="codex-api-credit-login",
            )
            self.__api_credit_login_thread = thread
            thread.start()
        except Exception as exc:
            self.__log_exception("api credit login thread start failed", exc)
            return False
        return True

    def __is_pending_login_poll_active(self) -> bool:
        """The ChatGPT sign-in window may be open and being polled for its own result."""
        if self.__pending_login_after_id is not None:
            return True
        until_ts = float(self.__pending_login_poll_until_ts or 0.0)
        return until_ts > 0.0 and until_ts > float(self.__lib.time.monotonic())

    def __join_api_credit_login(self, timeout_sec: float) -> None:
        thread = self.__api_credit_login_thread
        if thread is None or thread is threading.current_thread():
            return
        try:
            thread.join(timeout_sec)
        except (AttributeError, RuntimeError):
            return
        return

    def __api_credit_login_worker(self, worker_epoch: int) -> None:
        if not self.__acquire_collect_lock_non_blocking():
            self.__log("api credit login skip reason=busy")
            self.__ui_post(
                lambda: self.__show_tooltip(
                    "조회가 진행 중입니다. 끝난 뒤 API 크레딧 연결을 다시 시도해 주세요."
                )
            )
            return
        outcome: tuple[str, ApiCreditReading | None] = ("failed", None)
        try:
            self.__collect_inflight = True
            self.__collect_inflight_source = "api_credit_login"
            self.__api_credit_login_active = True
            self.__set_monitor_state("running")
            self.__log("api credit login start")
            self.__ui_post(
                lambda: self.__show_tooltip(
                    "OpenAI Platform 로그인 창을 엽니다. 로그인하면 잔액을 확인한 뒤 창이 자동으로 닫힙니다."
                )
            )
            outcome = self.__run_api_credit_login(worker_epoch)
        except Exception as exc:
            self.__log_exception("api credit login failed", exc)
        finally:
            self.__api_credit_login_active = False
            self.__collect_inflight = False
            self.__collect_inflight_source = ""
            if not bool(self.__logout_in_progress):
                self.__set_monitor_state("idle")
            try:
                self.__collect_lock.release()
            except Exception:
                pass
        self.__report_api_credit_login(outcome, worker_epoch)
        return

    def __run_api_credit_login(
        self,
        worker_epoch: int,
    ) -> tuple[str, ApiCreditReading | None]:
        session = self.__browser_session
        interval = max(0.5, float(self.__api_credit_login_poll_interval_sec))
        deadline = float(self.__lib.time.monotonic()) + float(
            self.__api_credit_login_window_sec
        )
        result = session.open_api_credit_login()
        while True:
            error = normalize_usage_value(result.error).lower()
            probe = result.probe if isinstance(result.probe, dict) else {}
            reading = reading_from_payload(probe.get("apiCredit"))
            if self.__is_collect_cancel_requested():
                return "cancelled", None
            if not error and reading is not None:
                if reading.status is ApiCreditStatus.OK:
                    return "connected", reading
                if reading.reason == API_CREDIT_UNREADABLE_REASON:
                    return "unreadable", reading
            if error == "profile_in_use":
                return "profile_in_use", None
            if error == "login_window_closed":
                return "window_closed", None
            if error and error != "login_required":
                self.__close_api_credit_login_window()
                return "failed", None
            if not self.__is_worker_epoch_current(worker_epoch):
                self.__close_api_credit_login_window()
                return "cancelled", None
            if float(self.__lib.time.monotonic()) >= deadline:
                self.__close_api_credit_login_window()
                return "timeout", None
            if self.__collect_cancel_event.wait(interval):
                return "cancelled", None
            result = session.poll_api_credit_login()

    def __close_api_credit_login_window(self) -> None:
        try:
            self.__browser_session.close_session()
        except Exception as exc:
            self.__log_exception("api credit login window close failed", exc)
        return

    def __report_api_credit_login(
        self,
        outcome: tuple[str, ApiCreditReading | None],
        worker_epoch: int,
    ) -> None:
        kind, reading = outcome
        self.__log(f"api credit login end outcome={kind}")
        if self.__is_collect_cancel_requested() or not self.__is_worker_epoch_current(
            worker_epoch
        ):
            return
        message = ""
        if kind == "connected" and reading is not None:
            self.__commit_api_credit_reading(reading)
            message = f"API 크레딧 잔액을 확인했습니다: {reading.balance}"
        elif kind == "unreadable" and reading is not None:
            self.__commit_api_credit_reading(reading)
            message = "로그인은 되었지만 결제 개요 화면에서 API 크레딧 잔액을 찾지 못했습니다."
        elif kind == "window_closed":
            message = "로그인 창이 닫혀 API 크레딧 연결을 마치지 못했습니다."
        elif kind == "timeout":
            message = "API 크레딧 로그인 대기 시간이 지났습니다. 다시 연결해 주세요."
        elif kind == "profile_in_use":
            message = "다른 Chrome 세션에서 프로필을 사용 중이라 API 크레딧 연결 창을 열지 못했습니다."
        elif kind != "cancelled":
            message = "API 크레딧 연결 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요."
        if message:
            self.__ui_post(lambda text=message: self.__show_tooltip(text))
        return

    def __commit_api_credit_reading(self, reading: ApiCreditReading) -> None:
        captured_at = self.__now_iso()
        with self.__limit_reset_lock:
            self.__last_snapshot = _with_kept_api_credit(
                self.__last_snapshot.with_api_credit(reading, captured_at=captured_at),
                self.__last_snapshot,
            )
            self.__save_state()
        return

    def __attach_api_credit_reading(
        self,
        snapshot: UsageSnapshot,
        raw: Any,
        captured_at: str,
    ) -> UsageSnapshot:
        reading = reading_from_payload(raw)
        if reading is None:
            return snapshot
        reason = f" reason={reading.reason}" if reading.reason else ""
        self.__log(f"api credit read status={reading.status.value}{reason}")
        return snapshot.with_api_credit(reading, captured_at=captured_at)

    def handle_snapshot(
        self,
        snapshot: UsageSnapshot,
        allow_previous_backfill: bool | None = None,
    ) -> list[UsageChange]:
        prev = self.__previous_snapshot_for_backfill(
            allow_previous_backfill=allow_previous_backfill
        )
        merged = merge_snapshot_with_previous(snapshot, prev)
        if not merged.has_any_metric():
            return []
        if self.__should_reset_usage_history_for_commit(
            allow_previous_backfill=allow_previous_backfill
        ):
            self.__usage_history = []
        self.__cancel_pending_login_poll()
        self.__profile_in_use_detected = False
        self.__edge_challenge_backoff = False
        self.__environment_failure_streak = 0
        self.__failure_count = 0
        self.__last_error_type = UsageErrorType.NONE
        self.__set_session_state("logged_in")
        self.__clear_auth_attention()
        changes = compute_usage_changes(prev, merged)
        self.__commit_merged_snapshot(merged, previous=prev, observed_snapshot=snapshot)
        return changes

    def __previous_snapshot_for_backfill(
        self,
        allow_previous_backfill: bool | None = None,
    ) -> UsageSnapshot | None:
        if allow_previous_backfill is None:
            allowed = bool(self.__snapshot_backfill_allowed)
        else:
            allowed = bool(allow_previous_backfill) and bool(
                self.__snapshot_backfill_allowed
            )
        if not allowed:
            return None
        if self.__last_snapshot.has_any_metric():
            return self.__last_snapshot
        return None

    def __should_reset_usage_history_for_commit(
        self,
        allow_previous_backfill: bool | None = None,
    ) -> bool:
        if allow_previous_backfill is None:
            return not bool(self.__snapshot_backfill_allowed)
        return not (
            bool(allow_previous_backfill) and bool(self.__snapshot_backfill_allowed)
        )

    def __update_limit_reset_baselines(
        self,
        snapshot: UsageSnapshot,
        resets: list[UsageLimitReset] | None = None,
        observed_snapshot: UsageSnapshot | None = None,
        previous_snapshot: UsageSnapshot | None = None,
    ) -> None:
        advance_limit_reset_baselines(
            self.__limit_reset_baselines,
            snapshot,
            resets=resets,
            observed_snapshot=observed_snapshot,
            previous_snapshot=previous_snapshot,
        )
        return

    def __commit_merged_snapshot(
        self,
        snapshot: UsageSnapshot,
        *,
        previous: UsageSnapshot | None,
        observed_snapshot: UsageSnapshot,
    ) -> list[UsageLimitReset]:
        # Every committed observation runs limit-reset detection. The manual
        # and multi-profile background collect path used to commit directly,
        # so its snapshots never advanced the reset baselines nor alerted.
        with self.__limit_reset_lock:
            resets = observe_usage_limit_resets(
                self.__limit_reset_baselines,
                snapshot,
                reset_state=self.__limit_reset_state,
                previous=previous,
                observed_snapshot=observed_snapshot,
            )
            # The balance has its own lifetime: a commit without usage backfill
            # (sign-in, no usable earlier metrics) must not erase it. Only releasing
            # the profile clears it.
            self.__last_snapshot = _with_kept_api_credit(
                UsageSnapshot.from_dict(snapshot.to_dict()),
                self.__last_snapshot,
            )
            self.__append_usage_history_sample(self.__last_snapshot)
            self.__snapshot_backfill_allowed = True
            self.__save_state()
            committed = self.__last_snapshot
        if resets:
            self.__ui_post(
                lambda: self.__queue_limit_reset_notification_until_input(
                    list(resets),
                    committed,
                )
            )
        return resets

    def __append_usage_history_sample(self, snapshot: UsageSnapshot) -> None:
        sample = self.__build_usage_history_sample(snapshot)
        if sample is None:
            self.__usage_history = self.__normalize_usage_history(self.__usage_history)
            return
        self.__usage_history = self.__normalize_usage_history(
            [*self.__usage_history, sample]
        )
        return

    def __build_usage_history_sample(
        self,
        snapshot: UsageSnapshot,
    ) -> dict[str, str] | None:
        payload = snapshot.to_dict()
        captured_at = normalize_usage_value(payload.get("captured_at", ""))
        if not captured_at:
            return None
        has_metric = any(
            normalize_usage_value(payload.get(key, "")) for key in USAGE_LIMIT_METRIC_KEYS
        )
        if not has_metric:
            return None
        return {
            key: normalize_usage_value(payload.get(key, ""))
            for key in USAGE_HISTORY_KEYS
        }

    def __get_usage_history_snapshot(self) -> list[dict[str, str]]:
        return [dict(item) for item in self.__normalize_usage_history(self.__usage_history)]

    def __normalize_usage_history(self, value: Any) -> list[dict[str, str]]:
        if not isinstance(value, list):
            return []
        normalized: list[tuple[float, int, dict[str, str]]] = []
        for index, raw in enumerate(value):
            if not isinstance(raw, dict):
                continue
            sample = {
                key: normalize_usage_value(raw.get(key, ""))
                for key in USAGE_HISTORY_KEYS
            }
            captured_at = sample.get("captured_at", "")
            captured_ts = self.__parse_usage_history_timestamp(captured_at)
            if captured_ts is None:
                continue
            has_metric = any(sample.get(key, "") for key in USAGE_LIMIT_METRIC_KEYS)
            if not has_metric:
                continue
            normalized.append((captured_ts, index, sample))
        normalized.sort(key=lambda item: (item[0], item[1]))
        if not normalized:
            return []
        latest_ts = normalized[-1][0]
        window_start = latest_ts - float(USAGE_HISTORY_WINDOW_SECONDS)
        trimmed = [item for item in normalized if item[0] >= window_start]
        trimmed = trimmed[-USAGE_HISTORY_MAX_SAMPLES:]
        return [dict(item[2]) for item in trimmed]

    def __parse_usage_history_timestamp(self, value: str) -> float | None:
        text = normalize_usage_value(value)
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return float(parsed.timestamp())
        except Exception:
            return None

    def __restart_monitor(self) -> None:
        self.__pause_background_monitor()
        self.__cancel_pending_login_poll()
        try:
            self.__worker_epoch = int(self.__worker_epoch) + 1
        except Exception:
            self.__worker_epoch = 1
        self.__clear_collect_cancel()
        if not self.__should_run_background_collection():
            if not bool(self.__enabled):
                reason = "disabled"
                if not bool(self.__collect_inflight):
                    self.__browser_session.close_session()
            elif bool(self.__logout_in_progress):
                reason = "logout_in_progress"
            elif bool(self.__auth_attention_required):
                reason = "auth_attention_required"
            elif not self.__is_logged_in_session():
                reason = "logged_out"
            else:
                reason = "not_ready"
            self.__log(f"monitor restart skipped reason={reason}")
            return
        self.__start_startup_warmup()
        return

    def __start_startup_warmup(self) -> None:
        root = self.__root
        if root is None:
            return
        if not self.__should_run_background_collection():
            self.__set_monitor_state("idle")
            return
        if self.__startup_warmup_running:
            return
        self.__startup_warmup_running = True
        self.__monitor_running = True
        self.__set_monitor_state("running")
        worker_epoch = int(self.__worker_epoch)

        def worker() -> None:
            next_delay = float(self.__interval_sec)
            try:
                self.__log("startup warmup begin mode=no-focus-first")
                self.__profile_in_use_detected = False
                snapshot, error = self.__collect_snapshot_guarded(source="startup_warmup")
                if not self.__is_worker_epoch_current(worker_epoch):
                    self.__log("startup warmup stale result ignored")
                    return
                if error is not None:
                    if error == "collect_busy":
                        self.__log("startup warmup skipped reason=busy")
                        next_delay = min(self.__interval_sec, 5.0)
                        return
                    if error == "profile_in_use":
                        self.__log("startup warmup skipped reason=profile_in_use")
                        self.__profile_in_use_detected = True
                        next_delay = min(self.__interval_sec, 20.0)
                        self.__ui_post(
                            lambda snap=self.get_last_snapshot(): self.__show_pending_manual_result_if_needed(
                                snap if snap is not None and snap.has_any_metric() else None,
                                error="profile_in_use",
                            )
                        )
                        self.__handle_collect_error(error, source="startup_warmup")
                        return
                    if error == "collect_cancelled":
                        self.__log("startup warmup cancelled")
                        return
                    if error in {"parse_failed", "collect_failed"} and self.__has_manual_query_pending_result():
                        retry_snapshot, retry_error = self.__collect_snapshot_guarded(
                            source="startup_warmup_pending_retry"
                        )
                        if not self.__is_worker_epoch_current(worker_epoch):
                            return
                        if retry_error is None and retry_snapshot is not None:
                            error = None
                            snapshot = retry_snapshot
                        elif retry_error:
                            error = str(retry_error)
                        if error is None and snapshot is not None:
                            self.__failure_count = 0
                            changes = self.handle_snapshot(snapshot)
                            latest_snapshot = self.get_last_snapshot()
                            self.__ui_post_coalesced(
                                (
                                    lambda: self.__show_change_tooltip(
                                        changes,
                                        latest_snapshot,
                                    )
                                )
                                if changes
                                else None,
                                lambda snap=latest_snapshot: self.__show_pending_manual_result_if_needed(
                                    snap,
                                    error=None,
                                ),
                            )
                            self.__log("startup warmup end ok (pending retry)")
                            return
                    self.__ui_post(
                        lambda err=error: self.__show_pending_manual_result_if_needed(None, error=err)
                    )
                    self.__failure_count = min(self.__failure_count + 1, 8)
                    next_delay = min(self.__interval_sec * (2 ** self.__failure_count), 15 * 60)
                    self.__handle_collect_error(error, source="startup_warmup")
                    self.__log(f"startup warmup end error={error}")
                    return
                self.__failure_count = 0
                if snapshot is not None:
                    changes = self.handle_snapshot(snapshot)
                    latest_snapshot = self.get_last_snapshot()
                    self.__ui_post_coalesced(
                        (
                            lambda: self.__queue_change_tooltip_until_input(
                                changes,
                                latest_snapshot,
                            )
                        )
                        if changes
                        else None,
                        lambda snap=latest_snapshot: self.__show_pending_manual_result_if_needed(
                            snap,
                            error=None,
                        ),
                    )
                self.__log("startup warmup end ok")
            except Exception as exc:
                if not self.__is_worker_epoch_current(worker_epoch):
                    return
                self.__failure_count = min(self.__failure_count + 1, 8)
                next_delay = min(self.__interval_sec * (2 ** self.__failure_count), 15 * 60)
                self.__log_exception("startup warmup failed", exc)
            finally:
                self.__ui_post(
                    lambda: self.__on_worker_done(
                        next_delay,
                        worker_epoch=worker_epoch,
                        from_startup=True,
                    )
                )
            return

        try:
            threading.Thread(target=worker, daemon=True).start()
        except Exception as exc:
            if worker_epoch == int(self.__worker_epoch):
                self.__startup_warmup_running = False
                self.__monitor_running = False
                self.__set_monitor_state("idle")
            self.__log_exception("startup warmup thread start failed", exc)
            self.__schedule_monitor_tick(initial_delay_sec=min(self.__interval_sec, 10.0))
        return

    def __schedule_monitor_tick(self, initial_delay_sec: float | None = None) -> None:
        if not self.__should_run_background_collection():
            self.__monitor_after_id = None
            self.__next_collect_due_ts = 0.0
            return
        root = self.__root
        if root is None:
            return
        delay_sec = self.__interval_sec if initial_delay_sec is None else float(initial_delay_sec)
        if delay_sec < 1.0:
            delay_sec = 1.0
        delay_ms = int(delay_sec * 1000)
        try:
            self.__next_collect_due_ts = float(self.__lib.time.monotonic()) + float(delay_sec)
        except Exception:
            self.__next_collect_due_ts = 0.0
        try:
            self.__monitor_after_id = root.after(delay_ms, self.__monitor_tick)
        except Exception:
            self.__monitor_after_id = None
            self.__next_collect_due_ts = 0.0
        return

    def __cancel_pending_login_poll(self) -> None:
        root = self.__root
        after_id = self.__pending_login_after_id
        self.__pending_login_after_id = None
        self.__pending_login_poll_until_ts = 0.0
        self.__pending_login_poll_reason = ""
        self.__pending_login_error_count = 0
        if root is not None and after_id is not None:
            self.__post_tk_cleanup(
                lambda root=root, after_id=after_id: root.after_cancel(after_id)
            )
        return

    def __schedule_pending_login_poll(
        self,
        reason: str = "",
        initial_delay_sec: float | None = None,
    ) -> None:
        if self.__logout_in_progress or self.__is_collect_cancel_requested():
            return
        root = self.__root
        if root is None:
            return
        self.__pending_login_poll_reason = normalize_usage_value(reason) or "unknown"
        now = float(self.__lib.time.monotonic())
        until_ts = float(self.__pending_login_poll_until_ts or 0.0)
        if until_ts <= now:
            self.__pending_login_poll_until_ts = (
                now + float(self.__pending_login_poll_window_sec)
            )
            self.__pending_login_error_count = 0
        if self.__pending_login_after_id is not None:
            return
        delay_sec = (
            float(self.__pending_login_poll_interval_sec)
            if initial_delay_sec is None
            else max(1.0, float(initial_delay_sec))
        )
        try:
            self.__pending_login_after_id = root.after(
                int(delay_sec * 1000),
                self.__pending_login_poll_tick,
            )
            self.__log(
                "pending login poll scheduled "
                f"reason={self.__pending_login_poll_reason} delay={delay_sec:.1f}s"
            )
        except Exception:
            self.__pending_login_after_id = None
        return
    def __pending_login_retry_delay_sec(self, error_count: int | None = None) -> float:
        try:
            count = int(self.__pending_login_error_count if error_count is None else error_count)
        except Exception:
            count = 1
        if count < 1:
            count = 1
        try:
            base_delay = float(self.__pending_login_poll_interval_sec)
        except Exception:
            base_delay = 8.0
        if base_delay < 1.0:
            base_delay = 1.0
        try:
            max_delay = float(self.__pending_login_max_retry_delay_sec)
        except Exception:
            max_delay = 60.0
        if max_delay < base_delay:
            max_delay = base_delay
        multiplier = 2 ** min(max(0, count - 1), 3)
        return min(max_delay, base_delay * multiplier)

    def __pending_login_busy_retry_delay_sec_value(self) -> float:
        try:
            busy_delay = float(self.__pending_login_busy_retry_delay_sec)
        except Exception:
            busy_delay = 15.0
        try:
            interval_delay = float(self.__pending_login_poll_interval_sec)
        except Exception:
            interval_delay = 8.0
        return max(1.0, busy_delay, interval_delay)

    def __handle_pending_login_poll_error(self, error: str) -> None:
        reason = normalize_usage_value(error) or "empty_snapshot"
        try:
            error_count = int(self.__pending_login_error_count) + 1
        except Exception:
            error_count = 1
        try:
            max_retries = int(self.__pending_login_error_max_retries)
        except Exception:
            max_retries = 6
        if max_retries < 1:
            max_retries = 1
        if error_count > max_retries:
            self.__pending_login_after_id = None
            self.__pending_login_poll_until_ts = 0.0
            self.__pending_login_poll_reason = ""
            self.__pending_login_error_count = 0
            self.__log(
                "pending login poll stopped "
                f"reason=repeated_error error={reason} count={error_count}"
            )
            return
        self.__pending_login_error_count = error_count
        self.__schedule_pending_login_poll(
            reason=reason,
            initial_delay_sec=self.__pending_login_retry_delay_sec(error_count),
        )
        return

    def __pending_login_poll_tick(self) -> None:
        self.__pending_login_after_id = None
        if self.__logout_in_progress or self.__is_collect_cancel_requested():
            self.__pending_login_poll_until_ts = 0.0
            return
        now = float(self.__lib.time.monotonic())
        until_ts = float(self.__pending_login_poll_until_ts or 0.0)
        if until_ts > 0.0 and now >= until_ts:
            self.__browser_session.close_session()
            self.__set_session_state("logged_out")
            self.__clear_auth_attention()
            self.__pending_login_poll_until_ts = 0.0
            self.__save_state()
            self.__log("pending login poll stopped reason=timeout")
            return
        if self.__collect_inflight:
            self.__schedule_pending_login_poll(
                reason="collect_busy",
                initial_delay_sec=self.__pending_login_busy_retry_delay_sec_value(),
            )
            return
        worker_epoch = int(self.__worker_epoch)

        def worker() -> None:
            try:
                snapshot, error = self.__collect_snapshot_guarded(
                    source="pending_login_poll"
                )
                if not self.__is_worker_epoch_current(worker_epoch):
                    self.__log("pending login poll stale result ignored")
                    return
                if error is None and snapshot is not None:
                    self.__set_session_state("logged_in")
                    self.__failure_count = 0
                    self.__pending_login_error_count = 0
                    changes = self.handle_snapshot(
                        snapshot,
                        allow_previous_backfill=False,
                    )
                    latest_snapshot = self.get_last_snapshot()

                    def on_success() -> None:
                        self.__cancel_pending_login_poll()
                        self.__resume_background_monitor_if_needed()
                        if changes:
                            self.__queue_change_tooltip_until_input(
                                changes, latest_snapshot
                            )
                        else:
                            self.__show_snapshot_tooltip(
                                latest_snapshot,
                                title="Codex 사용량 (로그인 완료)",
                            )

                    self.__ui_post(on_success)
                    self.__log("pending login poll end ok")
                    return
                if error == "collect_cancelled":
                    self.__log("pending login poll cancelled")
                    return
                if error == "login_window_closed":
                    self.__set_session_state("logged_out")
                    self.__clear_auth_attention()
                    self.__save_state()
                    self.__ui_post(self.__cancel_pending_login_poll)
                    self.__log("pending login poll stopped reason=login_window_closed")
                    return
                if error in {"login_required", "cloudflare_challenge"}:
                    self.__ui_post(
                        lambda err=error: self.__schedule_pending_login_poll(
                            reason=str(err),
                            initial_delay_sec=self.__pending_login_poll_interval_sec,
                        )
                    )
                    return
                self.__log(
                    f"pending login poll retry error={error or 'empty_snapshot'}"
                )
                self.__ui_post(
                    lambda err=error: self.__handle_pending_login_poll_error(
                        str(err or "empty_snapshot")
                    )
                )
            except Exception as exc:
                if not self.__is_worker_epoch_current(worker_epoch):
                    return
                self.__log_exception("pending login poll failed", exc)
                self.__ui_post(
                    lambda: self.__handle_pending_login_poll_error("poll_failed")
                )
            return

        try:
            threading.Thread(
                target=worker,
                daemon=True,
                name="codex-login-poll",
            ).start()
        except Exception as exc:
            self.__log_exception("pending login poll thread start failed", exc)
            self.__handle_pending_login_poll_error("thread_start_failed")
        return
    def __monitor_tick(self) -> None:
        self.__monitor_after_id = None
        self.__next_collect_due_ts = 0.0
        if not self.__should_run_background_collection():
            self.__set_monitor_state("idle")
            return
        if self.__monitor_running:
            self.__schedule_monitor_tick(initial_delay_sec=min(self.__interval_sec, 5.0))
            return
        self.__monitor_running = True
        self.__set_monitor_state("running")
        worker_epoch = int(self.__worker_epoch)

        def worker() -> None:
            next_delay = float(self.__interval_sec)
            try:
                self.__profile_in_use_detected = False
                snapshot, error = self.__collect_snapshot_guarded(source="monitor_tick")
                if not self.__is_worker_epoch_current(worker_epoch):
                    self.__log("monitor worker stale result ignored")
                    return
                if error is not None:
                    if error == "collect_busy":
                        self.__log("monitor tick skipped reason=busy")
                        next_delay = min(self.__interval_sec, 5.0)
                        return
                    if error == "profile_in_use":
                        self.__log("monitor tick skipped reason=profile_in_use")
                        self.__profile_in_use_detected = True
                        next_delay = min(self.__interval_sec, 20.0)
                        self.__ui_post(
                            lambda snap=self.get_last_snapshot(): self.__show_pending_manual_result_if_needed(
                                snap if snap is not None and snap.has_any_metric() else None,
                                error="profile_in_use",
                            )
                        )
                        self.__handle_collect_error(error, source="monitor_tick")
                        return
                    if error == "collect_cancelled":
                        self.__log("monitor tick cancelled")
                        return
                    if error in {"parse_failed", "collect_failed"} and self.__has_manual_query_pending_result():
                        retry_snapshot, retry_error = self.__collect_snapshot_guarded(
                            source="monitor_tick_pending_retry"
                        )
                        if not self.__is_worker_epoch_current(worker_epoch):
                            return
                        if retry_error is None and retry_snapshot is not None:
                            error = None
                            snapshot = retry_snapshot
                        elif retry_error:
                            error = str(retry_error)
                    if error is None and snapshot is not None:
                        self.__failure_count = 0
                        changes = self.handle_snapshot(snapshot)
                        latest_snapshot = self.get_last_snapshot()
                        self.__ui_post_coalesced(
                            (
                                lambda: self.__queue_change_tooltip_until_input(
                                    changes,
                                    latest_snapshot,
                                )
                            )
                            if changes
                            else None,
                            lambda snap=latest_snapshot: self.__show_pending_manual_result_if_needed(
                                snap,
                                error=None,
                            ),
                        )
                        return
                    self.__ui_post(
                        lambda err=error: self.__show_pending_manual_result_if_needed(None, error=err)
                    )
                    self.__failure_count = min(self.__failure_count + 1, 8)
                    next_delay = min(self.__interval_sec * (2 ** self.__failure_count), 15 * 60)
                    self.__handle_collect_error(error, source="monitor_tick")
                    return
                self.__failure_count = 0
                if snapshot is None:
                    return
                changes = self.handle_snapshot(snapshot)
                latest_snapshot = self.get_last_snapshot()
                self.__ui_post_coalesced(
                    (
                        lambda: self.__queue_change_tooltip_until_input(
                            changes,
                            latest_snapshot,
                        )
                    )
                    if changes
                    else None,
                    lambda snap=latest_snapshot: self.__show_pending_manual_result_if_needed(
                        snap,
                        error=None,
                    ),
                )
            except Exception as exc:
                if not self.__is_worker_epoch_current(worker_epoch):
                    return
                self.__failure_count = min(self.__failure_count + 1, 8)
                next_delay = min(self.__interval_sec * (2 ** self.__failure_count), 15 * 60)
                self.__log_exception("monitor worker failed", exc)
            finally:
                self.__ui_post(
                    lambda: self.__on_worker_done(
                        next_delay,
                        worker_epoch=worker_epoch,
                        from_startup=False,
                    )
                )
            return

        try:
            threading.Thread(target=worker, daemon=True).start()
        except Exception as exc:
            self.__monitor_running = False
            self.__set_monitor_state("idle")
            self.__log_exception("monitor thread start failed", exc)
            self.__schedule_monitor_tick(initial_delay_sec=min(self.__interval_sec, 15.0))
        return

    def __on_worker_done(
        self,
        next_delay: float,
        worker_epoch: int | None = None,
        from_startup: bool = False,
    ) -> None:
        if not self.__is_worker_epoch_current(worker_epoch):
            return
        if from_startup:
            self.__startup_warmup_running = False
        self.__monitor_running = False
        self.__set_monitor_state("idle")
        if not self.__should_run_background_collection():
            self.__next_collect_due_ts = 0.0
            return
        self.__schedule_monitor_tick(initial_delay_sec=next_delay)
        return

    def __is_worker_epoch_current(self, worker_epoch: int | None) -> bool:
        if worker_epoch is None:
            return True
        try:
            return int(worker_epoch) == int(self.__worker_epoch)
        except Exception:
            return False

    def __is_manual_collect_source(self, source: str) -> bool:
        return normalize_usage_value(source).lower() in {"manual_query", "manual_login"}

    def __collect_snapshot_guarded(
        self,
        source: str,
        on_acquired=None,
    ) -> tuple[UsageSnapshot | None, str | None]:
        source_key = normalize_usage_value(source).lower()
        if self.__is_collect_cancel_requested():
            return None, "collect_cancelled"
        acquired = self.__acquire_collect_lock_non_blocking()
        if not acquired:
            self.__log(f"collect skip source={source} reason=busy")
            return None, "collect_busy"
        try:
            self.__collect_inflight = True
            self.__collect_inflight_source = str(source or "")
            self.__set_monitor_state("running")
            if self.__is_manual_collect_source(source_key):
                self.__ui_post_coalesced(
                    self.__pause_monitor_countdown_for_manual_query,
                    on_acquired if callable(on_acquired) else None,
                )
            try:
                self.__collect_started_ts = float(self.__lib.time.monotonic())
            except Exception:
                self.__collect_started_ts = 0.0
            self.__log(f"collect start source={source}")
            if not self.__is_manual_collect_source(source_key) and callable(on_acquired):
                try:
                    on_acquired()
                except Exception:
                    pass
            if self.__is_collect_cancel_requested():
                return None, "collect_cancelled"
            snapshot, error = self.__collect_snapshot(source=str(source or ""))
            self.__log(f"collect end source={source} error={error or 'none'}")
            return snapshot, error
        finally:
            self.__collect_inflight = False
            self.__collect_inflight_source = ""
            self.__collect_started_ts = 0.0
            if not bool(self.__logout_in_progress):
                self.__set_monitor_state("idle")
            if self.__is_manual_collect_source(source_key) and not callable(on_acquired):
                self.__ui_post(self.__reset_monitor_countdown_after_manual_query)
            try:
                self.__collect_lock.release()
            except Exception:
                pass

    def __compose_ui_callbacks(self, *callbacks):
        items = [callback for callback in callbacks if callable(callback)]
        if not items:
            return None
        if len(items) == 1:
            return items[0]

        def runner(items=tuple(items)) -> None:
            for callback in items:
                try:
                    callback()
                except Exception as exc:
                    self.__log_exception("ui callback failed", exc)

        return runner

    def __ui_post_coalesced(self, *callbacks) -> None:
        fn = self.__compose_ui_callbacks(*callbacks)
        if callable(fn):
            self.__ui_post(fn)
        return

    def __ui_post(self, fn) -> None:
        queue_obj = self.__event_queue
        if queue_obj is not None:
            try:
                queue_obj.put(fn)
                return
            except Exception:
                self.__log("ui callback post failed")
        return

    def __post_tk_cleanup(self, fn) -> None:
        if not callable(fn):
            return
        if (
            self.__ui_thread_id is not None
            and threading.get_ident() == self.__ui_thread_id
        ):
            try:
                fn()
            except Exception:
                pass
            return
        queue_obj = self.__event_queue
        if queue_obj is not None:
            try:
                queue_obj.put(fn)
                return
            except Exception:
                self.__log("tk cleanup post failed")
        if self.__ui_thread_id is None:
            try:
                fn()
            except Exception:
                pass
            return
        self.__log("tk cleanup dropped outside ui thread")
        return

    def __queue_change_tooltip_until_input(
        self,
        changes: list[UsageChange],
        snapshot: UsageSnapshot | None = None,
    ) -> None:
        root = self.__root
        if root is None or not changes:
            return
        current_input_tick = self.__get_last_input_tick()
        was_empty = not (
            self.__pending_change_tooltip_changes
            or self.__pending_limit_reset_events
        )
        for item in changes:
            key = str(item.key or "").strip()
            if not key:
                continue
            previous = self.__pending_change_tooltip_changes.get(key)
            before = item.before
            if previous is not None and normalize_usage_value(previous.before):
                before = previous.before
            self.__pending_change_tooltip_changes[key] = UsageChange(
                key=key,
                label=str(item.label or USAGE_METRIC_LABELS.get(key, key)),
                before=str(before or ""),
                after=str(item.after or ""),
            )
        if not self.__pending_change_tooltip_changes:
            return
        if isinstance(snapshot, UsageSnapshot):
            self.__pending_change_tooltip_snapshot = UsageSnapshot.from_dict(
                snapshot.to_dict()
            )
        self.__gate_pending_notification(current_input_tick, was_empty)
        return

    def __queue_limit_reset_notification_until_input(
        self,
        resets: list[UsageLimitReset],
        snapshot: UsageSnapshot | None = None,
    ) -> None:
        root = self.__root
        if root is None or not resets:
            return
        current_input_tick = self.__get_last_input_tick()
        was_empty = not (
            self.__pending_change_tooltip_changes
            or self.__pending_limit_reset_events
        )
        queued_keys: list[str] = []
        for item in resets:
            key = str(item.key or "").strip()
            if not key:
                continue
            self.__pending_limit_reset_events[key] = item
            queued_keys.append(key)
        if not (
            self.__pending_change_tooltip_changes
            or self.__pending_limit_reset_events
        ):
            return
        if queued_keys:
            sound_enabled, sound_while_away = self.__resolve_limit_reset_sound_policy()
            if sound_enabled and sound_while_away and self.__play_limit_reset_sound():
                # Heard at detection even when nobody is at the keyboard; the
                # tooltip still waits for the user's next input.
                self.__pending_limit_reset_sounded_keys.update(queued_keys)
            else:
                # Not heard yet (policy or failed playback): sounds on return.
                self.__pending_limit_reset_sounded_keys.difference_update(queued_keys)
        if isinstance(snapshot, UsageSnapshot):
            self.__pending_change_tooltip_snapshot = UsageSnapshot.from_dict(
                snapshot.to_dict()
            )
        self.__gate_pending_notification(current_input_tick, was_empty)
        return

    def __gate_pending_notification(
        self,
        current_input_tick: int | None,
        was_empty: bool,
    ) -> None:
        if current_input_tick is None:
            self.__show_pending_change_tooltip_now()
            return
        if was_empty:
            self.__pending_change_tooltip_input_tick = int(current_input_tick)
        elif self.__pending_change_tooltip_input_tick is not None:
            try:
                if int(current_input_tick) != int(
                    self.__pending_change_tooltip_input_tick
                ):
                    self.__show_pending_change_tooltip_now()
                    return
            except Exception:
                pass
        self.__schedule_pending_change_tooltip_poll()
        return

    def __get_last_input_tick(self) -> int | None:
        try:
            ctypes = self.__lib.ctypes

            class LASTINPUTINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", ctypes.c_uint),
                    ("dwTime", ctypes.c_uint),
                ]

            info = LASTINPUTINFO()
            info.cbSize = ctypes.sizeof(LASTINPUTINFO)
            ok = ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info))
            if not ok:
                return None
            return int(info.dwTime)
        except Exception:
            return None

    def __schedule_pending_change_tooltip_poll(self) -> None:
        root = self.__root
        if root is None:
            return
        if self.__pending_change_tooltip_after_id is not None:
            return
        try:
            self.__pending_change_tooltip_after_id = root.after(
                int(self.__pending_change_tooltip_poll_ms),
                self.__flush_pending_change_tooltip_if_input_seen,
            )
        except Exception:
            self.__pending_change_tooltip_after_id = None
            self.__show_pending_change_tooltip_now()
        return

    def __flush_pending_change_tooltip_if_input_seen(self) -> None:
        self.__pending_change_tooltip_after_id = None
        if not (
            self.__pending_change_tooltip_changes
            or self.__pending_limit_reset_events
        ):
            return
        baseline_tick = self.__pending_change_tooltip_input_tick
        current_tick = self.__get_last_input_tick()
        if current_tick is None:
            self.__show_pending_change_tooltip_now()
            return
        try:
            if baseline_tick is None or int(current_tick) != int(baseline_tick):
                self.__show_pending_change_tooltip_now()
                return
        except Exception:
            self.__show_pending_change_tooltip_now()
            return
        self.__schedule_pending_change_tooltip_poll()
        return

    def __show_pending_change_tooltip_now(self) -> None:
        changes_by_key = dict(self.__pending_change_tooltip_changes)
        resets_by_key = dict(self.__pending_limit_reset_events)
        sounded_keys = set(self.__pending_limit_reset_sounded_keys)
        snapshot = self.__pending_change_tooltip_snapshot
        self.__pending_change_tooltip_changes = {}
        self.__pending_limit_reset_events = {}
        self.__pending_limit_reset_sounded_keys = set()
        self.__pending_change_tooltip_snapshot = None
        self.__pending_change_tooltip_input_tick = None
        after_id = self.__pending_change_tooltip_after_id
        self.__pending_change_tooltip_after_id = None
        root = self.__root
        if root is not None and after_id is not None:
            try:
                root.after_cancel(after_id)
            except Exception:
                pass
        if not changes_by_key and not resets_by_key:
            return
        # Resets that already sounded at detection appear silently now.
        play_reset_sound = any(key not in sounded_keys for key in resets_by_key)
        ordered: list[UsageChange] = []
        for key in USAGE_METRIC_KEYS:
            item = changes_by_key.pop(key, None)
            if item is not None:
                ordered.append(item)
        ordered.extend(changes_by_key.values())
        ordered_resets: list[UsageLimitReset] = []
        for key in USAGE_METRIC_KEYS:
            item = resets_by_key.pop(key, None)
            if item is not None:
                ordered_resets.append(item)
        ordered_resets.extend(resets_by_key.values())
        self.__show_change_tooltip(
            ordered,
            snapshot,
            resets=ordered_resets,
            play_reset_sound=play_reset_sound,
        )
        return

    def __show_change_tooltip(
        self,
        changes: list[UsageChange],
        snapshot: UsageSnapshot | None = None,
        resets: list[UsageLimitReset] | None = None,
        play_reset_sound: bool = True,
    ) -> None:
        root = self.__root
        if root is None:
            return
        reset_items = [item for item in (resets or []) if item is not None]
        if not changes and not reset_items:
            return
        current = snapshot if isinstance(snapshot, UsageSnapshot) else self.get_last_snapshot()
        metric_colors: dict[str, str] = {}
        for item in changes:
            color = self.__resolve_change_color(item)
            if color:
                metric_colors[str(item.key)] = color
        lines = self.__build_change_tooltip_lines(
            changes,
            current,
            metric_colors,
            resets=reset_items,
        )
        if self.__snapshot_has_reset_info(current):
            lines = _RefreshableTooltipLines(
                lines,
                lambda: self.__build_change_tooltip_lines(
                    changes,
                    current,
                    metric_colors,
                    resets=reset_items,
                ),
            )
        if reset_items:
            if bool(play_reset_sound):
                self.__play_limit_reset_sound()
            self.__show_alert_tooltip("", lines=lines)
            return
        self.__show_tooltip("", lines=lines)
        return

    def __play_limit_reset_sound(self) -> bool:
        sound_enabled, _sound_while_away = self.__resolve_limit_reset_sound_policy()
        if not sound_enabled:
            return False
        try:
            from src.utils.reset_fanfare import play_reset_fanfare

            if not play_reset_fanfare():
                self.__log("limit reset sound playback unavailable")
                return False
        except Exception as exc:
            self.__log_exception("limit reset sound playback failed", exc)
            return False
        return True

    def __build_change_tooltip_lines(
        self,
        changes: list[UsageChange],
        snapshot: UsageSnapshot | None,
        metric_colors: dict[str, str],
        resets: list[UsageLimitReset] | None = None,
    ) -> list[tuple[str, str | None]]:
        header = "Codex 현재 사용량"
        label = self.__resolve_alert_label()
        if label:
            header = f"{header} - {label}"
        lines: list[tuple[str, str | None]] = [(header, None)]
        lines.extend(self.__build_snapshot_lines(snapshot, metric_colors=metric_colors))
        reset_items = [item for item in (resets or []) if item is not None]
        if reset_items:
            lines.append(("--------------------------------", None))
            lines.append(("사용 한도 초기화", None))
            for item in reset_items:
                lines.append(
                    (
                        f"{self.__metric_short_label(item.key)} 초기화됨",
                        "#16A34A",
                    )
                )
        if changes:
            lines.append(("--------------------------------", None))
            lines.append(("변경", None))
        for item in changes:
            before = item.before if item.before else "-"
            after = item.after if item.after else "-"
            lines.append(
                (
                    f"{self.__metric_short_label(item.key)}: {before} -> {after}",
                    self.__resolve_change_color(item),
                )
            )
        return lines

    def __show_snapshot_tooltip(
        self,
        snapshot: UsageSnapshot,
        title: str,
        duration_ms: int | None = None,
        footer: str | None = None,
    ) -> None:
        lines = self.__build_snapshot_tooltip_lines(snapshot, title, footer)
        if self.__snapshot_has_reset_info(snapshot):
            lines = _RefreshableTooltipLines(
                lines,
                lambda: self.__build_snapshot_tooltip_lines(snapshot, title, footer),
            )
        self.__show_tooltip("", lines=lines, duration_ms=duration_ms)
        return

    def __build_snapshot_tooltip_lines(
        self,
        snapshot: UsageSnapshot,
        title: str,
        footer: str | None = None,
    ) -> list[tuple[str, str | None]]:
        lines: list[tuple[str, str | None]] = [(str(title or "Codex 현재 사용량"), None)]
        lines.extend(self.__build_snapshot_lines(snapshot))
        footer_text = normalize_usage_value(str(footer or ""))
        if footer_text:
            lines.append((footer_text, None))
        return lines

    def __show_manual_collect_started_tooltip(self) -> None:
        latest = self.get_last_snapshot()
        if latest is not None and latest.has_any_metric():
            self.__show_snapshot_tooltip(
                latest,
                title="Codex 최근 사용량 (조회 중...)",
                duration_ms=0,
            )
            return
        self.__show_tooltip("Codex 사용량 조회 중...", duration_ms=0)
        return

    def __show_manual_login_started_tooltip(self) -> None:
        self.__show_tooltip(
            "Codex 로그인 창을 여는 중...",
            duration_ms=0,
        )
        return

    def __show_busy_collect_tooltip(self) -> None:
        latest = self.get_last_snapshot()
        if latest is not None and latest.has_any_metric():
            self.__show_snapshot_tooltip(
                latest,
                title="Codex 최근 사용량 (이미 조회 중)",
                duration_ms=0,
                footer="완료되면 결과를 자동으로 표시합니다.",
            )
            return
        self.__show_tooltip(
            "이미 Codex 사용량 조회가 진행 중입니다. 완료되면 결과를 자동으로 표시합니다.",
            duration_ms=0,
        )
        return

    def __show_busy_login_tooltip(self) -> None:
        latest = self.get_last_snapshot()
        if latest is not None and latest.has_any_metric():
            self.__show_snapshot_tooltip(
                latest,
                title="Codex 최근 사용량 (로그인 요청 대기 중)",
                duration_ms=0,
                footer="현재 작업이 끝나면 로그인 창을 다시 열 수 있습니다.",
            )
            return
        self.__show_tooltip(
            "현재 Codex 작업이 진행 중입니다. 완료 후 로그인 창을 다시 열어 주세요.",
            duration_ms=0,
        )
        return

    def __set_manual_query_pending_result(self) -> None:
        try:
            with self.__manual_query_state_lock:
                self.__manual_query_waiting_result = True
        except Exception:
            self.__manual_query_waiting_result = True
        return

    def __consume_manual_query_pending_result(self) -> bool:
        try:
            with self.__manual_query_state_lock:
                if not bool(self.__manual_query_waiting_result):
                    return False
                self.__manual_query_waiting_result = False
                return True
        except Exception:
            pending = bool(self.__manual_query_waiting_result)
            self.__manual_query_waiting_result = False
            return pending

    def __has_manual_query_pending_result(self) -> bool:
        try:
            with self.__manual_query_state_lock:
                return bool(self.__manual_query_waiting_result)
        except Exception:
            return bool(self.__manual_query_waiting_result)

    def __show_pending_manual_result_if_needed(
        self,
        snapshot: UsageSnapshot | None,
        error: str | None = None,
    ) -> None:
        if not self.__consume_manual_query_pending_result():
            return
        err = normalize_usage_value(str(error or ""))
        if err:
            if err == "profile_in_use":
                latest = snapshot if isinstance(snapshot, UsageSnapshot) else self.get_last_snapshot()
                if latest is not None and latest.has_any_metric():
                    self.__show_snapshot_tooltip(latest, title="Codex 최근 사용량 (자동 조회 일시중지)")
                    return
                self.__show_tooltip("다른 Chrome 세션에서 프로필을 사용 중이라 자동 조회를 잠시 건너뜁니다.")
                return
            self.__show_tooltip(
                f"진행 중이던 조회가 실패했습니다. {self.__describe_collect_error_for_user(err)}"
            )
            return
        if snapshot is None or not snapshot.has_any_metric():
            self.__show_tooltip("조회가 완료되었지만 사용량을 확인하지 못했습니다.")
            return
        self.__show_snapshot_tooltip(snapshot, title="Codex 현재 사용량")
        return

    def __describe_collect_error_for_user(self, error: str) -> str:
        key = normalize_usage_value(str(error or "")).lower()
        if not key:
            return "잠시 후 다시 시도해 주세요."
        mapping = {
            "parse_failed": "페이지에서 사용량을 읽지 못했습니다.",
            "collect_failed": "조회 작업 중 오류가 발생했습니다.",
            "command_timeout": "조회 시간이 초과되어 브라우저 연결을 복구한 뒤 자동 재시도합니다.",
            "playwright_unavailable": "브라우저 런타임을 확인해 주세요.",
            "browser_channel_unavailable": "설치된 Google Chrome을 찾을 수 없습니다.",
            "login_window_closed": "로그인 창이 닫혔습니다.",
            "login_required": "로그인이 필요합니다.",
            "cloudflare_challenge": "Cloudflare 인증이 필요합니다.",
            "collect_busy": "이미 조회가 진행 중입니다.",
            "collect_cancelled": "요청에 의해 조회가 취소되었습니다.",
            "profile_in_use": "다른 Chrome 세션에서 프로필을 사용 중이라 자동 조회를 잠시 건너뜁니다.",
        }
        return mapping.get(key, "잠시 후 다시 시도해 주세요.")

    def __build_snapshot_lines(
        self,
        snapshot: UsageSnapshot | None,
        section_title: str | None = None,
        metric_colors: dict[str, str] | None = None,
    ) -> list[tuple[str, str | None]]:
        payload = snapshot.to_dict() if isinstance(snapshot, UsageSnapshot) else {}
        lines: list[tuple[str, str | None]] = []
        if section_title:
            lines.append((str(section_title), None))
        for key in USAGE_METRIC_KEYS:
            label = self.__metric_short_label(key)
            value = normalize_usage_value(payload.get(key, ""))
            if not value:
                value = "-"
            line_color: str | None = None
            if isinstance(metric_colors, dict):
                line_color = metric_colors.get(str(key))
            reset_key = USAGE_LIMIT_RESET_AT_KEY_BY_METRIC.get(str(key), "")
            reset_at = normalize_usage_value(payload.get(reset_key, ""))
            reset_display = self.__format_reset_at_inline_display(reset_at, key=key)
            lines.append((f"{label}: {value}", line_color))
            if reset_display:
                lines.append((f"{USAGE_RESET_TOOLTIP_INDENT}{reset_display}", None))
        api_credit_text = format_api_credit_text(
            payload.get("api_credit_balance", ""),
            payload.get("api_credit_status", ""),
        )
        if api_credit_text:
            lines.append((f"API 크레딧 잔액: {api_credit_text}", None))
        captured_at = normalize_usage_value(payload.get("captured_at", ""))
        if captured_at:
            lines.append((f"확인: {self.__format_timestamp_display(captured_at)}", None))
        return lines

    def __metric_short_label(self, key: str) -> str:
        return USAGE_METRIC_LABELS.get(str(key), str(key))

    def __snapshot_has_reset_info(self, snapshot: UsageSnapshot | None) -> bool:
        if not isinstance(snapshot, UsageSnapshot):
            return False
        payload = snapshot.to_dict()
        return any(normalize_usage_value(payload.get(key, "")) for key in USAGE_RESET_AT_KEYS)

    def __build_reset_lines(self, payload: dict[str, str]) -> list[tuple[str, str | None]]:
        lines: list[tuple[str, str | None]] = []
        for key in USAGE_RESET_AT_KEYS:
            value = normalize_usage_value(payload.get(key, ""))
            if not value:
                continue
            rendered = self.__format_reset_at_display(value)
            if not rendered:
                continue
            label = USAGE_RESET_LABELS.get(key, key)
            lines.append((f"{label}: {rendered}", None))
        return lines

    def __parse_display_datetime(self, value: str):
        candidate = normalize_usage_value(value)
        if not candidate:
            return None
        try:
            normalized = candidate.replace("Z", "+00:00")
            parsed = self.__lib.datetime.fromisoformat(normalized)
            if parsed.tzinfo is not None:
                return parsed.astimezone(self.__korea_tz)
            return parsed.replace(tzinfo=self.__korea_tz)
        except Exception:
            return None

    def __format_timestamp_display(self, value: str) -> str:
        text = normalize_usage_value(value)
        if not text:
            return ""
        parsed = self.__parse_display_datetime(text)
        if parsed is not None:
            return str(parsed.strftime("%Y-%m-%d %H:%M:%S"))
        return text.replace("T", " ")

    def __format_reset_at_display(self, value: str, key: str = "") -> str:
        text = normalize_usage_value(value)
        if not text:
            return ""
        parsed = self.__parse_display_datetime(text)
        if parsed is None:
            return self.__format_timestamp_display(text)
        reset_at = str(parsed.strftime("%Y-%m-%d %H:%M:%S"))
        remaining = self.__format_remaining_until(
            parsed,
            include_days=not self.__is_five_hour_reset_key(key),
        )
        if remaining:
            return f"{reset_at} ({remaining})"
        return f"{reset_at} (elapsed)"

    def __format_reset_at_inline_display(self, value: str, key: str = "") -> str:
        text = normalize_usage_value(value)
        if not text:
            return ""
        parsed = self.__parse_display_datetime(text)
        if parsed is None:
            rendered = self.__format_reset_at_display(text, key=key)
            return f"초기화: {rendered}" if rendered else ""
        remaining = self.__format_remaining_until(
            parsed,
            include_days=not self.__is_five_hour_reset_key(key),
        )
        if remaining:
            return f"초기화: {self.__format_reset_at_compact(parsed)} ({remaining})"
        return f"초기화: {self.__format_reset_at_compact(parsed)} (elapsed)"

    def __format_reset_at_compact(self, value) -> str:
        try:
            now = self.__now_local_datetime()
            if value.date() == now.date():
                return str(value.strftime("%H:%M:%S"))
            return str(value.strftime("%m/%d %H:%M:%S"))
        except Exception:
            try:
                return str(value.strftime("%Y-%m-%d %H:%M:%S"))
            except Exception:
                return ""

    def __now_local_datetime(self):
        utc_now = self.__lib.datetime.now(timezone.utc)
        return utc_now.astimezone(self.__korea_tz)

    def __format_remaining_until(self, reset_at, include_days: bool = True) -> str:
        try:
            now = self.__now_local_datetime()
            remain_seconds = int(max(0, (reset_at - now).total_seconds()))
        except Exception:
            return ""
        if remain_seconds <= 0:
            return ""
        return self.__format_duration_seconds(
            remain_seconds,
            include_days=include_days,
        )

    def __format_duration_seconds(self, seconds: int, include_days: bool = True) -> str:
        try:
            total = int(max(0, seconds))
        except Exception:
            total = 0
        if not include_days:
            hours, rem = divmod(total, 3600)
            minutes, seconds = divmod(rem, 60)
            return f"{hours:02d}h {minutes:02d}m {seconds:02d}s"
        days, rem = divmod(total, 86400)
        hours, rem = divmod(rem, 3600)
        minutes, seconds = divmod(rem, 60)
        return f"{days}d {hours:02d}h {minutes:02d}m {seconds:02d}s"

    def __is_five_hour_reset_key(self, key: str) -> bool:
        normalized = str(key or "")
        return normalized in USAGE_FIVE_HOUR_METRIC_KEYS or normalized in USAGE_FIVE_HOUR_RESET_AT_KEYS

    def __resolve_change_color(self, item: UsageChange) -> str | None:
        before_score = self.__metric_score_for_compare(item.key, item.before)
        after_score = self.__metric_score_for_compare(item.key, item.after)
        if before_score is None or after_score is None:
            return None
        if after_score > before_score:
            return "#16A34A"
        if after_score < before_score:
            return "#DC2626"
        return None

    def __metric_score_for_compare(self, key: str, value: str) -> float | None:
        text = normalize_usage_value(value)
        if not text or text == "-":
            return None

        ratio = re.search(r"(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)", text)
        if ratio is not None:
            try:
                left = float(ratio.group(1))
            except Exception:
                return None
            if key in USAGE_LIMIT_METRIC_KEYS:
                # Usage ratios are treated as "used/limit", so lower is better.
                return -left
            return left

        percent = re.search(r"(-?\d+(?:\.\d+)?)\s*%", text)
        if percent is not None:
            try:
                return float(percent.group(1))
            except Exception:
                return None

        raw = text.replace(",", "")
        number = re.search(r"(-?\d+(?:\.\d+)?)", raw)
        if number is None:
            return None
        try:
            return float(number.group(1))
        except Exception:
            return None

    def __show_tooltip(
        self,
        text: str,
        lines: list[tuple[str, str | None]] | None = None,
        duration_ms: int | None = None,
    ) -> None:
        if self.__emit_managed_notification(text, lines=lines, duration_ms=duration_ms):
            return
        self.__present_local_tooltip(text, lines=lines, duration_ms=duration_ms)
        return

    def __show_alert_tooltip(
        self,
        text: str,
        lines: list[tuple[str, str | None]] | None = None,
        duration_ms: int | None = None,
    ) -> None:
        self.__emit_managed_notification(text, lines=lines, duration_ms=duration_ms)
        self.__present_local_tooltip(text, lines=lines, duration_ms=duration_ms)
        return

    def __present_local_tooltip(
        self,
        text: str,
        lines: list[tuple[str, str | None]] | None = None,
        duration_ms: int | None = None,
    ) -> None:
        root = self.__root
        if root is None:
            return
        auto_hide_ms: int | None
        if duration_ms is None:
            duration = int(self.__tooltip_duration_ms)
            if duration < 1200:
                duration = 1200
            auto_hide_ms = duration
        else:
            try:
                duration = int(duration_ms)
            except Exception:
                duration = int(self.__tooltip_duration_ms)
            if duration <= 0:
                auto_hide_ms = None
            else:
                if duration < 1200:
                    duration = 1200
                auto_hide_ms = duration
        self.__hide_active_tooltip()
        tooltip = ToolTip(
            root,
            str(text or ""),
            bind_events=False,
            auto_hide_ms=auto_hide_ms,
            keep_on_hover=True,
            lines=lines,
        )
        self.__active_tooltip = tooltip
        try:
            tooltip.show_tooltip()
        except Exception:
            return
        return

    def __emit_managed_notification(
        self,
        text: str,
        lines: list[tuple[str, str | None]] | None = None,
        duration_ms: int | None = None,
    ) -> bool:
        sink = self.__notification_sink
        if sink is None or not bool(self.__suppress_normal_tooltips):
            return False
        try:
            sink(
                {
                    "text": str(text or ""),
                    "lines": lines,
                    "duration_ms": duration_ms,
                }
            )
            return True
        except Exception as exc:
            self.__log_exception("managed notification sink failed", exc)
            return False

    def __hide_active_tooltip(self) -> None:
        current = self.__active_tooltip
        self.__active_tooltip = None
        if current is not None:
            self.__post_tk_cleanup(current.hide_tooltip)
        return

    def __handle_collect_error(self, error: str, source: str = "") -> None:
        msg = str(error or "unknown_error")
        if msg in {"collect_busy", "collect_cancelled"}:
            return
        self.__last_error_type = normalize_usage_error_type(msg)
        self.__edge_challenge_backoff = False
        if msg == "profile_in_use":
            self.__environment_failure_streak = min(
                self.__environment_failure_streak + 1, 8
            )
        elif msg != "cloudflare_challenge":
            self.__environment_failure_streak = 0
        self.__log(f"collect error: {msg}")
        normalized_source = normalize_usage_value(source).lower()
        is_manual_query = self.__is_manual_collect_source(normalized_source)
        is_manual_login = normalized_source == "manual_login"

        if msg == "cloudflare_challenge" and self.__should_defer_background_auth_error(
            msg, normalized_source
        ):
            # Cloudflare's edge challenge is environmental and retryable (the
            # Claude provider contract).  Keep the session and the cached
            # snapshot (shown as stale) and re-probe on a backoff with a fresh
            # context, instead of pinning OUT until a manual login.
            self.__last_error_type = UsageErrorType.TRANSIENT
            self.__edge_challenge_backoff = True
            self.__environment_failure_streak = min(
                self.__environment_failure_streak + 1, 8
            )
            self.__browser_session.close_session()
            self.__log(
                "collect edge challenge deferred "
                f"source={normalized_source} retry=backoff "
                "using_last_snapshot=true"
            )
            return

        if self.__should_defer_background_auth_error(msg, normalized_source):
            self.__set_session_state("logged_in")
            self.__set_auth_attention(msg, source=normalized_source)
            self.__pause_background_monitor()
            self.__browser_session.close_session()
            self.__snapshot_backfill_allowed = False
            self.__save_state()
            self.__log(
                "collect auth deferred "
                f"source={normalized_source} reason={msg} "
                "using_last_snapshot=true"
            )
            return

        if msg == "login_required":
            self.__snapshot_backfill_allowed = False
            self.__set_session_state("logged_out")
            self.__clear_auth_attention()
            self.__pause_background_monitor()
            self.__save_state()
            if bool(is_manual_login):
                self.__schedule_pending_login_poll(
                    reason=msg,
                    initial_delay_sec=5.0,
                )
            else:
                self.__browser_session.close_session()
            now = 0.0
            try:
                now = float(self.__lib.time.monotonic())
            except Exception:
                now = 0.0
            if (now - float(self.__last_login_notice_ts)) >= float(self.__login_notice_cooldown_sec):
                self.__last_login_notice_ts = now
                if is_manual_query:
                    message = (
                        "Codex 로그인이 필요합니다. Codex Usage 설정의 로그인 버튼으로 "
                        "로그인한 뒤 Ctrl+Alt+C로 다시 조회해 주세요."
                    )
                else:
                    message = (
                        "Codex 로그인이 필요합니다. Codex Usage 설정의 로그인 버튼으로 "
                        "로그인한 뒤 다시 조회해 주세요."
                    )
                self.__ui_post(
                    lambda: self.__show_tooltip(
                        message,
                    )
                )
        elif msg == "cloudflare_challenge":
            self.__snapshot_backfill_allowed = False
            self.__set_auth_attention(msg, source=normalized_source)
            self.__pause_background_monitor()
            self.__save_state()
            if bool(is_manual_login):
                self.__schedule_pending_login_poll(
                    reason=msg,
                    initial_delay_sec=5.0,
                )
            else:
                self.__browser_session.close_session()
            now = 0.0
            try:
                now = float(self.__lib.time.monotonic())
            except Exception:
                now = 0.0
            if (now - float(self.__last_login_notice_ts)) >= float(self.__login_notice_cooldown_sec):
                self.__last_login_notice_ts = now
                if is_manual_query:
                    message = (
                        "Cloudflare 인증이 필요합니다. Codex Usage 설정의 로그인 버튼으로 "
                        "인증을 완료한 뒤 Ctrl+Alt+C로 다시 조회해 주세요."
                    )
                else:
                    message = (
                        "Cloudflare 인증이 필요합니다. Codex Usage 설정의 로그인 버튼으로 "
                        "인증을 완료한 뒤 다시 조회해 주세요."
                    )
                self.__ui_post(
                    lambda: self.__show_tooltip(
                        message,
                    )
                )
        elif msg == "profile_in_use":
            self.__profile_in_use_detected = True
            if is_manual_query:
                self.__ui_post(
                    lambda: self.__show_tooltip(
                        "현재 Chrome에서 같은 프로필을 사용 중입니다. 해당 창을 닫은 뒤 수동으로 다시 조회해 주세요."
                    )
                )
                return
            return
        elif msg in {"playwright_unavailable", "browser_channel_unavailable"}:
            now = 0.0
            try:
                now = float(self.__lib.time.monotonic())
            except Exception:
                now = 0.0
            if (now - float(self.__last_playwright_notice_ts)) >= float(self.__playwright_notice_cooldown_sec):
                self.__last_playwright_notice_ts = now
                is_frozen = False
                try:
                    is_frozen = bool(getattr(self.__lib.sys, "frozen", False))
                except Exception:
                    is_frozen = False
                if msg == "browser_channel_unavailable":
                    message = "설치된 Google Chrome을 찾을 수 없어 Codex 사용량을 조회할 수 없습니다."
                else:
                    message = (
                        "Playwright 런타임 로드 실패: 빌드 포함 상태를 확인하세요."
                        if is_frozen
                        else "Playwright 런타임 로드 실패: 개발 환경 동기화 상태를 확인하세요."
                    )
                self.__ui_post(
                    lambda: self.__show_tooltip(
                        message,
                    )
                )
        return

    def __collect_snapshot(self, source: str = "") -> tuple[UsageSnapshot | None, str | None]:
        if self.__is_collect_cancel_requested():
            return None, "collect_cancelled"
        source_key = normalize_usage_value(source).lower()
        match source_key:
            case "manual_login":
                result = self.__browser_session.open_login()
            case "pending_login_poll":
                result = self.__browser_session.poll_login()
            case _:
                result = self.__browser_session.collect()
        if self.__is_collect_cancel_requested():
            return None, "collect_cancelled"
        if result.probe is not None:
            snapshot = self.__build_snapshot_from_probe(result.probe)
            if snapshot is not None:
                return snapshot, None
            return None, self.__classify_usage_probe_error(result.probe)
        error = normalize_usage_value(result.error).lower()
        return None, error or "collect_failed"

    def __is_usage_dom_ready_from_probe(self, probe: dict[str, Any] | None) -> bool:
        if not isinstance(probe, dict):
            return False
        main_text = normalize_usage_value(probe.get("mainText", ""))
        if not main_text:
            return False
        lowered = main_text.lower()
        if any(token in lowered for token in ("log in", "sign in", "로그인", "continue with google")):
            return False
        metric_blocks = probe.get("metricBlocks")
        if isinstance(metric_blocks, list) and metric_blocks:
            return True
        markers = ("analytics", "usage", "limit", "spark", "credit", "사용", "한도", "스파크", "크레딧")
        return any(marker in lowered for marker in markers)

    def __is_usage_page_url(self, url: str) -> bool:
        return bool(is_codex_usage_url(url))


    def __normalize_probe_payload(
        self,
        payload: Any,
        fallback_url: str = "",
    ) -> dict[str, Any]:
        normalized_payload = payload if isinstance(payload, dict) else {}
        default_url = normalize_usage_value(fallback_url)
        normalized_payload.setdefault("url", default_url)
        normalized_payload["url"] = normalize_usage_value(
            normalized_payload.get("url", default_url)
        )
        normalized_payload["mainText"] = normalize_usage_value(
            normalized_payload.get("mainText", "")
        )
        normalized_payload["profileName"] = normalize_usage_value(
            normalized_payload.get("profileName", "")
        )
        normalized_payload["accountId"] = normalize_usage_value(
            normalized_payload.get("accountId", "")
        )
        normalized_payload["planType"] = normalize_usage_value(
            normalized_payload.get("planType", "")
        )
        metric_blocks = normalized_payload.get("metricBlocks", [])
        if not isinstance(metric_blocks, list):
            metric_blocks = []
        normalized_payload["metricBlocks"] = metric_blocks
        return normalized_payload

    def __build_snapshot_from_probe(self, probe: dict[str, Any] | None) -> UsageSnapshot | None:
        normalized_probe = self.__normalize_probe_payload(
            probe,
            fallback_url=str(self.__usage_url),
        )
        page_url = normalize_usage_value(normalized_probe.get("url", ""))
        if not self.__is_usage_page_url(page_url):
            return None
        if not self.__is_usage_dom_ready_from_probe(normalized_probe):
            return None
        if is_credit_only_usage_probe(normalized_probe, require_identity=False) and not is_credit_only_usage_probe(normalized_probe):
            return None
        if not self.__probe_identity_matches_bound_account(
            normalized_probe.get("accountId", "")
        ):
            return None
        self.__bind_probe_identity(
            account_id=normalized_probe.get("accountId", ""),
            profile_name=normalized_probe.get("profileName", ""),
        )
        captured_at = self.__now_iso()
        metric_blocks = normalized_probe.get("metricBlocks", [])
        metrics = extract_usage_metrics_from_semantic_blocks(metric_blocks)
        if not metrics:
            return None
        limit_keys = USAGE_LIMIT_METRIC_KEYS
        has_limit_metric = any(normalize_usage_value(metrics.get(k, "")) for k in limit_keys)
        credits_only = is_credit_only_usage_probe(normalized_probe)
        if not has_limit_metric and not (credits_only and metrics.get("remaining_credit")):
            return None
        reset_info = extract_usage_reset_info_from_semantic_blocks(
            normalized_probe.get("metricBlocks", []),
            captured_at=captured_at,
        )
        snapshot = UsageSnapshot.from_metrics(
            metrics,
            captured_at=captured_at,
            reset_info=reset_info,
            reported_metric_keys=extract_reported_usage_metric_keys_from_semantic_blocks(
                metric_blocks
            ),
        )
        if self.__local_usage_provider is not None and not credits_only:
            try:
                local_usage = self.__local_usage_provider()
            except Exception as exc:
                self.__log(f"local usage provider failed type={type(exc).__name__}")
                local_usage = None
            snapshot = reconcile_snapshot_with_local_codex_usage(
                snapshot,
                local_usage,
                web_account_id=normalized_probe.get("accountId", ""),
                web_plan_type=normalized_probe.get("planType", ""),
            )
        snapshot = self.__attach_api_credit_reading(
            snapshot,
            normalized_probe.get("apiCredit"),
            captured_at,
        )
        if not snapshot.has_any_metric():
            return None
        return snapshot

    def __classify_usage_probe_error(self, probe: dict[str, Any] | None) -> str:
        normalized_probe = self.__normalize_probe_payload(
            probe,
            fallback_url=str(self.__usage_url),
        )
        page_url = normalize_usage_value(normalized_probe.get("url", ""))
        lowered_url = page_url.lower()
        if any(token in lowered_url for token in ("login", "log-in", "signin", "sign-in", "auth")):
            return "login_required"

        title = normalize_usage_value(normalized_probe.get("title", ""))
        main_text = normalize_usage_value(normalized_probe.get("mainText", ""))
        combined_text = f"{title} {main_text}".strip().lower()
        if not combined_text:
            return "parse_failed"

        cloudflare_markers = (
            "cloudflare",
            "verify you are human",
            "checking your browser",
            "challenge-error-text",
            "enable javascript and cookies to continue",
            "사람인지 확인",
        )
        if any(marker in combined_text for marker in cloudflare_markers):
            return "cloudflare_challenge"

        explicit_login_markers = (
            "login required",
            "log in required",
            "sign in required",
            "please log in",
            "please sign in",
            "log in to",
            "sign in to",
            "로그인이 필요",
            "로그인 필요",
            "로그인해 주세요",
            "로그인하세요",
            "로그인 후",
        )
        if any(marker in combined_text for marker in explicit_login_markers):
            return "login_required"

        login_button_markers = (
            "log in",
            "sign in",
            "로그인",
        )
        if any(marker in combined_text for marker in login_button_markers):
            return "login_required"

        return "parse_failed"

    def __load_settings(self) -> None:
        data = self.__read_json_file(self.__settings_path)
        if not isinstance(data, dict):
            data = {}
        dirty = False
        try:
            self.__enabled = bool(data.get("enabled", self.__enabled))
        except Exception:
            self.__enabled = True
        try:
            interval = float(data.get("interval_sec", self.__interval_sec))
        except Exception:
            interval = self.__interval_sec
        min_interval = float(getattr(self, "_CodexUsageMonitor__min_interval_sec", 10.0) or 10.0)
        if interval < min_interval:
            interval = min_interval
            dirty = True
        self.__interval_sec = float(interval)
        try:
            tooltip = int(data.get("tooltip_duration_ms", self.__tooltip_duration_ms))
        except Exception:
            tooltip = self.__tooltip_duration_ms
        if tooltip < 1200:
            tooltip = 1200
            dirty = True
        self.__tooltip_duration_ms = int(tooltip)
        try:
            self.__limit_reset_sound_enabled = bool(
                data.get(
                    "limit_reset_sound_enabled",
                    self.__limit_reset_sound_enabled,
                )
            )
        except Exception:
            self.__limit_reset_sound_enabled = True
        try:
            self.__limit_reset_sound_while_away = bool(
                data.get(
                    "limit_reset_sound_while_away",
                    self.__limit_reset_sound_while_away,
                )
            )
        except Exception:
            self.__limit_reset_sound_while_away = True
        usage_url = normalize_usage_value(data.get("usage_url", self.__usage_url))
        if usage_url:
            canonical_usage_url = canonicalize_codex_usage_url(usage_url)
            if canonical_usage_url != usage_url:
                dirty = True
            self.__set_usage_url(canonical_usage_url)
        if bool(dirty):
            self.__save_settings()
        return

    def __save_settings(self) -> None:
        payload = {
            "settings_version": int(self.__settings_version),
            "enabled": bool(self.__enabled),
            "interval_sec": float(self.__interval_sec),
            "tooltip_duration_ms": int(self.__tooltip_duration_ms),
            "limit_reset_sound_enabled": bool(self.__limit_reset_sound_enabled),
            "limit_reset_sound_while_away": bool(self.__limit_reset_sound_while_away),
            "usage_url": str(self.__usage_url),
        }
        self.__write_json_file(self.__settings_path, payload)
        return

    def __load_state(self) -> None:
        data = self.__read_json_file(self.__state_path)
        if not isinstance(data, dict):
            self.__last_snapshot = UsageSnapshot()
            self.__usage_history = []
            self.__set_session_state("logged_out")
            return
        dirty = data.get("snapshot_contract_version") != USAGE_SNAPSHOT_CONTRACT_VERSION
        raw_snapshot = data.get("last_snapshot")
        raw_history = data.get("usage_history")
        if dirty:
            raw_snapshot = _migrate_legacy_snapshot_payload(raw_snapshot)
            raw_history = [
                _migrate_legacy_snapshot_payload(item)
                for item in raw_history
                if isinstance(item, dict)
            ] if isinstance(raw_history, list) else []
        snap = UsageSnapshot.from_dict(raw_snapshot)
        self.__last_snapshot = snap
        self.__usage_history = self.__normalize_usage_history(raw_history)
        raw_baselines = data.get("limit_reset_baselines")
        baselines: dict[str, str] = {}
        if isinstance(raw_baselines, dict):
            baselines = {
                str(key): normalize_usage_value(value)
                for key, value in raw_baselines.items()
                if str(key) in USAGE_LIMIT_RESET_AT_KEY_BY_METRIC
                and normalize_usage_value(value)
            }
        if not baselines:
            # Seed from the restored deadlines so a reset that happened while
            # the app was not running is still detected on the first reading;
            # only measured windows qualify, as for every other observation.
            advance_limit_reset_baselines(baselines, snap)
        self.__limit_reset_baselines = baselines
        self.__limit_reset_state = normalize_limit_reset_state(
            data.get("limit_reset_state"),
            previous=snap if "limit_reset_state" not in data else None,
        )
        self.__set_profile_name(
            data.get("profile_name", ""),
            verified=data.get("profile_name_verified") is True,
        )
        raw_account_id = normalize_usage_value(data.get("account_id", ""))
        if raw_account_id:
            self.__account_id = raw_account_id
        else:
            # Older state files carry no account_id; rewrite once so identity
            # binding is persisted for the next launch.
            dirty = True
        raw_state = data.get("session_state", "")
        state = normalize_usage_value(raw_state)
        if state not in {"logged_in", "logged_out"}:
            state = "logged_out"
            dirty = True
        self.__set_session_state(state)
        raw_backfill = data.get("snapshot_backfill_allowed")
        if isinstance(raw_backfill, bool):
            self.__snapshot_backfill_allowed = bool(raw_backfill) and state == "logged_in"
        else:
            self.__snapshot_backfill_allowed = state == "logged_in"
        attention_reason = normalize_usage_value(
            data.get("auth_attention_reason", "")
        ).lower()
        attention_source = normalize_usage_value(
            data.get("auth_attention_source", "")
        ).lower()
        if (
            bool(data.get("auth_attention_required", False))
            and attention_reason == "cloudflare_challenge"
            and self.__is_deferred_background_auth_source(attention_source)
            and state == "logged_in"
            and snap.has_any_metric()
        ):
            # Written by an older build that pinned a background edge
            # challenge to OUT; it is retried on the backoff now.
            self.__clear_auth_attention()
            dirty = True
        elif bool(data.get("auth_attention_required", False)):
            self.__set_auth_attention(
                str(data.get("auth_attention_reason", "") or "unknown"),
                source=str(data.get("auth_attention_source", "") or ""),
            )
        else:
            self.__clear_auth_attention()
        if bool(dirty):
            self.__save_state()
        return

    def __save_state(self) -> None:
        with self.__limit_reset_lock:
            payload = {
                "snapshot_contract_version": USAGE_SNAPSHOT_CONTRACT_VERSION,
                "session_state": str(self.__session_state or "logged_out"),
                "profile_name": str(self.__profile_name or ""),
                "account_id": str(self.__account_id or ""),
                "profile_name_verified": bool(self.__profile_name_verified),
                "snapshot_backfill_allowed": bool(self.__snapshot_backfill_allowed),
                "auth_attention_required": bool(self.__auth_attention_required),
                "auth_attention_reason": str(self.__auth_attention_reason or ""),
                "auth_attention_source": str(self.__auth_attention_source or ""),
                "last_snapshot": self.__last_snapshot.to_dict(),
                "usage_history": self.__get_usage_history_snapshot(),
                "limit_reset_baselines": dict(self.__limit_reset_baselines),
                "limit_reset_state": self.__limit_reset_state,
            }
            self.__write_json_file(self.__state_path, payload)
        return

    def __read_json_file(self, path: str) -> dict | None:
        if not path:
            return None
        try:
            if not self.__lib.os.path.isfile(path):
                return None
        except Exception:
            return None
        try:
            with open(path, "r", encoding="utf-8") as fp:
                raw = fp.read()
        except Exception:
            return None
        if not raw.strip():
            return None
        try:
            data = json.loads(raw)
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    def __write_json_file(self, path: str, payload: dict) -> None:
        if not path:
            return
        try:
            self.__lib.os.makedirs(self.__config_dir, exist_ok=True)
        except Exception:
            pass
        try:
            with open(path, "w", encoding="utf-8") as fp:
                json.dump(payload, fp, ensure_ascii=False, indent=2)
        except Exception as exc:
            self.__log_exception("json write failed", exc)
        return

    def __now_iso(self) -> str:
        try:
            utc_now = self.__lib.datetime.now(timezone.utc)
            local_now = utc_now.astimezone(self.__korea_tz)
            return str(local_now.strftime("%Y-%m-%d %H:%M:%S"))
        except Exception:
            return ""

    def __log(self, message: str) -> None:
        try:
            self.__lib.os.makedirs(self.__config_dir, exist_ok=True)
        except Exception:
            return
        ts = self.__now_iso() or "time"
        line = f"[{ts}] {str(message)}\n"
        try:
            with open(self.__log_path, "a", encoding="utf-8") as fp:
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
