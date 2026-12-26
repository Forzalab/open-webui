"""Pure helpers for the Tito model (frozen per-chat system, status, self-check).

This module deliberately imports only the stdlib (``hashlib``) and the light
``open_webui.utils.chat_id`` module (uuid-only).  It must stay free of any DB,
config, or env imports so its functions remain unit-testable without a live app.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import stat
import tempfile
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from open_webui.utils.chat_id import is_temporary_chat_id

TITO_MODEL_ID = 'tito'
SNAPSHOT_HEADING = 'NHỮNG ĐIỀU TITO NHỚ VỀ ANH'
NO_MEMORIES_SENTINEL = '(chưa có ký ức nào)'
MEMORY_UNAVAILABLE_SENTINEL = '(memory unavailable this chat)'
TITO_MAX_TOKENS = 16000

FRESNO_TZ = ZoneInfo('America/Los_Angeles')
WEEKDAYS_VI = ('thứ hai', 'thứ ba', 'thứ tư', 'thứ năm', 'thứ sáu', 'thứ bảy', 'chủ nhật')
# Solar-calendar dates of lunar-calendar holidays in Vietnam (hard-coded, 2026-2030).
VN_LUNAR_HOLIDAYS = {
    'Tết Nguyên Đán': {
        2026: date(2026, 2, 17),
        2027: date(2027, 2, 6),
        2028: date(2028, 1, 26),
        2029: date(2029, 2, 13),
        2030: date(2030, 2, 3),
    },
    'Giỗ Tổ Hùng Vương': {
        2026: date(2026, 4, 26),
        2027: date(2027, 4, 16),
        2028: date(2028, 4, 4),
        2029: date(2029, 4, 23),
        2030: date(2030, 4, 12),
    },
    'Trung Thu': {
        2026: date(2026, 9, 25),
        2027: date(2027, 9, 15),
        2028: date(2028, 10, 3),
        2029: date(2029, 9, 22),
        2030: date(2030, 9, 12),
    },
}

# Orc O3 — Vietnamese error strings (exact text lives in KEY.md, not present here).
TITO_TEMP_CHAT_ERROR = 'Tito không hỗ trợ trò chuyện tạm thời. Vui lòng tạo một cuộc trò chuyện đã lưu.'
TITO_NO_CHAT_ERROR = 'Không tìm thấy cuộc trò chuyện. Vui lòng tạo cuộc trò chuyện mới.'

# Per-model profiles. 'tito' keeps the values above byte-for-byte; 'mimi' is the
# AI-friend sibling that shares the same stack (frozen system, memory, guard, tools).
TITO_PROFILES = {
    'tito': {
        'label': 'Tito',
        'snapshot_heading': SNAPSHOT_HEADING,
        'temp_chat_error': TITO_TEMP_CHAT_ERROR,
        'no_chat_error': TITO_NO_CHAT_ERROR,
    },
    'mimi': {
        'label': 'Mimi',
        'snapshot_heading': 'NHỮNG ĐIỀU MIMI NHỚ VỀ BẠN',
        'temp_chat_error': 'Mimi chưa hỗ trợ trò chuyện tạm thời. Bạn tạo một cuộc trò chuyện đã lưu nha.',
        'no_chat_error': 'Không tìm thấy cuộc trò chuyện. Bạn tạo cuộc trò chuyện mới nha.',
    },
}


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def tito_profile(model_or_id) -> dict | None:
    """Profile for a model dict or model id string; ``None`` for any non-Tito model."""
    if isinstance(model_or_id, dict):
        model_id = model_or_id.get('id')
    else:
        model_id = model_or_id
    if not isinstance(model_id, str):
        return None
    return TITO_PROFILES.get(model_id)


def is_tito_model(model: dict) -> bool:
    return bool(model) and tito_profile(model) is not None


def tito_model_tool_ids(model: dict | None) -> list[str]:
    """Tool ids attached to the Tito model row (meta.toolIds); [] if none."""
    info = (model or {}).get('info') or {}
    meta = info.get('meta') or (model or {}).get('meta') or {}
    ids = meta.get('toolIds') or []
    return [str(i) for i in ids if i]


def tito_features() -> dict:
    return {'memory': True}


def lock_background_tasks(tasks: dict) -> dict:
    return {'title_generation': True}


def tito_stream_options() -> dict:
    return {'include_usage': True}


def build_memory_snapshot(memories: list) -> str:
    rows = [memory for memory in (memories or []) if (getattr(memory, 'content', None) or '').strip()]
    if not rows:
        return NO_MEMORIES_SENTINEL

    def sort_key(memory):
        return (
            getattr(memory, 'path', None) or '',
            getattr(memory, 'content', None) or '',
            getattr(memory, 'id', None) or '',
        )

    lines = []
    for memory in sorted(rows, key=sort_key):
        path = getattr(memory, 'path', None)
        content = getattr(memory, 'content', None)
        lines.append(f'- {path}: {content}' if path else f'- {content}')
    return '\n'.join(lines)


def build_tito_blocks(prompt_raw: str | None, memories: list, heading: str = SNAPSHOT_HEADING) -> tuple[str, str]:
    block1 = prompt_raw or ''
    block2 = f'{heading}\n{build_memory_snapshot(memories)}'
    return block1, block2


def build_tito_blocks_unavailable(prompt_raw: str | None, heading: str = SNAPSHOT_HEADING) -> tuple[str, str]:
    block1 = prompt_raw or ''
    block2 = f'{heading}\n{MEMORY_UNAVAILABLE_SENTINEL}'
    return block1, block2


def freeze_tito_system(meta: dict, block1: str, block2: str) -> dict:
    meta = dict(meta or {})
    meta['tito_system'] = {
        'block1': block1,
        'block2': block2,
        'sha256': sha256_hex(join_tito_system(block1, block2)),
    }
    return meta


def drop_frozen_system(meta: dict) -> tuple[dict, bool]:
    """Return ``(new_meta, had)`` with only ``tito_system`` removed; the input is not mutated."""
    new_meta = dict(meta or {})
    had = new_meta.pop('tito_system', None) is not None
    return new_meta, had


def join_tito_system(block1: str, block2: str) -> str:
    """Single frozen system string; the pipe splits it on the first ``\\n\\n`` + SNAPSHOT_HEADING."""
    return f'{block1}\n\n{block2}'


def get_frozen_tito_system(meta: dict) -> str | None:
    blocks = get_frozen_tito_blocks(meta)
    if blocks is None:
        return None
    return join_tito_system(*blocks)


def get_frozen_tito_blocks(meta: dict) -> tuple[str, str] | None:
    frozen = (meta or {}).get('tito_system')
    if not isinstance(frozen, dict):
        return None
    block1 = frozen.get('block1')
    block2 = frozen.get('block2')
    if block1 is None or block2 is None:
        return None
    return block1, block2


def apply_frozen_system(messages: list[dict], frozen_system: str) -> list[dict]:
    kept = [
        message for message in messages if not (message.get('role') == 'system' and not message.get('mid_conversation'))
    ]
    return [{'role': 'system', 'content': frozen_system}, *kept]


def last_chat_gap_hours(now_epoch: int, candidates: list[int | None]) -> int | None:
    """Floor the elapsed hours since the newest candidate, or ``None`` with no candidate.

    Ignores ``None`` and ``0`` entries (no prior activity), takes the ``max`` of the
    rest, floors to whole hours, and never returns a negative value.
    """
    valid = [c for c in (candidates or []) if isinstance(c, int) and c > 0]
    if not valid:
        return None
    gap = max(0, int(now_epoch) - max(valid))
    return gap // 3600


def season_vi(month: int) -> str:
    """Northern-hemisphere season name in Vietnamese (3-5 xuân, 6-8 hạ, 9-11 thu, else đông)."""
    if month in (3, 4, 5):
        return 'mùa xuân'
    if month in (6, 7, 8):
        return 'mùa hạ'
    if month in (9, 10, 11):
        return 'mùa thu'
    return 'mùa đông'


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    next_month = date(year + (month == 12), month % 12 + 1, 1)
    last = next_month - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def us_holidays(year: int) -> list[tuple[date, str]]:
    """Rule-based US holidays (weekday = Mon 0 .. Sun 6)."""
    return [
        (date(year, 1, 1), 'New Year'),
        (_last_weekday(year, 5, 0), 'Memorial Day'),
        (date(year, 7, 4), 'Independence Day'),
        (_nth_weekday(year, 9, 0, 1), 'Labor Day'),
        (_nth_weekday(year, 11, 3, 4), 'Thanksgiving'),
        (date(year, 12, 25), 'Christmas'),
    ]


def vn_holidays(year: int) -> list[tuple[date, str]]:
    """Vietnamese holidays: hard-coded lunar dates (where the year is in the table) plus fixed 30/4 and 2/9."""
    out = [(dates[year], name) for name, dates in VN_LUNAR_HOLIDAYS.items() if year in dates]
    out.append((date(year, 4, 30), '30/4'))
    out.append((date(year, 9, 2), '2/9'))
    return out


def next_holidays(pool: list[tuple[date, str]], today: date, count: int = 2) -> list[tuple[date, str]]:
    return sorted(item for item in pool if item[0] >= today)[:count]


def _holiday_text(items: list[tuple[date, str]], today: date) -> str:
    return ', '.join(f'{name} {day:%d/%m} (còn {(day - today).days} ngày)' for day, name in items)


def build_time_lines(now: datetime) -> list[str]:
    """Computed time/season/holidays lines in Fresno (America/Los_Angeles) local time.

    A naive ``now`` is treated as UTC (guess: callers should pass an aware datetime).
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    local = now.astimezone(FRESNO_TZ)
    today = local.date()
    lines = [
        f'time: {WEEKDAYS_VI[local.weekday()]}, {local:%d/%m/%Y} {local:%H:%M} (giờ Fresno)',
        f'season: {season_vi(local.month)}',
    ]
    years = (today.year, today.year + 1)
    us_pool = [item for year in years for item in us_holidays(year)]
    vn_pool = [item for year in years for item in vn_holidays(year)]
    parts = []
    us_next = next_holidays(us_pool, today)
    vn_next = next_holidays(vn_pool, today)
    if us_next:
        parts.append(f'US: {_holiday_text(us_next, today)}')
    if vn_next:
        parts.append(f'VN: {_holiday_text(vn_next, today)}')
    if parts:
        lines.append(f'holidays: {"; ".join(parts)}')
    return lines


