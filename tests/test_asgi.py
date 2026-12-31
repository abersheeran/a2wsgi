import asyncio
import concurrent.futures
import gc
import logging
import os
import subprocess
import sys
import textwrap
import threading
import warnings
import weakref
from collections import Counter
from typing import Optional, Tuple
from unittest.mock import patch

import httpx
import pytest

from a2wsgi.asgi import ASGIMiddleware, build_scope


def _start_custom_loop() -> Tuple[asyncio.AbstractEventLoop, threading.Thread]:
    loop = asyncio.new_event_loop()
    ready = threading.Event()
    loop.call_soon(ready.set)
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    assert ready.wait(timeout=5)
    return loop, thread


def _stop_and_close_loop(
    loop: asyncio.AbstractEventLoop,
    thread: Optional[threading.Thread] = None,
) -> None:
    if not loop.is_closed():
        if loop.is_running() or (thread is not None and thread.is_alive()):
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
        if thread is not None:
            thread.join(timeout=5)
            assert not thread.is_alive()
        if not loop.is_closed() and not loop.is_running():
            loop.close()


def _cleanup_middleware_loop(app: ASGIMiddleware) -> None:
    state = app._loop_state
    if state is not None:
        loop, thread, _, _ = state
        _stop_and_close_loop(loop, thread)


def _run_fork_script(script: str) -> subprocess.CompletedProcess:
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = os.environ.copy()
    existing_pythonpath = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        repo_root
        if not existing_pythonpath
        else f"{repo_root}{os.pathsep}{existing_pythonpath}"
    )
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )


async def hello_world(scope, receive, send):
    assert scope["type"] == "http"
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [
                [b"content-type", b"text/plain"],
                [b"content-length", b"13"],
            ],
        }
    )
    await send({"type": "http.response.body", "body": b"Hello, world!"})


async def echo_body(scope, receive, send):
    assert scope["type"] == "http"
    body = b""
    more_body = True
    while more_body:
        msg = await receive()
        body += msg.get("body", b"")
        more_body = msg.get("more_body", False)
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [
                (b"content-type", b"text/plain"),
                (b"Content-Length", str(len(body)).encode("latin1")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


async def raise_exception(scope, receive, send):
    raise RuntimeError("Something went wrong")


async def background_tasks(scope, receive, send):
    await hello_world(scope, receive, send)
    await asyncio.sleep(10)


async def concurrent_rw(scope, receive, send):
    async def listen_for_disconnect() -> None:
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                break

    async def stream_response() -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [],
            }
        )
        for chunk in range(10):
            await send(
                {
                    "type": "http.response.body",
                    "body": chunk.to_bytes(4, "big"),
                    "more_body": True,
                }
            )

        await send({"type": "http.response.body", "body": b"", "more_body": False})

    done, pending = await asyncio.wait(
        [
            asyncio.create_task(listen_for_disconnect()),
            asyncio.create_task(stream_response()),
        ],
        return_when=asyncio.ALL_COMPLETED,
    )
    [task.cancel() for task in pending]
    [task.result() for task in done]


def test_asgi_get():
    app = ASGIMiddleware(hello_world)
    with httpx.Client(
        transport=httpx.WSGITransport(app=app), base_url="http://testserver:80"
    ) as client:
        response = client.get("/")
        assert response.status_code == 200
        assert response.text == "Hello, world!"


@pytest.mark.asyncio
async def test_asgi_response_start_without_headers():
    async def empty_response(scope, receive, send):
        await send({"type": "http.response.start", "status": 204})
        await send({"type": "http.response.body", "body": b""})

    loop = asyncio.get_running_loop()
    app = ASGIMiddleware(empty_response, loop=loop)

    def get_response():
        with httpx.Client(
            transport=httpx.WSGITransport(app=app), base_url="http://testserver:80"
        ) as client:
            return client.get("/")

    response = await loop.run_in_executor(None, get_response)
    assert response.status_code == 204
    assert not response.headers
    assert response.content == b""


def test_asgi_post():
    app = ASGIMiddleware(echo_body)
    with httpx.Client(
        transport=httpx.WSGITransport(app=app), base_url="http://testserver:80"
    ) as client:
        response = client.post("/", content="hi boy")
        assert response.status_code == 200
        assert response.text == "hi boy"


