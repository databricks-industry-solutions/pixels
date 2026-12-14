"""
Frame requests that wait for a progressive stream must not starve the gateway.

Tests cover:
- _FileStreamState.wait_for_frame / wait_event stop early when cancelled
- frame route pattern (setup and streaming on the frame limiter): more
  blocked frame requests than default AnyIO threads, the client cancels them,
  and a plain sync route (like QIDO) still answers at once and the frame
  threads are released
"""

# -- sys.path fix ----------------------------------------------------------
import sys
from pathlib import Path

_PROJECT_ROOT = str(Path(__file__).resolve().parents[2])
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)
_GATEWAY_APP = str(Path(__file__).resolve().parents[2] / "apps" / "dicom-web-gateway")
if _GATEWAY_APP not in sys.path:
    sys.path.insert(0, _GATEWAY_APP)
# --------------------------------------------------------------------------

import asyncio
import socket
import threading
import time
from contextlib import asynccontextmanager

import anyio
import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from utils.dicom_io import FrameRequestCancelled, _FileStreamState, wait_event
from utils.handlers import _wado


def test_wait_for_frame_stops_when_cancelled():
    state = _FileStreamState("/tmp/unused", 0)
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    t0 = time.monotonic()
    with pytest.raises(FrameRequestCancelled):
        state.wait_for_frame(0, timeout=30.0, cancel=cancel)
    assert time.monotonic() - t0 < 2.0


def test_wait_for_frame_without_cancel_still_returns_frame():
    state = _FileStreamState("/tmp/unused", 0)
    threading.Timer(0.2, lambda: state.publish_frame(0, {"frame_number": 0})).start()
    assert state.wait_for_frame(0, timeout=5.0) == {"frame_number": 0}


def test_wait_event_stops_when_cancelled():
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    t0 = time.monotonic()
    with pytest.raises(FrameRequestCancelled):
        wait_event(threading.Event(), 30.0, cancel)
    assert time.monotonic() - t0 < 2.0
    ready = threading.Event()
    ready.set()
    assert wait_event(ready, 1.0, None) is True


# ---------------------------------------------------------------------------
# End to end through uvicorn
# ---------------------------------------------------------------------------

_DEFAULT_TOKENS = 4
_FRAME_REQUESTS = 10  # more than the default limiter has threads


def _make_app(frame_tokens: int):
    blocked = {"now": 0}
    never = threading.Event()  # the stream never reaches the frame

    @asynccontextmanager
    async def lifespan(app):
        anyio.to_thread.current_default_thread_limiter().total_tokens = _DEFAULT_TOKENS
        _wado._frame_limiter = anyio.CapacityLimiter(frame_tokens)
        yield

    app = FastAPI(lifespan=lifespan)

    def frames_handler(n: int):  # like dicomweb_wado_instance_frames
        time.sleep(0.3)  # path / BOT / header lookups
        cancel = threading.Event()

        def generate():
            blocked["now"] += 1
            try:
                wait_event(never, 60.0, cancel)  # like state.wait_for_frame
            finally:
                blocked["now"] -= 1
            yield b"frame"

        return StreamingResponse(_wado._iterate_frames(generate(), cancel))

    @app.get("/frames/{n}")
    async def frames(n: int):  # like the gateway route in app.py
        return await anyio.to_thread.run_sync(frames_handler, n, limiter=_wado.frame_limiter())

    @app.get("/studies")
    def studies():  # sync like the QIDO route
        return {"ok": True}

    @app.get("/debug")
    async def debug():
        return {"blocked": blocked["now"], "frame_borrowed": _wado._frame_limiter.borrowed_tokens}

    return app


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server():
    old_limiter = _wado._frame_limiter
    port = _free_port()
    srv = uvicorn.Server(
        uvicorn.Config(_make_app(frame_tokens=8), port=port, log_level="warning", lifespan="on")
    )
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not srv.started and time.monotonic() < deadline:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    thread.join(timeout=10)
    _wado._frame_limiter = old_limiter


def test_cancelled_frame_requests_do_not_starve_other_routes(server):
    async def scenario():
        async with httpx.AsyncClient(timeout=30) as client:
            tasks = [
                asyncio.create_task(client.get(f"{server}/frames/{i}"))
                for i in range(_FRAME_REQUESTS)
            ]
            await asyncio.sleep(1.0)

            # While frames are blocked, a sync route still gets a thread
            t0 = time.perf_counter()
            assert (await client.get(f"{server}/studies")).status_code == 200
            while_blocked_s = time.perf_counter() - t0

            # The viewer cancels every pending frame load
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

            debug = {}
            for _ in range(40):
                await asyncio.sleep(0.1)
                debug = (await client.get(f"{server}/debug")).json()
                if debug["blocked"] == 0 and debug["frame_borrowed"] == 0:
                    break
            t0 = time.perf_counter()
            assert (await client.get(f"{server}/studies")).status_code == 200
            return while_blocked_s, time.perf_counter() - t0, debug

    while_blocked_s, after_cancel_s, debug = asyncio.run(scenario())
    assert while_blocked_s < 1.0
    assert after_cancel_s < 1.0
    assert debug == {"blocked": 0, "frame_borrowed": 0}


# ---------------------------------------------------------------------------
# Stalled Volumes streams
# ---------------------------------------------------------------------------


def test_volumes_calls_have_timeouts():
    import inspect

    from utils import dicom_io

    src = inspect.getsource(dicom_io)
    calls = src.count("_session.get(")  # also matches _prefetch_session.get(
    assert calls > 0
    assert src.count("timeout=_VOLUMES_TIMEOUT") == calls


def test_stalled_stream_fails_waiters_and_is_restarted(monkeypatch, tmp_path):
    from unittest.mock import MagicMock, patch

    from utils import dicom_io

    monkeypatch.setattr(dicom_io, "_STREAM_STALL_S", 0.5)
    hang = threading.Event()

    def stuck_body():
        hang.wait(10)  # Volumes stops sending bytes
        yield b""

    stuck = MagicMock(status_code=206)
    stuck.iter_content.return_value = stuck_body()
    db_file = MagicMock()
    db_file.to_api_url.return_value = "https://example.com/stuck.dcm"
    db_file.file_path = "/test/stuck.dcm"
    header = b"\x00" * 128 + b"DICM" + b"\xe0\x7f\x10\x00OB\x00\x00\xff\xff\xff\xff"
    header += b"\xfe\xff\x00\xe0\x00\x00\x00\x00"  # empty BOT item

    streamer = dicom_io.ProgressiveFileStreamer(cache_dir=str(tmp_path))
    try:
        with patch("utils.dicom_io._session") as session:
            session.get.return_value = stuck
            first = streamer.get_or_start_stream(
                "/test/stuck.dcm", "t", db_file, 132, 1, header, "1.2.840.10008.1.2.4.90"
            )
            t0 = time.monotonic()
            with pytest.raises(TimeoutError, match="stalled"):
                first.wait_for_frame(0, timeout=30.0)
            assert time.monotonic() - t0 < 5.0

            # The next request replaces the stalled stream instead of joining it
            second = streamer.get_or_start_stream(
                "/test/stuck.dcm", "t", db_file, 132, 1, header, "1.2.840.10008.1.2.4.90"
            )
            assert second is not first
            assert first.has_error
    finally:
        hang.set()