def has_stored_tito_status(messages: list[dict]) -> bool:
    """True when the newest user message already carries ``meta.tito_status`` (a replay)."""
    for message in reversed(messages or []):
        if message.get('role') == 'user':
            return bool((message.get('meta') or {}).get('tito_status'))
    return False


def build_tito_status(
    variables: dict, budget_counters=None, last_chat_gap_hours=None, now: datetime | None = None, weather=None
) -> str:
    variables = variables or {}
    lines = ['<context>']
    if variables.get('CURRENT_DATETIME'):
        lines.append(f'time: {variables["CURRENT_DATETIME"]}')
    elif now is not None:
        lines.extend(build_time_lines(now))
    if variables.get('CURRENT_TIMEZONE'):
        lines.append(f'timezone: {variables["CURRENT_TIMEZONE"]}')
    if variables.get('USER_LOCATION'):
        lines.append(f'location: {variables["USER_LOCATION"]}')
    if weather:
        lines.append(f'weather Fresno: {weather}')
    if last_chat_gap_hours is not None:
        lines.append(f'last chat: {last_chat_gap_hours}h ago')
    lines.append('</context>')
    return '\n'.join(lines)


def build_tito_status_message(status_text: str) -> dict:
    return {'role': 'system', 'content': status_text, 'mid_conversation': True}