def test_asgi_internal_loop_lazy_init_and_reuse():
    app = ASGIMiddleware(hello_world)
    assert app._loop_state is None
    try:
        with httpx.Client(
            transport=httpx.WSGITransport(app=app), base_url="http://testserver:80"
        ) as client:
            first = client.get("/")
            first_loop = app.loop
            second = client.get("/")
            second_loop = app.loop

        assert first.status_code == 200
        assert first.text == "Hello, world!"
        assert second.status_code == 200
        assert second.text == "Hello, world!"
        assert first_loop is second_loop
    finally:
        _cleanup_middleware_loop(app)


def test_asgi_loop_property_initializes_on_access():
    app = ASGIMiddleware(hello_world)
    assert app._loop_state is None
    try:
        loop = app.loop
        assert isinstance(loop, asyncio.AbstractEventLoop)
        assert loop.is_running()
        assert not loop.is_closed()

        with httpx.Client(
            transport=httpx.WSGITransport(app=app), base_url="http://testserver:80"
        ) as client:
            response = client.get("/")

        assert response.status_code == 200
        assert response.text == "Hello, world!"
        assert app.loop is loop
    finally:
        _cleanup_middleware_loop(app)


def test_asgi_custom_loop_preserved(monkeypatch):
    custom_loop, custom_thread = _start_custom_loop()
    try:
        app = ASGIMiddleware(hello_world, loop=custom_loop)
        assert app._loop_state is None
        assert app.loop is custom_loop

        original_pid = os.getpid()
        with httpx.Client(
            transport=httpx.WSGITransport(app=app), base_url="http://testserver:80"
        ) as client:
            first = client.get("/")
            monkeypatch.setattr("a2wsgi.asgi.os.getpid", lambda: original_pid + 1)
            second = client.get("/")

        assert first.status_code == 200
        assert first.text == "Hello, world!"
        assert second.status_code == 200
        assert second.text == "Hello, world!"
        assert app.loop is custom_loop
        assert app._loop_state is None
    finally:
        _stop_and_close_loop(custom_loop, custom_thread)


def test_asgi_loop_attribute_assign_and_delete():
    seen_loops = []

    async def record_loop(scope, receive, send):
        seen_loops.append(asyncio.get_running_loop())
        await hello_world(scope, receive, send)

    custom_loop, custom_thread = _start_custom_loop()
    app = ASGIMiddleware(record_loop)
    try:
        # Assigning before first request must not start an internal loop.
        app.loop = custom_loop
        assert app._loop_state is None
        assert app.loop is custom_loop

        with httpx.Client(
            transport=httpx.WSGITransport(app=app), base_url="http://testserver:80"
        ) as client:
            first = client.get("/")
            assert first.status_code == 200
            assert seen_loops[-1] is custom_loop
            assert app._loop_state is None

            # Deleting custom override falls back to lazy internal loop.
            del app.loop
            second = client.get("/")
            assert second.status_code == 200
            internal_loop = app.loop
            assert internal_loop is not custom_loop
            assert seen_loops[-1] is internal_loop

            # Reassigning after internal loop exists uses the new loop without
            # destroying the internal one; deleting resumes internal management.
            app.loop = custom_loop
            third = client.get("/")
            assert third.status_code == 200
            assert seen_loops[-1] is custom_loop

            del app.loop
            fourth = client.get("/")
            assert fourth.status_code == 200
            assert app.loop is internal_loop
            assert seen_loops[-1] is internal_loop
    finally:
        _cleanup_middleware_loop(app)
        _stop_and_close_loop(custom_loop, custom_thread)


