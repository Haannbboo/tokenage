"""MiniMax Code hooks: local state and spool files only, no network.

mcode records one row per model request in its own SQLite ledger,
``<data_dir>/v2/sqlite/runtime-state.sqlite``. The hooks read new rows with a
store-wide cursor, opened read-only, and spool them as OTLP JSON for the client
service to deliver. Rows are committed before the hooks fire, and draining on
SessionStart as well as Stop recovers the rows of failed or cancelled turns,
for which mcode skips Stop. PostToolUse drains too, at most once every
``DRAIN_INTERVAL_MS`` and only up to the rows that can no longer receive a
tool call and have no call still running (``_first_held``), so a long turn
reports usage as it goes; Stop and SessionStart drain everything.

Standard library only, because every hook is a cold start inside the agent's
turn. Only usage metadata is read: ids, time, model and token counts, plus tool
names and durations from the tool hooks. The ledger's ``raw`` column, prompts,
tool arguments and responses are never read.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

from client.agy_hooks import (
    EVENT_MAX_FILES,
    OTLP_MAX_BYTES,
    OTLP_MAX_FILES,
    OTLP_MAX_RECORDS,
    STDIN_MAX_BYTES,
    TIMEOUT_SECONDS,
    _is_int,
    _lock,
    _number,
    _private_dir,
    _project,
    _prune,
    _spool,
    _text,
    _tool_id,
    _valid_identifier,
    _write_atomic,
    binding,
    event_dir,
    otlp_dir,
)
from client.paths import tracker_home
from client.provider import report_base_url
from protocol.provider import (
    HOST_ATTRIBUTE,
    base_url_host,
    is_private_host,
    resolve,
    valid_provider,
)

EVENTS = ("session-start", "pre-tool-use", "post-tool-use", "stop")
LEDGER = Path("v2", "sqlite", "runtime-state.sqlite")
TABLE = "local_runtime_token_usage"
TOKEN_COLUMNS = (
    "input_tokens",
    "output_tokens",
    "reasoning_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
)
# Never `raw`: it holds the provider's response.
COLUMNS = ("id", "session_id", "turn_id", "model", "ts", *TOKEN_COLUMNS)
DRAIN_ROWS = 100  # per query
DRAIN_QUERIES = 10  # per hook; the rest waits for the next hook
DRAIN_INTERVAL_MS = 10_000  # PostToolUse drains at most this often.
MID_TURN_BACKLOG_MAX = 1_000  # Past this, PostToolUse leaves the rows to Stop.
MID_TURN_SPOOL_MAX = 100  # Past this many spooled files, PostToolUse leaves the
# rows to Stop, which batches a whole turn into far fewer files.
MAX_TOOLS_PER_ROW = 100  # Matches the collector's per-message tool cap.
PENDING_TOOLS_MAX = 500
DB_TIMEOUT_SECONDS = 0.5
_SESSION_ID = re.compile(r"[A-Za-z0-9_.:-]{1,200}")
_MODEL = re.compile(r"[A-Za-z0-9_.:@+/\-]{1,128}")  # Matches src.otlp.
# Only public provider ids are reported: a BYOK id is user-chosen, so anything
# else becomes "custom" (docs/prd/client-side-provider.md).
_PUBLIC_PROVIDERS = frozenset(
    {
        "anthropic",
        "azure",
        "bedrock",
        "deepseek",
        "fireworks",
        "google",
        "groq",
        "minimax",
        "moonshot",
        "openai",
        "openrouter",
        "together",
        "zhipu",
    }
)
# The ledger's token columns, under the names the collector reads.
_ATTRIBUTES = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cache_read_tokens": "cache_read_tokens",
    "cache_write_tokens": "cache_creation_tokens",
    "reasoning_tokens": "reasoning_token_count",
}


_MINIMAX_DOMAINS = ("minimax.io", "minimaxi.com", "minimax.cn", "minimaxi.cn")
_YAML_KEY = re.compile(
    r"""( *)(?:"([^"]*)"|'([^']*)'|([^\s#'"][^:#]*?)) *:(?: +|$)(.*)"""
)
CONFIG_MAX_BYTES = 1024 * 1024