def store_tito_status(message: dict, status_text: str) -> dict:
    meta = dict(message.get('meta') or {})
    meta['tito_status'] = status_text
    return {**message, 'meta': meta}


def expand_tito_status(messages: list[dict]) -> list[dict]:
    out = []
    for message in messages:
        out.append(message)
        if message.get('role') == 'user':
            status = (message.get('meta') or {}).get('tito_status')
            if status:
                out.append(build_tito_status_message(status))
    return out


def ensure_tito_status(messages: list[dict], status_text: str) -> tuple[list[dict], str | None]:
    """Attach the status to the newest user message, exactly once.

    Returns ``(messages, to_persist)``.  If the newest user message already carries
    ``meta.tito_status`` (regenerate / continue / tool-resume) the stored status is
    replayed (a status message is inserted only if ``expand_tito_status`` has not
    already done so) and ``to_persist`` is ``None``; the stored value is never
    overwritten.  Otherwise the new status is stored on the message and inserted,
    and ``to_persist`` is the text to write to the DB.
    """
    messages = list(messages)
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].get('role') != 'user':
            continue
        stored = (messages[i].get('meta') or {}).get('tito_status')
        if stored:
            nxt = messages[i + 1] if i + 1 < len(messages) else None
            if not (nxt and nxt.get('role') == 'system' and nxt.get('mid_conversation')):
                messages.insert(i + 1, build_tito_status_message(stored))
            return messages, None
        messages[i] = store_tito_status(messages[i], status_text)
        messages.insert(i + 1, build_tito_status_message(status_text))
        return messages, status_text
    return messages, None


