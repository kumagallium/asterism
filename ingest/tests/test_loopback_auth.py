"""asterism.loopback_auth — loopback の子の口の合言葉。

固定するのは守りの側: 合言葉は登録した出どころ（scheme・host・port）にだけ付き、口は合言葉の
無い要求を 401 で断る。通信は ``127.0.0.1:0`` の自前のサーバと、偽のトランスポートだけ。
"""

from __future__ import annotations

import json
import os
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

from asterism import loopback_auth as la

TOKEN = "a" * 43
OTHER = "b" * 43
URL = "http://127.0.0.1:1111"
WEAK = [
    "w" * 31,
    "w" * 20 + " " + "w" * 20,
    "w" * 40 + "é",
]


@pytest.fixture(autouse=True)
def _empty_table(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(la, "_TOKENS", {})


# -- 合言葉と出どころ -------------------------------------------------------------------------


def test_new_token_is_long_visible_ascii_and_fresh() -> None:
    first, second = la.new_token(), la.new_token()
    assert len(first) >= 32
    assert all(0x21 <= ord(c) <= 0x7E for c in first)
    assert first != second


@pytest.mark.parametrize(
    ("url", "origin"),
    [
        ("http://127.0.0.1:7878/query?x=1", "http://127.0.0.1:7878"),
        ("http://example.test/a", "http://example.test:80"),
        ("https://example.test", "https://example.test:443"),
        ("HTTP://EXAMPLE.Test:8/A", "http://example.test:8"),
        ("http://[::1]:7878/", "http://[::1]:7878"),
    ],
)
def test_origin_of(url: str, origin: str) -> None:
    assert la.origin_of(url) == origin
    assert la.origin_of(httpx.URL(url)) == origin


@pytest.mark.parametrize("url", ["file:///x", "ftp://h/", "", "not a url"])
def test_origin_of_rejects_non_http(url: str) -> None:
    assert la.origin_of(url) is None


def test_register_covers_every_path_of_the_origin() -> None:
    la.register(f"{URL}/query", TOKEN)
    assert la.token_for(URL) == TOKEN
    assert la.token_for(f"{URL}/store?graph=x") == TOKEN
    assert la.token_for(httpx.URL(f"{URL}/update")) == TOKEN


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1:1112", "http://localhost:1111", "https://127.0.0.1:1111", "file:///x"],
)
def test_token_is_not_returned_for_another_origin(url: str) -> None:
    la.register(URL, TOKEN)
    assert la.token_for(url) is None
    assert la.headers_for(url) == {}


def test_forget() -> None:
    la.register(URL, TOKEN)
    la.forget("http://127.0.0.1:2222")
    la.forget("not a url")
    assert la.token_for(URL) == TOKEN
    la.forget(f"{URL}/any")
    assert la.token_for(URL) is None
    la.forget(URL)


@pytest.mark.parametrize("weak", WEAK)
def test_register_rejects_weak_token_without_echoing_it(weak: str) -> None:
    with pytest.raises(ValueError) as caught:
        la.register(URL, weak)
    assert weak not in str(caught.value)
    assert la.token_for(URL) is None


def test_register_rejects_non_http_url_without_echoing_the_token() -> None:
    with pytest.raises(ValueError) as caught:
        la.register("file:///x", TOKEN)
    assert TOKEN not in str(caught.value)


def test_headers_for() -> None:
    assert la.headers_for(URL) == {}
    la.register(URL, TOKEN)
    assert la.headers_for(f"{URL}/query") == {"Authorization": f"Bearer {TOKEN}"}


# -- httpx の auth ----------------------------------------------------------------------------


def _recorder(seen: list[httpx.Request]) -> httpx.MockTransport:
    """受けた要求を残す。``/move`` は別のポートへの 307。"""

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/move":
            return httpx.Response(307, headers={"Location": "http://127.0.0.1:2222/landed"})
        return httpx.Response(200)

    return httpx.MockTransport(handle)


def _sent(seen: list[httpx.Request]) -> list[str | None]:
    return [r.headers.get("authorization") for r in seen]