def test_asgi_loop_mock_patch_and_monkeypatch_restore(monkeypatch):
    seen_loops = []

    async def record_loop(scope, receive, send):
        seen_loops.append(asyncio.get_running_loop())
        await hello_world(scope, receive, send)

    custom_loop, custom_thread = _start_custom_loop()
    fake_loop, fake_thread = _start_custom_loop()
    app_custom = ASGIMiddleware(record_loop, loop=custom_loop)
    app_default = ASGIMiddleware(record_loop)
    app_lazy = ASGIMiddleware(record_loop)
    saved_internal_loops = []
    try:
        # 1. patch.object on explicit custom loop restores custom loop cleanly.
        with httpx.Client(
            transport=httpx.WSGITransport(app=app_custom),
            base_url="http://testserver:80",
        ) as client:
            with patch.object(app_custom, "loop", fake_loop):
                assert client.get("/").status_code == 200
                assert seen_loops[-1] is fake_loop
            assert app_custom.loop is custom_loop
            assert app_custom._loop_state is None
            assert client.get("/").status_code == 200
            assert seen_loops[-1] is custom_loop

        # 2. patch.object on initialized and uninitialized default middleware
        # restores internal loop and keeps PID-change recreation working.
        orig_default_loop = app_default.loop
        with httpx.Client(
            transport=httpx.WSGITransport(app=app_default),
            base_url="http://testserver:80",
        ) as client:
            with patch.object(app_default, "loop", fake_loop):
                assert client.get("/").status_code == 200
                assert seen_loops[-1] is fake_loop
            assert app_default.loop is orig_default_loop
            assert "loop" not in app_default.__dict__

        with httpx.Client(
            transport=httpx.WSGITransport(app=app_lazy),
            base_url="http://testserver:80",
        ) as client:
            with patch.object(app_lazy, "loop", fake_loop):
                assert client.get("/").status_code == 200
                assert seen_loops[-1] is fake_loop
            assert "loop" not in app_lazy.__dict__
            assert client.get("/").status_code == 200
            assert seen_loops[-1] is app_lazy.loop

        # 3. pytest MonkeyPatch.setattr + undo restores both custom and internal
        # loops without freezing the internal loop in instance __dict__.
        local_mp = pytest.MonkeyPatch()
        local_mp.setattr(app_custom, "loop", fake_loop)
        assert app_custom.loop is fake_loop
        local_mp.undo()
        assert app_custom.loop is custom_loop

        local_mp = pytest.MonkeyPatch()
        local_mp.setattr(app_default, "loop", fake_loop)
        assert app_default.loop is fake_loop
        local_mp.undo()
        assert app_default.loop is orig_default_loop
        assert "loop" not in app_default.__dict__

        # Prove PID-change recreation still works after monkeypatch.undo().
        assert app_default._loop_state is not None
        saved_internal_loops.append(app_default._loop_state[:2])
        original_pid = os.getpid()
        monkeypatch.setattr("a2wsgi.asgi.os.getpid", lambda: original_pid + 1)
        assert app_default.loop is not orig_default_loop
    finally:
        _cleanup_middleware_loop(app_default)
        _cleanup_middleware_loop(app_lazy)
        for loop, thread in saved_internal_loops:
            _stop_and_close_loop(loop, thread)
        _stop_and_close_loop(custom_loop, custom_thread)
        _stop_and_close_loop(fake_loop, fake_thread)


def test_asgi_loop_subclass_override_used_by_call():
    seen_loops = []

    async def record_loop(scope, receive, send):
        seen_loops.append(asyncio.get_running_loop())
        await hello_world(scope, receive, send)

    custom_loop, custom_thread = _start_custom_loop()
    other_loop, other_thread = _start_custom_loop()
    try:

        class PropertyLoopMiddleware(ASGIMiddleware):
            @property
            def loop(self) -> asyncio.AbstractEventLoop:  # type: ignore[override]
                return custom_loop

        class WritablePropertyLoopMiddleware(ASGIMiddleware):
            def __init__(self, app):
                super().__init__(app)
                self._custom = custom_loop

            @property
            def loop(self) -> asyncio.AbstractEventLoop:
                return self._custom

            @loop.setter
            def loop(self, value: asyncio.AbstractEventLoop) -> None:
                self._custom = value

        class InitAttrLoopMiddleware(ASGIMiddleware):
            def __init__(self, app):
                super().__init__(app)
                self.loop = custom_loop

        prop_app = PropertyLoopMiddleware(record_loop)
        with httpx.Client(
            transport=httpx.WSGITransport(app=prop_app),
            base_url="http://testserver:80",
        ) as client:
            response = client.get("/")
        assert response.status_code == 200
        assert seen_loops[-1] is custom_loop
        assert prop_app._loop_state is None

        writable_app = WritablePropertyLoopMiddleware(record_loop)
        writable_app.loop = other_loop
        with httpx.Client(
            transport=httpx.WSGITransport(app=writable_app),
            base_url="http://testserver:80",
        ) as client:
            response = client.get("/")
        assert response.status_code == 200
        assert seen_loops[-1] is other_loop
        assert writable_app._loop_state is None

        attr_app = InitAttrLoopMiddleware(record_loop)
        with httpx.Client(
            transport=httpx.WSGITransport(app=attr_app),
            base_url="http://testserver:80",
        ) as client:
            response = client.get("/")
        assert response.status_code == 200
        assert seen_loops[-1] is custom_loop
        assert attr_app._loop_state is None
    finally:
        _stop_and_close_loop(custom_loop, custom_thread)
        _stop_and_close_loop(other_loop, other_thread)