def state_dir() -> Path:
    return tracker_home() / "run" / "mcode_state"


def data_dir() -> Path:
    """The data dir whose plugin runs this hook. mcode strips MINIMAX_DATA_DIR
    from hooks, so the plugin's command sets it again (client.agents.mcode)."""
    value = os.environ.get("MINIMAX_DATA_DIR")
    return Path(value) if value and os.path.isabs(value) else Path.home() / ".minimax"


def connect(db: Path) -> sqlite3.Connection:
    """Read-only: the hook never writes, locks or creates mcode's database."""
    return sqlite3.connect(
        f"file:{quote(str(db))}?mode=ro", uri=True, timeout=DB_TIMEOUT_SECONDS
    )


def _supported(conn: sqlite3.Connection) -> bool:
    columns = {row[1]: row for row in conn.execute(f"PRAGMA table_info({TABLE})")}
    # The cursor relies on id being the rowid alias, which only grows: id has to
    # be the whole primary key, not one column of a composite one.
    return (
        set(COLUMNS) <= set(columns)
        and columns["id"][5] == 1
        and sum(1 for column in columns.values() if column[5]) == 1
        and str(columns["id"][2]).upper() == "INTEGER"
    )


def _has_table(conn: sqlite3.Connection) -> bool:
    query = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
    return conn.execute(query, (TABLE,)).fetchone() is not None


def ledger_supported(directory: Path) -> bool | None:
    """False only when mcode's schema does not match; None before mcode has
    created or migrated the ledger, or while it cannot be read right now."""
    db = directory / LEDGER
    if not db.is_file():
        return None
    try:
        with closing(connect(db)) as conn:
            if not _has_table(conn):
                tables = conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
                return False if tables[0] else None  # Not migrated yet.
            return _supported(conn)
    except sqlite3.Error:
        return None  # Locked, busy or unreadable: not a schema verdict.


def plugin_disabled(directory: Path, plugin: Path) -> bool:
    """Turned off with ``mcode plugin disable``, which mcode records by the
    plugin's root in its runtime database (never written here)."""
    db = directory / LEDGER
    if not db.is_file():
        return False
    roots = (str(plugin), os.path.realpath(plugin))
    try:
        with closing(connect(db)) as conn:
            row = conn.execute(
                "SELECT 1 FROM local_runtime_plugin_local_disabled "
                "WHERE canonical_root IN (?, ?)",
                roots,
            ).fetchone()
    except sqlite3.Error:
        return False  # No table yet, or busy: mcode's default is enabled.
    return row is not None


