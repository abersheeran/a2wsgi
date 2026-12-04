import asyncio
import concurrent.futures
import os
import subprocess
import sys
import textwrap
import threading
import warnings
from collections import Counter
from typing import Optional

import httpx
import pytest

from a2wsgi.asgi import ASGIMiddleware, build_scope


def _stop_and_close_loop(
    loop: asyncio.AbstractEventLoop,
    thread: Optional[threading.Thread] = None,
) -> None:
    if not loop.is_closed():
        if loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None:
            thread.join(timeout=5)
        if not loop.is_running():
            loop.close()


def _cleanup_middleware_loop(app: ASGIMiddleware) -> None:
    state = app._loop_state
    if state is not None:
        loop, thread, _ = state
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
    custom_loop = asyncio.new_event_loop()
    custom_thread = threading.Thread(target=custom_loop.run_forever, daemon=True)
    custom_thread.start()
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
            original_loop, original_thread, original_pid = app._loop_state

            monkeypatch.setattr("a2wsgi.asgi.os.getpid", lambda: original_pid + 1)
            second = client.get("/")

        assert second.status_code == 200
        assert second.text == "Hello, world!"
        assert app.loop is not original_loop
        assert not original_loop.is_closed()
    finally:
        _cleanup_middleware_loop(app)
        if original_loop is not None:
            _stop_and_close_loop(original_loop, original_thread)


def test_asgi_recreates_internal_loop_when_stopped_or_closed():
    app = ASGIMiddleware(hello_world)
    try:
        with httpx.Client(
            transport=httpx.WSGITransport(app=app), base_url="http://testserver:80"
        ) as client:
            first = client.get("/")
            assert first.status_code == 200
            assert app._loop_state is not None
            original_loop, original_thread, _ = app._loop_state

            original_loop.call_soon_threadsafe(original_loop.stop)
            original_thread.join(timeout=5)
            assert not original_thread.is_alive()

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                second = client.get("/")

            assert second.status_code == 200
            assert second.text == "Hello, world!"
            assert app.loop is not original_loop
            assert original_loop.is_closed()
            assert not [w for w in caught if issubclass(w.category, ResourceWarning)]

            second_loop, second_thread, _ = app._loop_state
            _stop_and_close_loop(second_loop, second_thread)
            assert second_loop.is_closed()

            third = client.get("/")
            assert third.status_code == 200
            assert third.text == "Hello, world!"
            assert app.loop is not second_loop
    finally:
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
                loop, thread, _ = app._loop_state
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
        loop, thread, _ = app._loop_state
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
                loop, thread, _ = app._loop_state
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

        loop, thread, _ = app._loop_state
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