def test_asgi_internal_loop_ready_immediately_after_creation(monkeypatch):
    orig_new_event_loop = asyncio.new_event_loop

    def delayed_new_event_loop():
        loop = orig_new_event_loop()
        orig_run_forever = loop.run_forever

        def delayed_run_forever():
            threading.Event().wait(0.05)
            orig_run_forever()

        loop.run_forever = delayed_run_forever  # type: ignore[method-assign]
        return loop

    monkeypatch.setattr("a2wsgi.asgi.asyncio.new_event_loop", delayed_new_event_loop)
    app = ASGIMiddleware(hello_world)
    try:
        loop = app.loop
        assert loop.is_running()
        assert not loop.is_closed()
    finally:
        _cleanup_middleware_loop(app)


def test_asgi_recreates_loop_during_post_stop_thread_cleanup_window(monkeypatch):
    orig_new_event_loop = asyncio.new_event_loop
    cleanup_entered = threading.Event()
    release_cleanup = threading.Event()
    wrapped_first = False

    def delayed_cleanup_new_event_loop():
        nonlocal wrapped_first
        loop = orig_new_event_loop()
        if not wrapped_first:
            wrapped_first = True
            orig_run_forever = loop.run_forever

            def slow_cleanup_run_forever():
                orig_run_forever()
                cleanup_entered.set()
                release_cleanup.wait(timeout=5)

            loop.run_forever = slow_cleanup_run_forever  # type: ignore[method-assign]
        return loop

    monkeypatch.setattr(
        "a2wsgi.asgi.asyncio.new_event_loop", delayed_cleanup_new_event_loop
    )
    app = ASGIMiddleware(hello_world)
    first_loop = None
    first_thread = None
    try:
        with httpx.Client(
            transport=httpx.WSGITransport(app=app), base_url="http://testserver:80"
        ) as client:
            first = client.get("/")
            assert first.status_code == 200
            assert app._loop_state is not None
            first_loop, first_thread, _, _ = app._loop_state

            first_loop.call_soon_threadsafe(first_loop.stop)
            assert cleanup_entered.wait(timeout=5)

            # Confirm we are inside the post-stop cleanup window:
            # loop is no longer running, not closed, yet thread is still alive.
            assert not first_loop.is_running()
            assert not first_loop.is_closed()
            assert first_thread.is_alive()

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                second = executor.submit(client.get, "/").result(timeout=5)

            assert second.status_code == 200
            assert second.text == "Hello, world!"
            assert app.loop is not first_loop
            assert app.loop.is_running()
    finally:
        release_cleanup.set()
        _cleanup_middleware_loop(app)
        if first_loop is not None:
            _stop_and_close_loop(first_loop, first_thread)