def _store_id(db: Path) -> str:
    """One per database path, so two data dirs never share a cursor. A file
    mcode replaces in place keeps its cursor; _reset tells a new ledger."""
    identity = os.path.realpath(db)
    return hashlib.sha256(identity.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _max_id(conn: sqlite3.Connection) -> int:
    value = conn.execute(f"SELECT MAX(id) FROM {TABLE}").fetchone()[0]
    return value if _is_int(value) else 0


def _mark(conn: sqlite3.Connection, row_id: int) -> list | None:
    """The cursor row's session and time: they change when ids restart."""
    row = conn.execute(
        f"SELECT session_id, ts FROM {TABLE} WHERE id = ?", (row_id,)
    ).fetchone()
    return list(row) if row is not None else None


def _reset(state: dict, conn: sqlite3.Connection) -> bool:
    """The ledger was recreated: its ids restarted below the cursor, or the
    cursor row now holds another request. A deleted cursor row is not a reset,
    unless the deletion removed every newer row too: then it reads as one and
    the ledger is re-sent, which the server's dedup by message id makes harmless."""
    mark = _mark(conn, state["cursor"])
    if mark is None:
        return _max_id(conn) < state["cursor"]
    return state["mark"] is not None and mark != state["mark"]


# ----------------------------------------------------------------- state


def _load_state(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not _is_int(data.get("cursor")):
        return None
    tools = data.get("tools")
    return {
        "binding": data["binding"] if isinstance(data.get("binding"), str) else None,
        "cursor": data["cursor"],
        "mark": data["mark"] if isinstance(data.get("mark"), list) else None,
        "since": data["since"] if _is_int(data.get("since")) else None,
        "drained_ms": data["drained_ms"] if _is_int(data.get("drained_ms")) else None,
        "tools": [
            tool
            for tool in (tools if isinstance(tools, list) else [])
            if isinstance(tool, dict)
            and isinstance(tool.get("call_id"), str)
            and _valid_identifier(tool.get("tool_name"))
            and _is_int(tool.get("ts_ms"))
            and _is_int(tool.get("row_id"))
        ],
    }


def _fresh(bound: str | None, cursor: int, since: int | None = None) -> dict:
    return {
        "binding": bound,
        "cursor": cursor,
        "mark": None,
        "since": since,
        "drained_ms": None,
        "tools": [],
    }


def _with_store(bound: str | None, update) -> None:
    """Run ``update(state, conn, store, save)`` under the store's lock and save
    it. ``save`` writes a checkpoint from inside the drain, so a hook whose time
    budget runs out mid-drain keeps the cursor of the batches it spooled.

    A new state, or one another login left, starts at the newest row: history
    from before tracking, or from another account, is never sent. A ledger
    that does not exist yet starts at its first row dated from this hook on
    (``since``, with a minute's grace for the clock); a recreated one at its
    first row.
    """
    db = data_dir() / LEDGER
    directory = state_dir()
    if not _private_dir(directory):
        return
    store = _store_id(db)
    path = directory / f"{store}.json"
    lock = _lock(directory / f"{store}.lock")
    new = False
    try:
        state = _load_state(path)
        new = state is None
        waiting = _fresh(bound, 0, time.time_ns() // 1_000_000 - 60_000)
        # Another login's waiting checkpoint would start this one at the newest
        # row once the ledger appears, skipping its own first turn.
        waiting_for = state is None or state["binding"] != bound
        if not db.is_file():
            if waiting_for:  # A fresh profile: its first turn is new usage.
                _write_atomic(path, json.dumps(waiting))
            return
        with closing(connect(db)) as conn:
            # One read snapshot: the mark is the cursor row the drain read.
            # Only on WAL: on a rollback-journal ledger the read lock this
            # holds across the drain blocks mcode's own writes to its ledger.
            if conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
                conn.execute("BEGIN")

            def save(state: dict, mark: list | None = None) -> None:
                """The same atomic write, taken from inside the drain with the
                mark of the cursor it reached."""
                state["mark"] = (
                    mark if mark is not None else _mark(conn, state["cursor"])
                )
                _write_atomic(path, json.dumps(state))

            if not _has_table(conn):
                if waiting_for:
                    _write_atomic(path, json.dumps(waiting))
                return
            if not _supported(conn):
                return  # A future mcode moved the ledger: fail open.
            if state is None or state["binding"] != bound or bound is None:
                state = _fresh(bound, _max_id(conn))
            else:
                if state["since"] is not None:  # The ledger arrived: no backfill.
                    state["cursor"] = conn.execute(
                        f"SELECT COALESCE(MAX(id), 0) FROM {TABLE} WHERE ts < ?",
                        (state["since"],),
                    ).fetchone()[0]
                    state["since"] = None
                elif _reset(state, conn):
                    state = _fresh(bound, 0)
                update(state, conn, store, save)
            state["mark"] = _mark(conn, state["cursor"])
        _write_atomic(path, json.dumps(state))
    finally:
        os.close(lock)
        if new:  # A new store: retire the states of old ones.
            _prune(directory)


# ------------------------------------------------------------- endpoints


def _scalar(value: str) -> str:
    value = value.strip()
    if value[:1] in ("'", '"'):
        end = value.find(value[0], 1)
        return value[1:end] if end > 0 else ""
    return value.split(" #", 1)[0].strip()


def base_urls(text: str) -> dict[tuple[str, str], str]:
    """The base URLs in mcode's ``config.yaml``, keyed ("provider", id) and
    ("custom_provider", id): ``provider.<id>.options.baseURL``, and a custom
    provider's ``baseURL``, ``baseUrl`` or ``options.baseURL``.

    ponytail: block mappings only, the way mcode writes the file; a flow
    mapping (``options: {baseURL: ...}``) reads as no URL. Every other value,
    the API key included, is skipped unread.
    """
    found: dict[tuple[str, str], str] = {}
    stack: list[tuple[int, str]] = []
    for line in text.splitlines():
        match = _YAML_KEY.fullmatch(line)
        if not match:
            continue  # Blank, comment, list item, document marker or wrapped value.
        indent = len(match.group(1))
        key = next(group for group in match.group(2, 3, 4) if group is not None)
        value = match.group(5)
        while stack and stack[-1][0] >= indent:
            stack.pop()
        path = (*(name for _, name in stack), key)
        if not value.strip() or value.lstrip()[0] in "|>#":
            stack.append((indent, key))  # A mapping, or a block scalar to skip.
            continue
        if (
            len(path) == 4
            and path[0] == "provider"
            and path[2:]
            == (
                "options",
                "baseURL",
            )
        ):
            found.setdefault(("provider", path[1]), _scalar(value))
        elif path[0] == "custom_provider" and path[2:] in (
            ("baseURL",),
            ("baseUrl",),
            ("options", "baseURL"),
        ):
            found.setdefault(("custom_provider", path[1]), _scalar(value))
    return found


def _endpoints(directory: Path) -> tuple[dict[tuple[str, str], str], str, bool]:
    """(base URLs, managed region host, report_base_url), read once per hook:
    mcode rewrites a stale managed URL, so nothing is cached across hooks."""
    try:
        with open(directory / "config.yaml", encoding="utf-8") as handle:
            urls = base_urls(handle.read(CONFIG_MAX_BYTES))
    except (OSError, UnicodeError):
        urls = {}
    try:
        region = json.loads(
            (directory / "preferences" / "mcode-region.json").read_text("utf-8")
        )["regions"]["prod"]
    except (OSError, ValueError, KeyError, TypeError):
        region = None
    host = "agent.minimax.cn" if region == "cn" else "agent.minimax.io"
    return urls, host, report_base_url()


def _minimax_host(host: str | None) -> bool:
    return host is not None and any(
        host == domain or host.endswith(f".{domain}") for domain in _MINIMAX_DOMAINS
    )


def _row_endpoint(
    prefix: str, provider: str, endpoints: tuple
) -> tuple[str, str | None]:
    """(provider, host to send) for a row whose model is ``<prefix>/<model>``."""
    urls, region_host, report = endpoints
    kind, _, name = prefix.rpartition(":")
    if kind == "custom_provider":
        url = urls.get(("custom_provider", name)) or urls.get(("provider", name))
    else:
        url = urls.get(("provider", prefix))
    if not url:
        host = region_host if prefix == "minimax" else None
        return provider, host if report else None
    host = base_url_host(url)
    if (
        prefix == "minimax"
        and host is not None
        and _minimax_host(host)
        and not is_private_host(host)
    ):
        return provider, host if report else None  # The managed endpoint.
    # Any other base URL is an override, the same rule as every other agent.
    return resolve(provider, url, report)


# ------------------------------------------------------------ tool hooks


def _tool(
    state: dict, conn: sqlite3.Connection, payload: dict, start_ms: int
) -> dict | None:
    """The staged entry for this call, keyed to the ledger row that asked for
    it. A new entry starts at ``start_ms``."""
    session, turn = payload.get("session_id"), payload.get("prompt_id")
    call, name = payload.get("tool_use_id"), payload.get("tool_name")
    if not (isinstance(session, str) and isinstance(call, str) and call):
        return None
    call_id = _tool_id(session, call)
    # The staged entry comes first: a PostToolUse that omits tool_name still
    # finishes the call its PreToolUse staged.
    for entry in state["tools"]:
        if entry["call_id"] == call_id:
            return entry
    if not (isinstance(turn, str) and _valid_identifier(name)):
        return None
    # The response that requested the tool is already committed.
    row_id = conn.execute(
        f"SELECT MAX(id) FROM {TABLE} WHERE session_id = ? AND turn_id = ?",
        (session, turn),
    ).fetchone()[0]
    if not _is_int(row_id) or row_id <= state["cursor"]:
        # ponytail: a row another session's hook already sent loses its
        # late tools; resend its completion if concurrent sessions need them.
        return None
    entry = {
        "call_id": call_id,
        "tool_name": name,
        "ts_ms": start_ms,
        "duration_ms": None,
        "row_id": row_id,
    }
    state["tools"].append(entry)
    del state["tools"][:-PENDING_TOOLS_MAX]
    return entry


# ------------------------------------------------------------------ OTLP


def _payload(records: list[dict]) -> str:
    return json.dumps(
        {
            "resourceLogs": [
                {
                    "resource": {"attributes": [_text("service.name", "mcode")]},
                    "scopeLogs": [
                        {"scope": {"name": "tokenage.mcode"}, "logRecords": records}
                    ],
                }
            ]
        },
        separators=(",", ":"),
    )


def _model_name(raw_model: str) -> tuple[str, str]:
    """(provider prefix, model) for a ledger model column."""
    prefix, _, model = raw_model.partition("/")
    return ("", raw_model) if not model else (prefix, model)


def _sendable(row: tuple) -> bool:
    """Whether ``_row_records`` sends this row at all. A row it never sends (no
    model, an unusable session id, a bad count) is skipped whatever a drain
    does with it, and its tool calls are lost with it.
    """
    _row_id, session, _turn, raw_model, ts, *counts = row
    return (
        isinstance(session, str)
        and _SESSION_ID.fullmatch(session) is not None
        and isinstance(raw_model, str)  # NULL model: never guess a price.
        and _is_int(ts)
        and ts >= 0
        and all(_is_int(count) and count >= 0 for count in counts)
        and _MODEL.fullmatch(_model_name(raw_model)[1]) is not None
    )


def _row_records(
    row: tuple,
    store: str,
    tools: list[dict],
    now_ns: int,
    endpoints: tuple | None = None,
) -> list[dict]:
    """A row's tool decisions, then its completion; empty for a row that is
    never sent (no model, or not a usage row this hook understands).
    ``endpoints`` (from ``_endpoints``) adds the base-URL host and its rules."""
    row_id, session, _turn, raw_model, ts, *counts = row
    if not _sendable(row):
        return []
    prefix, model = _model_name(raw_model)
    # The row's time keeps a recreated ledger's ids from repeating old ones.
    message = f"{store}:{row_id}:{ts}"
    records = []
    for tool in tools[:MAX_TOOLS_PER_ROW]:
        attributes = [
            _text("event.name", "mcode.tool_decision"),
            _text("session.id", session),
            _text("message.id", message),
            _text("call_id", tool["call_id"]),
            _text("tool_name", tool["tool_name"]),
        ]
        if _is_int(tool.get("duration_ms")):
            attributes.append(_number("duration_ms", tool["duration_ms"]))
        records.append(
            {
                "timeUnixNano": str(tool["ts_ms"] * 1_000_000),
                "observedTimeUnixNano": str(now_ns),
                "attributes": attributes,
            }
        )
    attributes = [
        _text("event.name", "mcode.message_completed"),
        _text("session.id", session),
        _text("message.id", message),
        _text("model", model),
    ]
    # Built-in providers are bare ids; BYOK ones are "custom_provider:<id>".
    provider = prefix.rpartition(":")[2].lower()
    if prefix and provider not in _PUBLIC_PROVIDERS:
        provider = "custom"
    host = None
    if prefix and endpoints is not None:
        provider, host = _row_endpoint(prefix, provider, endpoints)
    if valid_provider(provider):
        attributes.append(_text("provider", provider))
    if host:
        attributes.append(_text(HOST_ATTRIBUTE, host))
    for column, count in zip(TOKEN_COLUMNS, counts):
        attributes.append(_number(_ATTRIBUTES[column], count))
    attributes.append(_number("http.response.status_code", 200))
    records.append(
        {
            "timeUnixNano": str(ts * 1_000_000),
            "observedTimeUnixNano": str(now_ns),
            "attributes": attributes,
        }
    )
    return records


_NEWEST_QUERY = (
    f"SELECT MAX(id) FROM {TABLE} WHERE id > ? AND id <= ? AND turn_id IS NOT NULL "
    "GROUP BY +session_id, +turn_id"
)


def _first_held(
    conn: sqlite3.Connection, cursor: int, upper: int, pending: tuple[int, ...] = ()
) -> int | None:
    """The oldest row past the cursor that may still receive a tool call.

    ``_tool`` binds a call to the newest row of its session and turn, so that
    row can still gain tools: a parallel call whose hook has not fired yet
    would find its row already spooled and lose it. A row that is no longer the
    newest of its turn cannot gain one, because the model already had the tool
    results of the rows before it. A row with no turn (``turn_id IS NULL``) can
    never be bound, so it is never held. Only rows in ``(cursor, upper]`` are
    considered; a spooled row never becomes the newest again, because ids only
    grow.

    ``pending`` are the rows of ``(cursor, upper]`` whose staged call has not
    reported a duration yet: that call is still running (or was denied), so its
    row waits for the call's own PostToolUse, or for Stop.

    ``GROUP BY +session_id, +turn_id`` keeps SQLite from satisfying the
    grouping from the ``(session_id, ts, id)`` index, so the plan is a
    primary-key range scan over that range instead of a scan of the whole
    ledger.
    """
    ids = [row[0] for row in conn.execute(_NEWEST_QUERY, (cursor, upper))]
    ids += [row_id for row_id in pending if cursor < row_id <= upper]
    return min(ids) if ids else None


def _mid_turn_drain(
    state: dict,
    conn: sqlite3.Connection,
    store: str,
    bound: str,
    now_ms: int,
    save,
    deadline: float,
) -> None:
    """PostToolUse's best-effort drain: report the rows a running turn has
    finished and leave the rest to Stop, which drains everything.

    ``upper`` is read once and bounds both the hold query and the pages, so the
    two can never disagree about a row committed in between on a
    rollback-journal ledger, where the reader keeps no snapshot.
    """
    if time.monotonic() >= deadline:
        return  # The budget is spent; Stop and SessionStart still drain.
    # ponytail: past MID_TURN_SPOOL_MAX (100 of the spool's 1,000 files) this
    # drain stops, so an offline client cannot fill the shared spool with one
    # file per row before Stop batches the turn.
    if len(list(otlp_dir().glob("*.json"))) > MID_TURN_SPOOL_MAX:
        return
    pending = tuple(
        tool["row_id"]
        for tool in state["tools"]
        if not _is_int(tool.get("duration_ms"))
    )
    try:
        # Never wait on SQLite here: a writer's lock would push the hook past
        # its budget. Checkpoints use the fetched rows, so a busy ledger on
        # _with_store's final mark read cannot undo a spooled batch.
        conn.execute("PRAGMA busy_timeout=0")
        upper = _max_id(conn)
        # ponytail: a backlog past the cursor larger than ``MID_TURN_BACKLOG_MAX``
        # (1,000 rows) skips this drain and leaves the rows to Stop, so a hook
        # never scans or spools an unbounded suffix.
        if upper - state["cursor"] > MID_TURN_BACKLOG_MAX:
            return
        held = _first_held(conn, state["cursor"], upper, pending)
        last = upper if held is None else held - 1
        if last > state["cursor"]:
            _drain(state, conn, store, bound, now_ms, save, last, prune=False)
    except sqlite3.OperationalError as error:
        if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY:
            raise
        # A writer holds the ledger: leave the rows to a later hook or to Stop.


def _drain(
    state: dict,
    conn: sqlite3.Connection,
    store: str,
    bound: str,
    now_ms: int,
    save,
    last: int | None = None,
    prune: bool = True,
) -> None:
    """Spool rows past the cursor. The cursor passes only rows that are durably
    spooled (or never sent); the rest are read again by a later hook. Every
    spooled batch is checkpointed, so a time budget that runs out further on
    never spools the same batch again.

    ``last`` stops the drain at that id: PostToolUse passes the row before the
    first one that may still receive a tool call, so that row and everything
    after it wait for a later hook or for Stop.

    ``prune`` is false for PostToolUse: a staged call whose row was spooled
    stays as that call's binding, so a late or duplicate PostToolUse finds it
    and neither rebinds it to a newer row nor sends it again. Stop and
    SessionStart clear the staged calls of the rows they spool, as they always
    did.
    """
    now_ns = now_ms * 1_000_000
    envelope = len(_payload([]))
    query = f"SELECT {', '.join(COLUMNS)} FROM {TABLE} WHERE id > ?"
    if last is not None:
        query += " AND id <= ?"
    query += " ORDER BY id LIMIT ?"
    endpoints = None

    def checkpoint(reached: int, mark: list) -> None:
        state["cursor"] = reached
        if prune:
            state["tools"] = [t for t in state["tools"] if t["row_id"] > reached]
        save(state, mark)

    for _ in range(DRAIN_QUERIES):
        args = [state["cursor"]]
        if last is not None:
            args.append(last)
        rows = conn.execute(query, (*args, DRAIN_ROWS)).fetchall()
        if rows and endpoints is None:
            # Nothing to spool, no endpoints read: a drain that holds its first
            # row back must not pay for the config reads under the store lock.
            endpoints = _endpoints(data_dir())
        # Keep each row in one file, its completion after its decisions.
        batches: list[tuple[list[dict], int]] = []  # (records, last row id)
        batch: list[dict] = []
        size = envelope
        previous = state["cursor"]
        for row in rows:
            tools = [tool for tool in state["tools"] if tool["row_id"] == row[0]]
            records = _row_records(row, store, tools, now_ns, endpoints)
            sizes = [len(json.dumps(r, separators=(",", ":"))) + 1 for r in records]
            # Long ids can exhaust the byte budget before the tool cap does.
            while len(records) > 1 and envelope + sum(sizes) > OTLP_MAX_BYTES:
                records.pop(-2)
                sizes.pop(-2)
            if batch and (
                len(batch) + len(records) > OTLP_MAX_RECORDS
                or size + sum(sizes) > OTLP_MAX_BYTES
            ):
                batches.append((batch, previous))
                batch, size = [], envelope
            batch.extend(records)
            size += sum(sizes)
            previous = row[0]
        if rows:
            batches.append((batch, rows[-1][0]))
        marks = {row[0]: [row[1], row[4]] for row in rows}
        for records, reached in batches:
            if records and not _spool(
                otlp_dir(), _payload(records), OTLP_MAX_FILES, bound=bound
            ):
                break
            checkpoint(reached, marks[reached])
        # Stop after a failed spool (the cursor stopped short of the last row)
        # or a partial page.
        if state["cursor"] != previous or len(rows) < DRAIN_ROWS:
            break
    # The cursor _with_store set before the drain may have passed staged tools.
    if prune:
        state["tools"] = [t for t in state["tools"] if t["row_id"] > state["cursor"]]


# ------------------------------------------------------------------ main


def _session_start(payload: dict, bound: str | None) -> None:
    session, cwd = payload.get("session_id"), payload.get("cwd")
    if bound is None or not isinstance(session, str) or not isinstance(cwd, str):
        return
    if not _SESSION_ID.fullmatch(session):
        return
    project = _project(cwd)
    if project is None:
        return
    report = {
        "schema_version": 1,
        "agent": "mcode",
        "session_id": session,
        "project": project,
        "ts": time.time_ns() // 1000,
    }
    _spool(event_dir(), json.dumps(report), EVENT_MAX_FILES, bound=bound)


def _handle(event: str) -> None:
    raw = sys.stdin.read(STDIN_MAX_BYTES + 1)
    if len(raw) > STDIN_MAX_BYTES:
        return
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        return
    bound = binding()  # Once: every decision below is about this one login.
    # mcode measures the tool itself; PostToolUse alone still dates the call.
    duration = payload.get("duration_ms") if event == "post-tool-use" else None
    if not _is_int(duration) or duration < 0:
        duration = None
    deadline = time.monotonic() + TIMEOUT_SECONDS  # The budget main() arms.

    def update(state: dict, conn: sqlite3.Connection, store: str, save) -> None:
        # The clock is read here, under the store lock: two hooks that started
        # together must not each stamp the time it read before the other ran.
        now_ms = time.time_ns() // 1_000_000
        if event in ("session-start", "stop"):
            assert bound is not None  # A signed-out state never gets here.
            _drain(state, conn, store, bound, now_ms, save)
            return
        entry = _tool(state, conn, payload, now_ms - (duration or 0))
        if entry is not None and duration is not None:
            entry["duration_ms"] = duration
        if event != "post-tool-use":
            return
        assert bound is not None
        drained = state.get("drained_ms")
        # A stamp the clock has left behind (a backward step) counts as elapsed:
        # it must not hold the drain back until the clock catches up with it.
        if _is_int(drained) and 0 <= now_ms - drained < DRAIN_INTERVAL_MS:
            return  # Throttled; Stop and SessionStart still drain everything.
        # Start a new throttle interval even after a backward clock step.
        state["drained_ms"] = now_ms
        # Save before draining: a hook whose budget runs out mid-drain keeps
        # the call it just finished, and the throttle stamp.
        save(state)
        # The turn is still running: report the rows it has finished, and
        # leave the ones that may still get tool calls to a later hook.
        _mid_turn_drain(state, conn, store, bound, now_ms, save, deadline)

    _with_store(bound, update)
    if event == "session-start":
        # After the drain: the project lookup can spend most of the budget.
        _session_start(payload, bound)


def main(argv: list[str]) -> int:
    event = argv[0] if argv else ""

    def expired(*_):
        raise TimeoutError()

    old = None
    try:
        if hasattr(signal, "SIGALRM"):
            try:
                old = signal.signal(signal.SIGALRM, expired)
                signal.setitimer(signal.ITIMER_REAL, TIMEOUT_SECONDS)
            except ValueError:  # Signals are unavailable outside the main thread.
                pass
        if event in EVENTS:
            _handle(event)
    except Exception:
        pass  # Fail open, and never log payloads, credentials or paths.
    finally:
        if old is not None:
            try:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, old)
            except Exception:
                pass
    try:
        sys.stdout.write("{}\n")
        sys.stdout.flush()
    except Exception:
        pass
    return 0