def test_bearer_auth_sync() -> None:
    seen: list[httpx.Request] = []
    with httpx.Client(transport=_recorder(seen), auth=la.BearerAuth()) as client:
        client.get(f"{URL}/before")
        la.register(URL, TOKEN)  # クライアントを作ったあとの登録
        client.get(f"{URL}/a")
        client.get("http://127.0.0.1:2222/a")
        client.get("http://localhost:1111/a")
        la.register(URL, OTHER)
        client.get(f"{URL}/b")
        la.forget(URL)
        client.get(f"{URL}/c")
    assert _sent(seen) == [None, f"Bearer {TOKEN}", None, None, f"Bearer {OTHER}", None]


async def test_bearer_auth_async() -> None:
    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=_recorder(seen), auth=la.BearerAuth()) as client:
        await client.get(f"{URL}/before")
        la.register(URL, TOKEN)
        await client.get(f"{URL}/a")
        await client.get("http://127.0.0.1:2222/a")
        await client.get("http://localhost:1111/a")
        la.register(URL, OTHER)
        await client.get(f"{URL}/b")
        la.forget(URL)
        await client.get(f"{URL}/c")
    assert _sent(seen) == [None, f"Bearer {TOKEN}", None, None, f"Bearer {OTHER}", None]


def test_bearer_auth_does_not_follow_redirect_sync() -> None:
    la.register(URL, TOKEN)
    seen: list[httpx.Request] = []
    with httpx.Client(
        transport=_recorder(seen), auth=la.BearerAuth(), follow_redirects=True
    ) as client:
        assert client.get(f"{URL}/move").status_code == 200
    assert [r.url.port for r in seen] == [1111, 2222]
    assert _sent(seen) == [f"Bearer {TOKEN}", None]


async def test_bearer_auth_does_not_follow_redirect_async() -> None:
    la.register(URL, TOKEN)
    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(
        transport=_recorder(seen), auth=la.BearerAuth(), follow_redirects=True
    ) as client:
        assert (await client.get(f"{URL}/move")).status_code == 200
    assert [r.url.port for r in seen] == [1111, 2222]
    assert _sent(seen) == [f"Bearer {TOKEN}", None]


def _plain(url: str) -> str | None:
    """``auth`` を渡さないクライアントが、同じ URL へ付ける物（比べる相手）。"""
    seen: list[httpx.Request] = []
    with httpx.Client(transport=_recorder(seen)) as client:
        client.get(url)
    return _sent(seen)[0]


_ELSEWHERE = [
    "http://user:pass@127.0.0.1:2222/a",
    "http://user@127.0.0.1:2222/a",
    "http://us%40er:p%3Ass@example.test/a",
    "http://127.0.0.1:2222/a",
]


@pytest.mark.parametrize("url", _ELSEWHERE)
def test_bearer_auth_treats_an_unregistered_destination_as_a_plain_client_would_sync(
    url: str,
) -> None:
    """登録の無い宛先（外のサーバ）: URL の ``user:pass@`` の Basic は、今までどおり付く。"""
    la.register(URL, TOKEN)  # 別の出どころの登録は、関係しない
    seen: list[httpx.Request] = []
    with httpx.Client(transport=_recorder(seen), auth=la.BearerAuth()) as client:
        client.get(url)
    assert _sent(seen) == [_plain(url)]
    assert (_sent(seen)[0] is not None) == ("@" in url)


@pytest.mark.parametrize("url", _ELSEWHERE)
async def test_bearer_auth_treats_an_unregistered_destination_as_a_plain_client_would_async(
    url: str,
) -> None:
    la.register(URL, TOKEN)
    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=_recorder(seen), auth=la.BearerAuth()) as client:
        await client.get(url)
    assert _sent(seen) == [_plain(url)]


def test_bearer_auth_prefers_the_registered_token_over_url_credentials() -> None:
    la.register(URL, TOKEN)
    seen: list[httpx.Request] = []
    with httpx.Client(transport=_recorder(seen), auth=la.BearerAuth()) as client:
        client.get(URL.replace("://", "://user:pass@") + "/a")
    assert _sent(seen) == [f"Bearer {TOKEN}"]


# -- 口が閉じているかの確かめ -----------------------------------------------------------------