def test_asgi_internal_loop_startup_failure_propagates_and_cleans_up(monkeypatch):
    orig_new_event_loop = asyncio.new_event_loop
    created_loops = []

    # Case 1: run_forever raises during startup.
    def failing_new_event_loop():
        loop = orig_new_event_loop()
        created_loops.append(loop)

        def boom():
            raise RuntimeError("loop startup failed")

        loop.run_forever = boom  # type: ignore[method-assign]
        return loop

    monkeypatch.setattr("a2wsgi.asgi.asyncio.new_event_loop", failing_new_event_loop)
    app = ASGIMiddleware(hello_world)
    with pytest.raises(RuntimeError, match="loop startup failed"):
        _ = app.loop
    assert app._loop_state is None
    assert len(created_loops) == 1
    assert created_loops[0].is_closed()

    # Case 2: run_forever exits immediately without starting.
    def noop_new_event_loop():
        loop = orig_new_event_loop()
        created_loops.append(loop)
        loop.run_forever = lambda: None  # type: ignore[method-assign]
        return loop

    monkeypatch.setattr("a2wsgi.asgi.asyncio.new_event_loop", noop_new_event_loop)
    with pytest.raises(RuntimeError, match="stopped before starting"):
        _ = app.loop
    assert app._loop_state is None
    assert len(created_loops) == 2
    assert created_loops[1].is_closed()

    # Case 3: Thread.start raises before thread starts.
    monkeypatch.setattr("a2wsgi.asgi.asyncio.new_event_loop", orig_new_event_loop)
    orig_start = threading.Thread.start

    def fail_start(self):
        raise RuntimeError("cannot start thread")

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    with pytest.raises(RuntimeError, match="cannot start thread"):
        _ = app.loop
    assert app._loop_state is None

    # After failures are resolved, subsequent request succeeds cleanly.
    monkeypatch.setattr(threading.Thread, "start", orig_start)
    try:
        with httpx.Client(
            transport=httpx.WSGITransport(app=app), base_url="http://testserver:80"
        ) as client:
            response = client.get("/")
        assert response.status_code == 200
        assert response.text == "Hello, world!"
        assert app.loop.is_running()
    finally:
        _cleanup_middleware_loop(app)


def test_asgi_concurrent_first_requests_share_single_loop(monkeypatch):
    app = ASGIMiddleware(hello_world)
    create_count = 0
    count_lock = threading.Lock()
    original_create = ASGIMiddleware._create_loop

    def counting_create(pid):
        nonlocal create_count
        with count_lock:
            create_count += 1
        return original_create(pid)

    monkeypatch.setattr(ASGIMiddleware, "_create_loop", staticmethod(counting_create))

    workers = 8
    barrier = threading.Barrier(workers)

    def make_request():
        barrier.wait(timeout=5)
        with httpx.Client(
            transport=httpx.WSGITransport(app=app), base_url="http://testserver:80"
        ) as client:
            response = client.get("/")
            return response.status_code, response.text, app.loop

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(make_request) for _ in range(workers)]
            results = [future.result(timeout=10) for future in futures]

        assert create_count == 1
        loops = {loop for _, _, loop in results}
        assert len(loops) == 1
        for status_code, text, _ in results:
            assert status_code == 200
            assert text == "Hello, world!"
    finally:
        _cleanup_middleware_loop(app)


def test_asgi_recreates_internal_loop_after_pid_change(monkeypatch):
    app = ASGIMiddleware(hello_world)
    original_loop = None
    original_thread = None
    try:
        with httpx.Client(
            transport=httpx.WSGITransport(app=app), base_url="http://testserver:80"
        ) as client:
            first = client.get("/")
            assert first.status_code == 200
            assert app._loop_state is not None
            original_loop, original_thread, original_pid, _ = app._loop_state

            monkeypatch.setattr("a2wsgi.asgi.os.getpid", lambda: original_pid + 1)
            second = client.get("/")

        assert second.status_code == 200
        assert second.text == "Hello, world!"
        assert app.loop is not original_loop
        assert not original_loop.is_closed()
        assert list(app._loop_locks.keys()) == [original_pid + 1]
    finally:
        _cleanup_middleware_loop(app)
        if original_loop is not None:
            _stop_and_close_loop(original_loop, original_thread)


