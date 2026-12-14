"""Loopback OTLP/JSON collector for native agent exporters."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import socket
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from itertools import batched, islice

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from client import agy_hooks as spool
from client.otlp_spool import publish_lock
from client.paths import read_object, relay_port, relay_ports, relay_state_path
from protocol.otlp import (
    DEFAULT_MAX_RECORDS_PER_REQUEST,
    RETIRED_SERVICE_NAMES,
    codex_header_attributes,
    prepare_group,
    sanitize_record,
)

HOST = "127.0.0.1"
MAX_BODY = 16_000_000
SLOT_TIMEOUT = 30
BODY_TIMEOUT = 30
logger = logging.getLogger(__name__)
# One body parsed, stripped and spooled at a time: a 16 MB body expands to a few
# hundred MB, and any local process could otherwise exhaust the service's memory
# by posting several at once.
_PARSE_SLOT = threading.Semaphore(1)


def _encode(resource: dict, records: tuple, files: list[str]) -> int:
    """Bisect oversized chunks down to individual rejected records."""
    group = {"resource": resource, "scopeLogs": [{"logRecords": records}]}
    text = json.dumps({"resourceLogs": [group]}, separators=(",", ":"), allow_nan=False)
    if len(text.encode()) <= spool.OTLP_MAX_BYTES:
        files.append(text)
        return 0
    mid = len(records) // 2
    if not mid:
        return 1
    return _encode(resource, records[:mid], files) + _encode(
        resource, records[mid:], files
    )


def _export_batch(
    data: bytearray, headers: Mapping[str, str], bound: str
) -> JSONResponse:
    files: list[str] = []
    rejected = 0
    remaining = DEFAULT_MAX_RECORDS_PER_REQUEST
    try:
        codex = codex_header_attributes(headers)
        for group in json.loads(data).get("resourceLogs", []):
            service, session, records = prepare_group(group, codex)
            if service in RETIRED_SERVICE_NAMES:
                continue
            count = sum(
                len(scope.get("logRecords", [])) for scope in group.get("scopeLogs", [])
            )
            accepted = min(count, remaining)
            remaining -= accepted
            rejected += count - accepted
            if not accepted:
                continue
            resource = {
                "attributes": [
                    {"key": key, "value": {"stringValue": value}}
                    for key, value in (
                        ("service.name", service),
                        ("session.id", session),
                    )
                    if isinstance(value, str) and value
                ]
            }
            for batch in batched(
                map(sanitize_record, islice(records, accepted)), spool.OTLP_MAX_RECORDS
            ):
                rejected += _encode(resource, batch, files)
                if len(files) > spool.OTLP_MAX_FILES:
                    return JSONResponse({}, 503)
    except (
        ValueError,
        TypeError,
        AttributeError,
        RecursionError,
        KeyError,
        OverflowError,
    ):
        return JSONResponse({}, 400)
    if files:
        with publish_lock:
            if not spool._spool(
                spool.otlp_dir(), files, spool.OTLP_MAX_FILES, bound=bound
            ):
                return JSONResponse({}, 503)
    if rejected:
        return JSONResponse({"partialSuccess": {"rejectedLogRecords": rejected}})
    return JSONResponse({})


def _export(data: bytearray, headers: Mapping[str, str], bound: str) -> JSONResponse:
    """Strip and spool one body, holding the single parse slot meanwhile."""
    with _PARSE_SLOT:
        return _export_batch(data, headers, bound)


async def receive(request: Request) -> JSONResponse:
    port = request.scope["server"][1]
    if request.headers.get("host") not in (f"{HOST}:{port}", f"localhost:{port}"):
        return JSONResponse({}, 421)
    if request.method == "OPTIONS":
        return JSONResponse({})
    if (
        request.headers.get("content-type", "").partition(";")[0].strip().lower()
        != "application/json"
    ):
        return JSONResponse({}, 415)
    slots = request.app.state.body_slots
    try:
        async with asyncio.timeout(SLOT_TIMEOUT):
            await slots.acquire()
    except TimeoutError:
        return JSONResponse({}, 503)
    try:
        bound = await asyncio.to_thread(spool.binding)
        if not bound:
            return JSONResponse({}, 503)
        data = bytearray()
        try:
            async with asyncio.timeout(BODY_TIMEOUT):
                async for chunk in request.stream():
                    if len(data) + len(chunk) > MAX_BODY:
                        return JSONResponse({}, 413)
                    data.extend(chunk)
        except TimeoutError:
            return JSONResponse({}, 408, headers={"Connection": "close"})
        return await asyncio.to_thread(_export, data, request.headers, bound)
    finally:
        slots.release()


def create_app() -> Starlette:
    app = Starlette(routes=[Route("/v1/logs", receive, methods=["POST", "OPTIONS"])])
    app.state.body_slots = asyncio.Semaphore(4)
    return app


def answers(port: int) -> bool:
    # Always use loopback directly, even when HTTP_PROXY is configured.
    conn = HTTPConnection(HOST, port, timeout=0.5)
    try:
        state = read_object(relay_state_path()) or {}
        pid = state.get("pid")
        if state.get("port") != port or not isinstance(pid, int) or pid <= 0:
            return False
        os.kill(pid, 0)
        conn.request("OPTIONS", "/v1/logs")
        response = conn.getresponse()
        return response.status == 200
    except (HTTPException, OSError, ValueError, OverflowError):
        return False
    finally:
        conn.close()


@dataclass
class RelayHandle:
    server: uvicorn.Server
    thread: threading.Thread

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5)


def start_relay() -> RelayHandle | None:
    """Bind before handing the socket to uvicorn. Never take down the service."""
    from client.auth import save_private_object

    previous = relay_port()
    sock = None
    handle = None
    try:
        # A restarting service may still be releasing the previous socket.
        for attempt in range(11):
            try:
                sock = socket.create_server((HOST, previous))
                break
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE or attempt == 10:
                    sock = socket.create_server((HOST, 0))
                    break
                time.sleep(0.2)
        assert sock is not None
        port = sock.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(),
                # Each agent session keeps about one idle connection open.
                # Leave ample room for sessions while limiting sockets and
                # uvicorn's per-connection buffering for queued requests.
                limit_concurrency=64,
                access_log=False,
                log_config=None,
                ws="none",
            )
        )
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        thread.start()
        handle = RelayHandle(server, thread)
        deadline = time.monotonic() + 5
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        if not server.started:
            raise TimeoutError
        history = [old for old in relay_ports() if old != port][:7]
        save_private_object(
            relay_state_path(), {"port": port, "pid": os.getpid(), "history": history}
        )
    except Exception as exc:
        if handle is not None:
            handle.stop()
        if sock is not None:
            sock.close()
        logger.warning(
            "OTLP relay startup failed (%s, errno %s)",
            type(exc).__name__,
            getattr(exc, "errno", None),
        )
        return None
    if port != previous:
        logger.warning(
            "OTLP relay port changed to %d. Restart running agent sessions.", port
        )
    return handle