@contextmanager
def _server(status: int, seen: list[str | None]) -> Iterator[str]:
    """``status`` を返すだけのサーバ。受けた ``Authorization`` を ``seen`` に残す。"""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.headers.get("Authorization"))
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@contextmanager
def _nobody_listening() -> Iterator[str]:
    """ポートを押さえたまま待ち受けない（ほかに取られない・つなぐと断られる）。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        yield f"http://127.0.0.1:{s.getsockname()[1]}"


@pytest.mark.parametrize(
    ("status", "state"),
    [(401, la.DOOR_CLOSED), (200, la.DOOR_OPEN), (404, la.DOOR_OPEN)],
)
def test_door_state_asks_without_token(status: int, state: str) -> None:
    seen: list[str | None] = []
    with _server(status, seen) as url:
        la.register(url, TOKEN)
        assert la.door_state(url) == state
    assert seen == [None]


def test_door_state_unknown_when_nobody_listens() -> None:
    with _nobody_listening() as url:
        assert la.door_state(url) == la.DOOR_UNKNOWN


def test_door_state_ignores_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str | None] = []
    with _nobody_listening() as dead, _server(401, seen) as url:
        for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.setenv(name, dead)
        for name in ("NO_PROXY", "no_proxy"):
            monkeypatch.delenv(name, raising=False)
        assert la.door_state(url) == la.DOOR_CLOSED
    assert seen == [None]


# -- 子へ渡す ---------------------------------------------------------------------------------

_PARENT = {
    "PATH": "/usr/bin",
    la.OXIGRAPH_TOKEN_ENV: "p" * 43,
    la.DOOR_TOKEN_ENV: "q" * 43,
    la.PEER_TOKENS_ENV: "{}",
}


def test_token_env_names() -> None:
    assert la.OXIGRAPH_TOKEN_ENV == "ASTERISM_OXIGRAPH_ACCESS_TOKEN"
    assert la.DOOR_TOKEN_ENV == "ASTERISM_DOOR_TOKEN"
    assert la.PEER_TOKENS_ENV == "ASTERISM_PEER_TOKENS"


def test_scrub_and_oxigraph_env_drop_parent_tokens() -> None:
    parent = dict(_PARENT)
    assert la.scrub(parent) == {"PATH": "/usr/bin"}
    assert la.oxigraph_env(None, parent) == {"PATH": "/usr/bin"}
    assert la.oxigraph_env(TOKEN, parent) == {"PATH": "/usr/bin", la.OXIGRAPH_TOKEN_ENV: TOKEN}
    assert parent == _PARENT


def test_oxigraph_env_leaves_os_environ_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in _PARENT.items():
        if name != "PATH":
            monkeypatch.setenv(name, value)
    before = dict(os.environ)
    env = la.oxigraph_env(TOKEN)
    assert env[la.OXIGRAPH_TOKEN_ENV] == TOKEN
    assert la.DOOR_TOKEN_ENV not in env
    assert la.PEER_TOKENS_ENV not in env
    assert env.get("PATH") == before.get("PATH")
    assert dict(os.environ) == before


@pytest.mark.parametrize("weak", ["", *WEAK])
def test_oxigraph_env_rejects_weak_token(weak: str) -> None:
    with pytest.raises(ValueError):
        la.oxigraph_env(weak, {})


def test_peer_tokens_env() -> None:
    assert la.peer_tokens_env([URL]) == {}
    la.register(URL, TOKEN)
    la.register("http://127.0.0.1:2222", OTHER)
    env = la.peer_tokens_env([f"{URL}/query", "http://127.0.0.1:3333", "file:///x"])
    assert list(env) == [la.PEER_TOKENS_ENV]
    assert json.loads(env[la.PEER_TOKENS_ENV]) == {URL: TOKEN}


def test_peer_tokens_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    la.register(URL, TOKEN)
    la.register("http://[::1]:2222", OTHER)
    la.register("https://example.test", TOKEN)
    original = dict(la._TOKENS)
    env = la.peer_tokens_env(original)
    monkeypatch.setattr(la, "_TOKENS", {})
    assert la.adopt_env(env) == 3
    assert dict(la._TOKENS) == original
    assert env == {}


@pytest.mark.parametrize("raw", ["", "{not json", "[]", '"text"', "1", "null"])
def test_adopt_env_ignores_unreadable_values(raw: str) -> None:
    env = {la.PEER_TOKENS_ENV: raw, "PATH": "/usr/bin"}
    assert la.adopt_env(env) == 0
    assert env == {"PATH": "/usr/bin"}
    assert la._TOKENS == {}


def test_adopt_env_keeps_only_well_formed_entries() -> None:
    table = {
        URL: TOKEN,
        "http://127.0.0.1:2222": "short",
        "http://127.0.0.1:3333": 12345,
        "http://127.0.0.1:1/x": TOKEN,
        "HTTP://127.0.0.1:1": TOKEN,
        "file:///x": TOKEN,
    }
    env = {la.PEER_TOKENS_ENV: json.dumps(table)}
    assert la.adopt_env(env) == 1
    assert la._TOKENS == {URL: TOKEN}
    assert env == {}


def test_adopt_env_reads_os_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(la.PEER_TOKENS_ENV, json.dumps({URL: TOKEN}))
    assert la.adopt_env() == 1
    assert la.PEER_TOKENS_ENV not in os.environ
    assert la.token_for(URL) == TOKEN


def test_take_door_token() -> None:
    env = {la.DOOR_TOKEN_ENV: TOKEN}
    assert la.take_door_token(env) == TOKEN
    assert env == {}
    assert la.take_door_token(env) is None


def test_take_door_token_reads_os_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(la.DOOR_TOKEN_ENV, TOKEN)
    assert la.take_door_token() == TOKEN
    assert la.DOOR_TOKEN_ENV not in os.environ


@pytest.mark.parametrize("weak", WEAK)
def test_take_door_token_rejects_weak_value_and_removes_it(weak: str) -> None:
    env = {la.DOOR_TOKEN_ENV: weak}
    with pytest.raises(ValueError) as caught:
        la.take_door_token(env)
    assert weak not in str(caught.value)
    assert env == {}


# -- 口の側の門 -------------------------------------------------------------------------------


class _App:
    """呼ばれた scope を残すだけの ASGI アプリ。"""

    def __init__(self) -> None:
        self.called: list[str] = []

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        self.called.append(scope["type"])
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})


async def _ask(
    app: _App, headers: list[tuple[str, str]], method: str = "GET", path: str = "/"
) -> httpx.Response:
    transport = httpx.ASGITransport(app=la.RequireBearer(app, TOKEN))
    async with httpx.AsyncClient(transport=transport, base_url=URL) as client:
        return await client.request(method, path, headers=headers)


def _assert_refused(response: httpx.Response, app: _App) -> None:
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert TOKEN not in response.text
    assert all(TOKEN not in value for value in response.headers.values())
    assert app.called == []


async def test_gate_lets_the_right_token_through() -> None:
    app = _App()
    response = await _ask(app, [("Authorization", f"Bearer {TOKEN}")])
    assert response.status_code == 200
    assert response.text == "ok"
    assert app.called == ["http"]


@pytest.mark.parametrize(
    "headers",
    [
        [],
        [("Authorization", f"Bearer {OTHER}")],
        [("Authorization", f"Bearer {TOKEN}"), ("Authorization", f"Bearer {OTHER}")],
        [("Authorization", f"Bearer {OTHER}"), ("Authorization", f"Bearer {TOKEN}")],
        [("Authorization", f"bearer {TOKEN}")],
        [("Authorization", f" Bearer {TOKEN}")],
        [("Authorization", f"Bearer {TOKEN} ")],
        [("Authorization", f"Bearer  {TOKEN}")],
    ],
)
async def test_gate_refuses_anything_but_one_exact_header(
    headers: list[tuple[str, str]],
) -> None:
    app = _App()
    _assert_refused(await _ask(app, headers), app)


@pytest.mark.parametrize(("method", "path"), [("OPTIONS", "/"), ("GET", "/health")])
async def test_gate_has_no_exceptions(method: str, path: str) -> None:
    app = _App()
    _assert_refused(await _ask(app, [], method, path), app)


async def test_gate_closes_websocket_without_token() -> None:
    app = _App()
    sent: list[Any] = []

    async def receive() -> dict[str, Any]:
        return {"type": "websocket.connect"}

    async def send(message: Any) -> None:
        sent.append(message)

    await la.RequireBearer(app, TOKEN)({"type": "websocket", "headers": []}, receive, send)
    assert sent == [{"type": "websocket.close", "code": 1008}]
    assert app.called == []


async def test_gate_passes_lifespan_through() -> None:
    app = _App()

    async def receive() -> dict[str, Any]:
        return {"type": "lifespan.startup"}

    async def send(message: Any) -> None:
        pass

    await la.RequireBearer(app, TOKEN)({"type": "lifespan"}, receive, send)
    assert app.called == ["lifespan"]


@pytest.mark.parametrize("weak", ["", *WEAK])
def test_gate_rejects_weak_token(weak: str) -> None:
    with pytest.raises(ValueError):
        la.RequireBearer(_App(), weak)