def test_asgi_recreates_internal_loop_when_stopped_or_closed():
    app = ASGIMiddleware(hello_world)
    asyncio_logger = logging.getLogger("asyncio")
    original_log_level = asyncio_logger.level
    # Avoid asyncio debug logging ("Close %r", self) retaining a strong
    # reference to the closed loop in pytest's LogRecord capture handlers.
    asyncio_logger.setLevel(logging.WARNING)
    try:
        with httpx.Client(
            transport=httpx.WSGITransport(app=app), base_url="http://testserver:80"
        ) as client:
            first = client.get("/")
            assert first.status_code == 200
            assert app._loop_state is not None
            original_loop, original_thread, _, _ = app._loop_state
            original_ref = weakref.ref(original_loop)

            original_loop.call_soon_threadsafe(original_loop.stop)
            original_thread.join(timeout=5)
            assert not original_thread.is_alive()

            second = client.get("/")
            assert second.status_code == 200
            assert second.text == "Hello, world!"
            assert app.loop is not original_loop
            assert original_loop.is_closed()

            # Drop strong references and force GC to verify no ResourceWarning
            # is emitted on finalization.
            del original_loop, original_thread
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                gc.collect()
            assert original_ref() is None
            assert not [w for w in caught if issubclass(w.category, ResourceWarning)]

            assert app._loop_state is not None
            second_loop, second_thread, _, _ = app._loop_state
            _stop_and_close_loop(second_loop, second_thread)
            assert second_loop.is_closed()

            third = client.get("/")
            assert third.status_code == 200
            assert third.text == "Hello, world!"
            assert app.loop is not second_loop
    finally:
        asyncio_logger.setLevel(original_log_level)
        _cleanup_middleware_loop(app)


