"""Client releases advertised in device status replies."""

import logging
import threading
from time import monotonic

from sqlalchemy import delete, insert, select

from protocol.device_status import ClientVersions
from protocol.version import client_version, version_key

from .database import get_engine
from .database.models import ServerSetting

RECOMMENDED = "client.recommended_version"
MINIMUM = "client.min_version"
_KEYS = (RECOMMENDED, MINIMUM)


def _minimum_exceeds(recommended: str | None, minimum: str | None) -> bool:
    return (
        minimum is not None
        and recommended is not None
        and version_key(minimum) > version_key(recommended)
    )


def validate_versions(recommended: str | None, minimum: str | None) -> None:
    for key, value in ((RECOMMENDED, recommended), (MINIMUM, minimum)):
        if value is not None and client_version(value) is None:
            raise ValueError(f"{key} must be MAJOR.MINOR.PATCH")
    if _minimum_exceeds(recommended, minimum):
        raise ValueError(f"{MINIMUM} exceeds {RECOMMENDED}")


def write_versions(recommended: str | None, minimum: str | None) -> None:
    validate_versions(recommended, minimum)
    rows = [
        {"key": key, "value": value}
        for key, value in ((RECOMMENDED, recommended), (MINIMUM, minimum))
        if value is not None
    ]
    with get_engine().begin() as conn:
        conn.execute(delete(ServerSetting).where(ServerSetting.key.in_(_KEYS)))
        if rows:
            conn.execute(insert(ServerSetting), rows)


def read_versions() -> ClientVersions:
    query = select(ServerSetting.key, ServerSetting.value).where(
        ServerSetting.key.in_(_KEYS)
    )
    with get_engine().connect() as conn:
        values = {key: client_version(value) for key, value in conn.execute(query)}
    for key, version in values.items():
        if version is None:
            logging.warning("Ignoring invalid %s", key)
    if _minimum_exceeds(values.get(RECOMMENDED), values.get(MINIMUM)):
        logging.warning("Ignoring %s above %s", MINIMUM, RECOMMENDED)
        values.pop(MINIMUM)
    return ClientVersions(recommended=values.get(RECOMMENDED), min=values.get(MINIMUM))


_MAX_CACHE_AGE_SECONDS = 5 * 60
_cached: ClientVersions | None = None
_last_success = _next_read = _next_warning = _wait_until = 0.0
_lock = threading.Lock()
_reader: threading.Thread | None = None


def reset_cache() -> None:
    global _cached, _last_success, _reader, _next_read, _next_warning, _wait_until
    with _lock:
        _cached = _reader = None
        _last_success = _next_read = _next_warning = _wait_until = 0.0


def _refresh() -> None:
    global _cached, _last_success, _next_read
    try:
        started = monotonic()
        versions = read_versions()
    except Exception as exc:
        with _lock:
            if _reader is threading.current_thread():
                _next_read = monotonic() + 5
        logging.warning(
            "Could not read %s and %s (%s)", RECOMMENDED, MINIMUM, type(exc).__name__
        )
        return
    with _lock:
        if _reader is threading.current_thread():  # Ignore reads predating a reset.
            _cached = versions
            _last_success = started
            _next_read = started + 60


def _cached_at(now: float) -> ClientVersions | None:
    return _cached if now - _last_success < _MAX_CACHE_AGE_SECONDS else None


def cached_client_versions(*, wait: bool = True) -> ClientVersions | None:
    """Serve cached versions immediately. Cold callers share a 0.5 s wait per read.

    Other database calls in the status handler can still block.
    """
    global _reader, _next_warning, _wait_until
    with _lock:
        now = monotonic()
        if now < _next_read:
            return _cached_at(now)
        # A hung reader blocks further reads until restart. Once the cache
        # expires, callers get unknown versions even if the reader never returns.
        if _reader is None or not _reader.is_alive():
            _reader = threading.Thread(target=_refresh, daemon=True)
            _reader.start()
            _wait_until = now + 0.5
            _next_warning = max(_next_warning, _wait_until)
        reader = _reader
        timeout = max(0, _wait_until - now) if wait and _cached is None else 0
    if timeout:
        reader.join(timeout=timeout)
    with _lock:
        now = monotonic()
        if reader.is_alive() and now >= _next_warning:
            _next_warning = now + 60
            logging.warning("Client version refresh still in progress")
        return _cached_at(now)