def tito_chat_error(chat, chat_id: str, is_new_chat: bool = False, profile: dict | None = None) -> str | None:
    profile = profile or TITO_PROFILES[TITO_MODEL_ID]
    if is_temporary_chat_id(chat_id):
        return profile['temp_chat_error']
    if chat is None and not is_new_chat:
        return profile['no_chat_error']
    return None


def tito_memory_tool_names() -> list[str]:
    return [
        'search_memories',
        'list_memory_paths',
        'read_memory_path',
        'list_memories',
        'update_memory',
        'add_memory',
        'replace_memory_content',
        'delete_memory',
    ]


def tito_file_tool_names() -> list[str]:
    return [
        'list_chat_files',
        'query_chat_files',
        'grep_chat_files',
        'view_file',
        'display_file',
    ]


def tito_required_tool_names() -> list[str]:
    return tito_memory_tool_names() + tito_file_tool_names()


def tito_missing_tools(present_names) -> list[str]:
    present = set(present_names or [])
    return [name for name in tito_required_tool_names() if name not in present]


# To remove a tool on purpose: write its name (one per line) into `<path>.accept`, then restart.
def write_tools_file(path: str, payload: list[dict]) -> list[str]:
    """Write the tools file without ever dropping a tool in silence.

    Returns the messages to send; an empty list means all good. Raises if the
    write fails, leaving the old file as it was.
    """
    target = os.path.realpath(path)
    marker = f'{path}.accept'
    broken = ['tools file is broken, not touched']

    mode = 0o644
    owner = None
    old = []
    try:
        with open(target, 'rb') as fh:
            info = os.fstat(fh.fileno())
            mode = stat.S_IMODE(info.st_mode)
            owner = (info.st_uid, info.st_gid)
            raw = fh.read()
        if raw:
            old = json.loads(raw.decode('utf-8'))
    except FileNotFoundError:
        pass
    except (OSError, ValueError, RecursionError):
        return broken
    if not isinstance(old, list) or not all(isinstance(i, dict) and isinstance(i.get('name'), str) for i in old):
        return broken

    accepted = set()
    has_marker = os.path.exists(marker)
    if has_marker:
        with open(marker, encoding='utf-8-sig') as fh:
            accepted = {line.strip() for line in fh if line.strip()}

    present = {item['name'] for item in payload}
    gone = [item for item in old if item['name'] not in present]
    kept = [item for item in gone if item['name'] not in accepted]
    removed = [item['name'] for item in gone if item['name'] in accepted]
    new = payload + kept

    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target), prefix='.tools-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            if owner:
                try:
                    os.fchown(fh.fileno(), *owner)
                except OSError:
                    log.warning('Tito tools file: could not keep the old owner')
            os.fchmod(fh.fileno(), mode)
            json.dump(new, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        os.unlink(tmp)
        raise
    if has_marker:
        os.unlink(marker)

    messages = []
    if not old:
        names = ', '.join(item['name'] for item in new)
        messages.append(f'tools file was missing or empty, written new: {len(new)} tools: {names}')
    if kept:
        messages.append(f"lost tools kept in the file: {', '.join(item['name'] for item in kept)}")
    if removed:
        messages.append(f"removed on purpose: {', '.join(removed)}")
    return messages


def tito_model_checks(model: dict) -> list[str]:
    model = model or {}
    capabilities = model.get('info', {}).get('meta', {}).get('capabilities') or {}
    builtin_tools = model.get('info', {}).get('meta', {}).get('builtinTools') or {}
    fails = []
    if capabilities.get('memory') is False:
        fails.append('capabilities.memory disabled')
    if capabilities.get('file_upload') is False:
        fails.append('capabilities.file_upload disabled')
    if builtin_tools.get('memory') is False:
        fails.append('builtinTools.memory disabled')
    return fails


def tito_config_checks(config_values: dict) -> list[str]:
    config_values = config_values or {}
    fails = []
    for key in ('ENABLE_PERSISTENT_CONFIG', 'RAG_SYSTEM_CONTEXT', 'memories.system_context.enable'):
        if config_values.get(key):
            fails.append(f'{key} must be disabled')
    return fails


# --- Discord alerts: redacted + rate limited ---------------------------------

log = logging.getLogger(__name__)


def _tito_err(component: str, detail: str) -> str:
    """Log one TITO-ERR line and return its code. ``detail`` must already be redacted."""
    code = f'T{datetime.now(FRESNO_TZ):%H%M}-{secrets.token_hex(2)}'
    log.error('TITO-ERR %s %s %s', code, component, detail)
    return code


def _redacted_exc(e: BaseException) -> str:
    """Exception type plus message with any http(s) URL removed (URLs can carry webhook tokens)."""
    message = re.sub(r'https?://\S+', '<url>', str(e)).replace('\n', ' ')
    return f'{type(e).__name__} {message}'.strip()


NOTIFY_DEDUPE_SECONDS = 600  # identical message within 10 min is dropped
NOTIFY_MAX_PER_HOUR = 20  # global cap per rolling hour
_notify_last_sent: dict[str, float] = {}
_notify_sent_times: deque = deque()


def notify_rate_ok(message: str, now: float | None = None) -> bool:
    """In-process limiter: True (and records the send) if this alert may go out."""
    now = time.monotonic() if now is None else now
    while _notify_sent_times and now - _notify_sent_times[0] >= 3600:
        _notify_sent_times.popleft()
    for key in [k for k, t in _notify_last_sent.items() if now - t >= NOTIFY_DEDUPE_SECONDS]:
        del _notify_last_sent[key]
    if message in _notify_last_sent or len(_notify_sent_times) >= NOTIFY_MAX_PER_HOUR:
        return False
    _notify_last_sent[message] = now
    _notify_sent_times.append(now)
    return True


async def tito_notify(message: str, event_data: dict | None = None) -> None:
    """Best-effort Discord alert for Tito (env-gated, rate limited, never raises).

    Logs never carry the webhook URL: only the exception type is logged.
    """
    try:
        url = os.getenv('TITO_DISCORD_WEBHOOK', '')
        if not url:
            return
        if not notify_rate_ok(message):
            log.debug('Tito Discord notification dropped (rate limit)')
            return
        from open_webui.utils.webhook import post_webhook  # lazy: pulls config/env

        await post_webhook('open-webui', url, message, event_data or {})
    except BaseException as e:
        if not isinstance(e, Exception):
            raise
        log.debug('Tito Discord notification failed (%s)', type(e).__name__)
        _tito_err('discord_notify', _redacted_exc(e))