@pytest.mark.skipif(
    not hasattr(os, "fork"), reason="os.fork is not available on this platform"
)
def test_asgi_real_fork_before_first_request():
    proc = _run_fork_script(
        """
        import os
        import signal
        import warnings
        import httpx
        from a2wsgi import ASGIMiddleware

        async def hello_world(scope, receive, send):
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"text/plain")],
                }
            )
            await send({"type": "http.response.body", "body": b"Hello, world!"})

        app = ASGIMiddleware(hello_world)
        assert app._loop_state is None

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            pid = os.fork()

        if pid == 0:
            signal.alarm(5)
            try:
                with httpx.Client(
                    transport=httpx.WSGITransport(app=app),
                    base_url="http://testserver:80",
                ) as client:
                    response = client.get("/")
                assert response.status_code == 200
                assert response.text == "Hello, world!"
                assert app._loop_state is not None
                assert app._loop_state[2] == os.getpid()
                loop, thread, _, _ = app._loop_state
                loop.call_soon_threadsafe(loop.stop)
                thread.join(timeout=5)
                loop.close()
            except BaseException as exc:
                print(repr(exc), flush=True)
                os._exit(1)
            os._exit(0)

        mt_warnings = [
            str(w.message)
            for w in caught
            if issubclass(w.category, DeprecationWarning)
            and "multi-threaded" in str(w.message)
        ]
        assert not mt_warnings, mt_warnings

        _, status = os.waitpid(pid, 0)
        assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status

        with httpx.Client(
            transport=httpx.WSGITransport(app=app),
            base_url="http://testserver:80",
        ) as client:
            response = client.get("/")
        assert response.status_code == 200
        assert response.text == "Hello, world!"
        loop, thread, _, _ = app._loop_state
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()
        """
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"


@pytest.mark.skipif(
    not hasattr(os, "fork"), reason="os.fork is not available on this platform"
)
def test_asgi_real_fork_after_request():
    proc = _run_fork_script(
        """
        import os
        import signal
        import httpx
        from a2wsgi import ASGIMiddleware

        async def hello_world(scope, receive, send):
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"text/plain")],
                }
            )
            await send({"type": "http.response.body", "body": b"Hello, world!"})

        app = ASGIMiddleware(hello_world)
        with httpx.Client(
            transport=httpx.WSGITransport(app=app),
            base_url="http://testserver:80",
        ) as client:
            parent_first = client.get("/")
        assert parent_first.status_code == 200
        parent_loop = app.loop

        pid = os.fork()
        if pid == 0:
            signal.alarm(5)
            try:
                with httpx.Client(
                    transport=httpx.WSGITransport(app=app),
                    base_url="http://testserver:80",
                ) as client:
                    response = client.get("/")
                assert response.status_code == 200
                assert response.text == "Hello, world!"
                assert app.loop is not parent_loop
                assert app._loop_state is not None
                assert app._loop_state[2] == os.getpid()
                assert list(app._loop_locks.keys()) == [os.getpid()]
                loop, thread, _, _ = app._loop_state
                loop.call_soon_threadsafe(loop.stop)
                thread.join(timeout=5)
                loop.close()
            except BaseException as exc:
                print(repr(exc), flush=True)
                os._exit(1)
            os._exit(0)

        _, status = os.waitpid(pid, 0)
        assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status

        with httpx.Client(
            transport=httpx.WSGITransport(app=app),
            base_url="http://testserver:80",
        ) as client:
            parent_second = client.get("/")
        assert parent_second.status_code == 200
        assert parent_second.text == "Hello, world!"
        assert app.loop is parent_loop

        loop, thread, _, _ = app._loop_state
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()
        """
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"


@pytest.mark.skipif(
    not hasattr(os, "fork"), reason="os.fork is not available on this platform"
)
def test_asgi_real_fork_while_loop_lock_held():
    proc = _run_fork_script(
        """
        import os
        import signal
        import threading
        import httpx
        from a2wsgi import ASGIMiddleware

        async def hello_world(scope, receive, send):
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"text/plain")],
                }
            )
            await send({"type": "http.response.body", "body": b"Hello, world!"})

        app = ASGIMiddleware(hello_world)
        orig_create = ASGIMiddleware._create_loop
        entered_lock = threading.Event()
        allow_parent_finish = threading.Event()
        parent_pid = os.getpid()

        def gated_create(pid):
            if pid == parent_pid:
                entered_lock.set()
                allow_parent_finish.wait(timeout=5)
            return orig_create(pid)

        app._create_loop = gated_create

        t = threading.Thread(target=lambda: app.loop)
        t.start()
        assert entered_lock.wait(timeout=5)
        assert app._loop_locks[parent_pid].locked()

        pid = os.fork()
        if pid == 0:
            signal.alarm(5)
            try:
                assert app._loop_locks[parent_pid].locked()
                with httpx.Client(
                    transport=httpx.WSGITransport(app=app),
                    base_url="http://testserver:80",
                ) as client:
                    response = client.get("/")
                assert response.status_code == 200
                assert response.text == "Hello, world!"
                assert app._loop_state is not None
                assert app._loop_state[2] == os.getpid()
                assert list(app._loop_locks.keys()) == [os.getpid()]
                loop, thread, _, _ = app._loop_state
                loop.call_soon_threadsafe(loop.stop)
                thread.join(timeout=5)
                loop.close()
            except BaseException as exc:
                print(repr(exc), flush=True)
                os._exit(1)
            os._exit(0)

        allow_parent_finish.set()
        t.join(timeout=5)
        assert not t.is_alive()

        _, status = os.waitpid(pid, 0)
        assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status

        with httpx.Client(
            transport=httpx.WSGITransport(app=app),
            base_url="http://testserver:80",
        ) as client:
            parent_resp = client.get("/")
        assert parent_resp.status_code == 200
        assert parent_resp.text == "Hello, world!"
        loop, thread, _, _ = app._loop_state
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()
        """
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"


@pytest.mark.skipif(
    not hasattr(os, "fork"), reason="os.fork is not available on this platform"
)
def test_asgi_real_concurrent_init_and_fork():
    proc = _run_fork_script(
        """
        import os
        import signal
        import threading
        import httpx
        from a2wsgi import ASGIMiddleware

        async def hello_world(scope, receive, send):
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"text/plain")],
                }
            )
            await send({"type": "http.response.body", "body": b"Hello, world!"})

        for _ in range(5):
            app = ASGIMiddleware(hello_world)
            go = threading.Barrier(2)

            def init_worker():
                go.wait(timeout=5)
                _ = app.loop

            t = threading.Thread(target=init_worker)
            t.start()
            go.wait(timeout=5)
            pid = os.fork()
            if pid == 0:
                signal.alarm(5)
                try:
                    with httpx.Client(
                        transport=httpx.WSGITransport(app=app),
                        base_url="http://testserver:80",
                    ) as client:
                        response = client.get("/")
                    assert response.status_code == 200
                    assert response.text == "Hello, world!"
                    loop, thread, _, _ = app._loop_state
                    loop.call_soon_threadsafe(loop.stop)
                    thread.join(timeout=5)
                    loop.close()
                except BaseException as exc:
                    print(repr(exc), flush=True)
                    os._exit(1)
                os._exit(0)

            t.join(timeout=5)
            assert not t.is_alive()
            _, status = os.waitpid(pid, 0)
            assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status
            if app._loop_state is not None:
                loop, thread, _, _ = app._loop_state
                loop.call_soon_threadsafe(loop.stop)
                thread.join(timeout=5)
                loop.close()
        """
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"


def test_asgi_exception():
    app = ASGIMiddleware(raise_exception)
    with httpx.Client(
        transport=httpx.WSGITransport(app=app), base_url="http://testserver:80"
    ) as client:
        with pytest.raises(RuntimeError):
            client.get("/")


def test_asgi_exception_info():
    app = ASGIMiddleware(raise_exception)
    with httpx.Client(
        transport=httpx.WSGITransport(app, raise_app_exceptions=False),
        base_url="http://testserver:80",
    ) as client:
        response = client.get("/")
        assert response.status_code == 500
        assert response.text == "Server got itself in trouble"


def test_background_app():
    executor = concurrent.futures.ThreadPoolExecutor()

    def _():
        app = ASGIMiddleware(background_tasks)
        with httpx.Client(
            transport=httpx.WSGITransport(app=app), base_url="http://testserver:80"
        ) as client:
            response = client.get("/")
            assert response.status_code == 200
            assert response.text == "Hello, world!"

    future = executor.submit(_)
    with pytest.raises(concurrent.futures.TimeoutError):
        future.result(1)
    future.cancel()


def test_background_app_wait_time():
    executor = concurrent.futures.ThreadPoolExecutor()

    def _():
        app = ASGIMiddleware(background_tasks, wait_time=1)
        with httpx.Client(
            transport=httpx.WSGITransport(app=app), base_url="http://testserver:80"
        ) as client:
            response = client.get("/")
            assert response.status_code == 200
            assert response.text == "Hello, world!"

    future = executor.submit(_)
    future.result(2)


def test_concurrent_rw():
    app = ASGIMiddleware(concurrent_rw)

    with httpx.Client(
        transport=httpx.WSGITransport(app=app), base_url="http://testserver:80"
    ) as client:
        response = client.get("/")
        assert response.status_code == 200


def test_http_content_headers():
    content_type = "application/json"
    content_length = "5"
    environ = {
        "REQUEST_METHOD": "POST",
        "QUERY_STRING": "",
        "PATH_INFO": "/foo",
        "SERVER_NAME": "foo.invalid",
        "SERVER_PORT": "80",
        "CONTENT_TYPE": content_type,
        "HTTP_CONTENT_TYPE": content_type,
        "CONTENT_LENGTH": content_length,
        "HTTP_CONTENT_LENGTH": content_length,
    }
    scope = build_scope(environ)
    counter = Counter(scope["headers"])
    assert counter[(b"content-type", content_type.encode())] == 1
    assert counter[(b"content-length", content_length.encode())] == 1


def test_starlette_stream_response():
    from starlette.responses import StreamingResponse

    app = ASGIMiddleware(StreamingResponse(content=map(str, range(10))))
    with httpx.Client(
        transport=httpx.WSGITransport(app=app), base_url="http://testserver:80"
    ) as client:
        response = client.get("/")
        assert response.status_code == 200
        assert response.text == "0123456789"


def test_starlette_base_http_middleware():
    from starlette.responses import JSONResponse
    from starlette.middleware.base import BaseHTTPMiddleware

    class Middleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            response = await call_next(request)
            response.headers["x-middleware"] = "true"
            return response

    app = ASGIMiddleware(Middleware(JSONResponse({"hello": "world"})))
    with httpx.Client(
        transport=httpx.WSGITransport(app=app), base_url="http://testserver:80"
    ) as client:
        response = client.get("/")
        assert response.status_code == 200
        assert response.text == '{"hello":"world"}'
        assert response.headers["x-middleware"] == "true"


def test_baize_stream_response():
    from baize.asgi import StreamResponse

    async def stream():
        for i in range(10):
            yield str(i).encode()

    app = ASGIMiddleware(StreamResponse(stream()))
    with httpx.Client(
        transport=httpx.WSGITransport(app=app), base_url="http://testserver:80"
    ) as client:
        response = client.get("/")
        assert response.status_code == 200
        assert response.text == "0123456789"
