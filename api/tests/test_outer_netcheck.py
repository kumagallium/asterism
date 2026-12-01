# ruff: noqa: E501
"""外側の Oxigraph が外へつなげない物かの確かめ（P0 Step 4d・契約 §11.2）。

3 層:
1. **固定の返事**（CI でも必ず走る）: 本物の Oxigraph（0.5.9・0.5.13 で同じ返事）の 2 種類（公式の物・HTTP クライアント
   なしの物）の返事の実物を値に固定し、返事 → 3 つの結果（sealed／open／unknown）の見分けを確かめる。
2. **公式の物**（``ASTERISM_OXIGRAPH_BIN`` か PATH の ``oxigraph``）: 確かめが「つなげる」・外側の口が
   503・宛先が外へ出ない・外側に何も書かない。
3. **HTTP クライアントなしの物**（``ASTERISM_OXIGRAPH_OUTER_BIN``。無ければ理由つきで飛ばす）:
   確かめが「つなげない」・外側の口が開く・外側から内側へ ``SERVICE``／``LOAD`` が届かない
   （戸口を通さず、外側へ直に問う）。
"""

from __future__ import annotations

import ast
import asyncio
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from asterism import outer_netcheck as nc
from fastapi.testclient import TestClient

from asterism_api.main import Settings, build_app
from tests.outer_real import Proc, nohttp_binary, oxigraph_binary

# ---------------------------------------------------------------------------
# 1. 固定の返事（本物の Oxigraph から取った実物。0.5.9 と 0.5.13 で言い回しは同じ（2026-12-01 に取り直した）。
# 宛先は閉じた loopback のポート）

#: 公式の物（HTTP クライアントあり）。接続の失敗の文になる
OFFICIAL_LOAD = nc.ProbeReply(500, "Connection refused (os error 61)")
OFFICIAL_SERVICE = nc.ProbeReply(500, "Connection refused (os error 61)")
#: 公式の物が、api の握る受け口（つながれて何も返さずに閉じる）につないだとき（loopback の外側の形）
OFFICIAL_LOAD_SINK = nc.ProbeReply(500, "Connection reset by peer (os error 54)")
OFFICIAL_SERVICE_SINK = nc.ProbeReply(500, "Connection reset by peer (os error 54)")
#: HTTP クライアントなしの物。機能が無い、という文になる
NOHTTP_LOAD = nc.ProbeReply(500, "HTTP client is not available. Enable the feature 'http-client'")
NOHTTP_SERVICE = nc.ProbeReply(500, "The service <http://127.0.0.1:56134/sparql> is not supported")


def test_replies_of_the_official_build_mean_open() -> None:
    v = nc.verdict_of(OFFICIAL_LOAD, OFFICIAL_SERVICE)
    assert (v.kind, v.load, v.service) == (nc.OPEN, nc.OPEN, nc.OPEN)


def test_replies_of_the_official_build_against_the_sink_mean_open() -> None:
    assert nc.verdict_of(OFFICIAL_LOAD_SINK, OFFICIAL_SERVICE_SINK, sink_hits=2).kind == nc.OPEN
    assert nc.verdict_of(OFFICIAL_LOAD_SINK, OFFICIAL_SERVICE_SINK).kind == nc.OPEN  # 文言だけでも


def test_replies_of_the_no_http_build_mean_sealed() -> None:
    v = nc.verdict_of(NOHTTP_LOAD, NOHTTP_SERVICE)
    assert (v.kind, v.load, v.service) == (nc.SEALED, nc.SEALED, nc.SEALED)


def test_one_open_side_is_enough_to_say_open() -> None:
    assert nc.verdict_of(NOHTTP_LOAD, OFFICIAL_SERVICE).kind == nc.OPEN
    assert nc.verdict_of(OFFICIAL_LOAD, NOHTTP_SERVICE).kind == nc.OPEN


def test_a_request_that_went_through_means_open() -> None:
    # LOAD が 2xx（SILENT なしで失敗するはずの物が通った）・SERVICE が 200 で返った
    assert nc.verdict_of(nc.ProbeReply(204, ""), NOHTTP_SERVICE).kind == nc.OPEN
    assert nc.verdict_of(NOHTTP_LOAD, nc.ProbeReply(200, '{"head":{},"boolean":true}')).kind == nc.OPEN


@pytest.mark.parametrize(
    ("load", "service"),
    [
        (nc.ProbeReply(None, error="ConnectError"), NOHTTP_SERVICE),  # 届かない
        (NOHTTP_LOAD, nc.ProbeReply(None, error="timeout")),
        (nc.ProbeReply(500, "something else"), NOHTTP_SERVICE),  # 想定外の返事
        (NOHTTP_LOAD, nc.ProbeReply(500, "")),
        (nc.ProbeReply(404, "not found"), nc.ProbeReply(404, "not found")),
        (nc.ProbeReply(None, error="timeout"), nc.ProbeReply(None, error="timeout")),
        # 機能が無い文でも、状態が 5xx でなければ信じない
        (nc.ProbeReply(400, "HTTP client is not available"), NOHTTP_SERVICE),
    ],
)
def test_unexpected_or_unreachable_replies_are_unknown_never_sealed(
    load: nc.ProbeReply, service: nc.ProbeReply
) -> None:
    assert nc.verdict_of(load, service).kind == nc.UNKNOWN


def test_probe_statements_go_nowhere_but_a_closed_loopback_port() -> None:
    port = nc.closed_loopback_port()
    load, service = nc.probe_statements(port)
    assert load == f"LOAD <http://127.0.0.1:{port}/asterism-net-check>"
    assert service.startswith(f"ASK {{ SERVICE <http://127.0.0.1:{port}/sparql>")
    for text in (load, service):
        assert "SILENT" not in text.upper()
        assert "INTO" not in text.upper()  # 何も書かない形（機能が在っても、閉じたポートで終わる）
    # そのポートは、取った時点で閉じている
    with socket.socket() as s:
        assert s.connect_ex(("127.0.0.1", port)) != 0


def test_the_probe_never_names_any_host_other_than_loopback() -> None:
    src = Path(nc.__file__).read_text()
    # 宛先の組み立ては 127.0.0.1 の 1 か所だけ（http(s):// の文字列の定数は、その 1 つだけ）
    hosts = {
        node.value
        for node in ast.walk(ast.parse(src))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "://" in node.value
    }
    assert all("127.0.0.1" in h for h in hosts if h.startswith("http")), hosts
    assert "http://127.0.0.1:" in src


# -- 覚え方（ガード） ----------------------------------------------------------


class _Fake:
    def __init__(self, *verdicts: nc.Verdict) -> None:
        self.verdicts = list(verdicts)
        self.calls = 0

    async def __call__(self, url: str) -> nc.Verdict:
        self.calls += 1
        return self.verdicts[min(self.calls - 1, len(self.verdicts) - 1)]


SEALED_V = nc.verdict_of(NOHTTP_LOAD, NOHTTP_SERVICE)
OPEN_V = nc.verdict_of(OFFICIAL_LOAD, OFFICIAL_SERVICE)
UNKNOWN_V = nc.verdict_of(nc.ProbeReply(None, error="x"), nc.ProbeReply(None, error="x"))


def _guard(policy: str, *verdicts: nc.Verdict, ttl: float = 30.0, clock=None) -> tuple[nc.OuterNetGuard, _Fake]:
    fake = _Fake(*verdicts)
    kw = {"clock": clock} if clock else {}
    return nc.OuterNetGuard("http://127.0.0.1:1", policy, ttl_s=ttl, probe=fake, **kw), fake


def test_require_opens_only_for_sealed() -> None:
    assert asyncio.run(_guard("require", SEALED_V)[0].state()) is None
    assert asyncio.run(_guard("require", OPEN_V)[0].state()) == nc.STATE_OPEN
    assert asyncio.run(_guard("require", UNKNOWN_V)[0].state()) == nc.STATE_UNKNOWN


def test_warn_opens_for_everything() -> None:
    for v in (SEALED_V, OPEN_V, UNKNOWN_V):
        assert asyncio.run(_guard("warn", v)[0].state()) is None


def test_unreadable_policy_is_require() -> None:
    assert nc.OuterNetGuard("http://x", "off").policy == nc.POLICY_REQUIRE


def test_a_stale_sealed_is_not_trusted_after_the_store_is_replaced() -> None:
    """外側の子が起こし直されたら、覚えた「つなげない」を信じずに取り直す。"""
    guard, fake = _guard("require", SEALED_V, OPEN_V)

    async def go() -> list[str | None]:
        out = [await guard.state()]
        out.append(await guard.state())  # 覚えている（取り直さない）
        assert fake.calls == 1
        nc.note_store_replaced()  # 見張りが起こし直した
        out.append(await guard.state())
        return out

    assert asyncio.run(go()) == [None, None, nc.STATE_OPEN]
    assert fake.calls == 2


def test_the_result_expires_and_reset_forgets_it() -> None:
    now = [0.0]
    guard, fake = _guard("require", SEALED_V, OPEN_V, OPEN_V, ttl=30.0, clock=lambda: now[0])

    async def go() -> list[str | None]:
        out = [await guard.state()]
        now[0] = 29.0
        out.append(await guard.state())  # まだ新しい
        now[0] = 31.0
        out.append(await guard.state())  # 古くなったので取り直す
        guard.reset()  # 外側が届かなかった・作り直した
        out.append(await guard.state())
        return out

    assert asyncio.run(go()) == [None, None, nc.STATE_OPEN, nc.STATE_OPEN]
    assert fake.calls == 3


def test_product_code_only_reads_the_unset_policy_seam_in_settings() -> None:
    """既定を差し替える口は検査だけが使う。製品のコードは、``Settings`` が既定を**呼んで読む**だけで、
    差し替えない（環境変数でも変えられない）。"""
    root = Path(__file__).resolve().parents[2]
    for rel in ("api/src/asterism_api", "ingest/src/asterism", "mcp/src", "step0/src"):
        for path in (root / rel).rglob("*.py"):
            if path.name == "outer_netcheck.py":
                continue
            text = path.read_text()
            if "UNSET_POLICY" not in text:
                continue
            assert path.name == "main.py", path
            for node in ast.walk(ast.parse(text)):
                targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
                for t in targets:
                    assert not (isinstance(t, ast.Attribute) and t.attr == "UNSET_POLICY"), path
                if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "setattr":
                    assert "UNSET_POLICY" not in ast.unparse(node)
    src = (root / "ingest/src/asterism/outer_netcheck.py").read_text()
    assert "environ" not in src and "getenv" not in src  # この部品は環境変数を読まない


def test_settings_default_is_require_and_only_two_words_are_read() -> None:
    from asterism import outer_netcheck

    assert Settings({}).outer_net_policy == (  # conftest が差し替えた既定（warn）か、製品の既定
        outer_netcheck.UNSET_POLICY()
    )
    assert Settings({"ASTERISM_OUTER_NET_POLICY": "require"}).outer_net_policy == "require"
    assert Settings({"ASTERISM_OUTER_NET_POLICY": " WARN "}).outer_net_policy == "warn"
    assert (
        Settings({"ASTERISM_OUTER_NET_POLICY": "off"}).outer_net_policy
        == outer_netcheck.UNSET_POLICY()
    )  # 読めない値は既定（閉じる側）


@pytest.mark.product_default
def test_product_default_is_require(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings({}).outer_net_policy == "require"
    assert Settings({"ASTERISM_OUTER_NET_POLICY": "nonsense"}).outer_net_policy == "require"


# ---------------------------------------------------------------------------
# 2. 公式の物（本物）

pytestmark_real = pytest.mark.skipif(oxigraph_binary() is None, reason="no oxigraph binary")


class _Decoy:
    """自分で立てた受け口（loopback）。確かめの要求がここへ来たら、宛先が外れている。"""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = int(self.sock.getsockname()[1])
        self.hits = 0
        self._stop = False
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def _run(self) -> None:
        self.sock.settimeout(0.2)
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                continue
            self.hits += 1
            conn.close()

    def close(self) -> None:
        self._stop = True
        self._t.join(timeout=2)
        self.sock.close()


@pytest.fixture
def decoy() -> Iterator[_Decoy]:
    d = _Decoy()
    yield d
    d.close()


def _all_quads(p: Proc) -> list[tuple[str, str, str, str]]:
    rows = p.select("SELECT ?g ?s ?p ?o WHERE { { ?s ?p ?o BIND('' AS ?g) } UNION { GRAPH ?g { ?s ?p ?o } } }")
    return sorted(
        (r.get("g", {}).get("value", ""), r["s"]["value"], r["p"]["value"], r["o"]["value"]) for r in rows
    )


def _graph_names(p: Proc) -> list[str]:
    rows = p.select("SELECT DISTINCT ?g WHERE { GRAPH ?g {} }")
    return sorted(r["g"]["value"] for r in rows)


def test_official_build_is_verdict_open_and_probe_stays_on_loopback(
    real_pair: tuple[Proc, Proc], decoy: _Decoy
) -> None:
    _inner, outer = real_pair
    outer.update('INSERT DATA { GRAPH <https://example.org/g> { <https://example.org/s> <https://example.org/p> "o" } }')
    before = (_all_quads(outer), _graph_names(outer))
    v = asyncio.run(nc.run_probe(outer.url))
    assert v.kind == nc.OPEN, v.detail
    assert (v.load, v.service) == (nc.OPEN, nc.OPEN)
    # 受け口（開いている loopback のポート）には、何も来ない＝宛先は別の閉じたポートだった
    time.sleep(0.3)
    assert decoy.hits == 0
    # LOAD は外側に何も書かない（グラフ・文が増えていない）
    assert (_all_quads(outer), _graph_names(outer)) == before


def test_probe_replies_of_the_official_build_match_the_fixed_values(real_pair: tuple[Proc, Proc]) -> None:
    """固定の値（上の OFFICIAL_*）は、いまの本物の返事と同じ種類か（版を上げて言い回しが変わったら落ちる）。"""
    _inner, outer = real_pair
    v = asyncio.run(nc.run_probe(outer.url))
    assert v.load_reply.status == OFFICIAL_LOAD.status == 500
    assert v.service_reply.status == OFFICIAL_SERVICE.status == 500
    # 受け口（つながれて何も返さずに閉じる）につないだ返事は、接続が切られた文
    assert v.sink_hits >= 1
    assert "reset" in v.load_reply.body.lower() and "reset" in v.service_reply.body.lower()


def test_probe_when_the_store_is_not_reachable_is_unknown() -> None:
    port = nc.closed_loopback_port()
    v = asyncio.run(nc.run_probe(f"http://127.0.0.1:{port}"))
    assert v.kind == nc.UNKNOWN


# -- アプリの形 ----------------------------------------------------------------


def _settings(tmp: Path, inner: Proc, outer: Proc, policy: str | None) -> Settings:
    env = {
        "CSV2RDF_DROP_ROOT": str(tmp / "csv"),
        "CSV2RDF_RDF_ROOT": str(tmp / "rdf"),
        "CSV2RDF_ERROR_ROOT": str(tmp / "errors"),
        "CSV2RDF_JOBS_LOG": str(tmp / "jobs.jsonl"),
        "CSV2RDF_REGISTRY_ROOT": str(tmp / "registry"),
        "CSV2RDF_OXIGRAPH_URL": inner.url,
        "CSV2RDF_SETTLE_S": "0.0",
        "ASTERISM_OUTER_STORE_URL": outer.url,
        "ASTERISM_API_TOKEN": "tok",
    }
    if policy is not None:
        env["ASTERISM_OUTER_NET_POLICY"] = policy
    if policy == "warn":
        env["ASTERISM_ALLOW_DEV_KEY"] = "1"  # サーバの形で warn を通せるのは開発の印があるときだけ
    return Settings(env)


def _wait_built(outer: Proc, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = outer.select(
            "SELECT ?s WHERE { GRAPH <https://kumagallium.github.io/asterism/graph/outer-built> { ?s ?p ?o } } LIMIT 1"
        )
        if rows:
            return
        time.sleep(0.2)
    raise AssertionError("outer store was not built")


def _door_status(c: TestClient) -> int:
    return c.post("/outer/query", content="ASK { ?s ?p ?o }", headers={"Content-Type": "application/sparql-query"}).status_code


def _boot(tmp: Path, inner: Proc, outer: Proc, policy: str | None) -> tuple[int, dict, dict]:
    app = build_app(_settings(tmp, inner, outer, policy), start_watcher=False)
    with TestClient(app) as c:
        _wait_built(outer)
        # 起動時の確かめが済むまで待つ（口の答えは確かめの結果で決まる）
        deadline = time.monotonic() + 30
        while app.state.outer_guard.verdict is None and time.monotonic() < deadline:
            time.sleep(0.1)
        status = _door_status(c)
        health = c.get("/health").json()
        check = c.get("/api/outer/check?deep=false", headers={"X-Asterism-Token": "tok"}).json()
    return status, health, check


def test_official_build_in_the_product_form_keeps_the_door_closed(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    status, health, check = _boot(tmp_path, inner, outer, "require")
    assert status == 503
    assert health["outer_store"] == "net_open"
    assert check["net_check"]["result"] == "open"
    assert check["net_check"]["opens_door"] is False
    assert "reset" in check["net_check"]["detail"].lower()  # 詳しい文は鍵つきの口だけ
    assert "reset" not in str(health).lower()


def test_unspecified_policy_is_closed_like_require(
    tmp_path: Path, real_pair: tuple[Proc, Proc], monkeypatch: pytest.MonkeyPatch
) -> None:
    """方針の指定が無いときの既定は閉じる側（conftest の差し替えを戻した製品の既定）。"""
    inner, outer = real_pair
    monkeypatch.setattr(nc, "UNSET_POLICY", nc.require_by_default)
    status, health, _ = _boot(tmp_path, inner, outer, None)
    assert (status, health["outer_store"]) == (503, "net_open")


def test_official_build_in_the_dev_form_warns_and_opens(
    tmp_path: Path, real_pair: tuple[Proc, Proc], caplog: pytest.LogCaptureFixture
) -> None:
    inner, outer = real_pair
    with caplog.at_level("WARNING"):
        status, health, check = _boot(tmp_path, inner, outer, "warn")
    assert status == 200 and health["outer_store"] == "ok"
    assert check["net_check"]["result"] == "open" and check["net_check"]["opens_door"] is True
    assert any("net check open" in r.getMessage() for r in caplog.records)


def test_rebuild_keeps_the_check_in_force(tmp_path: Path, real_pair: tuple[Proc, Proc]) -> None:
    inner, outer = real_pair
    app = build_app(_settings(tmp_path, inner, outer, "require"), start_watcher=False)
    with TestClient(app) as c:
        _wait_built(outer)
        _wait_health(c, "net_open")
        runs = app.state.outer_guard.runs
        assert c.post("/api/outer/rebuild", headers={"X-Asterism-Token": "tok"}).status_code == 200
        # 作り直しのあとは覚えた結果を捨てる（取り直すまで閉じる＝net_pending）→ 取り直して net_open
        assert c.get("/health").json()["outer_store"] in ("net_pending", "net_open")
        _wait_health(c, "net_open")
        assert app.state.outer_guard.runs > runs  # 作り直しのあとに取り直した


def _wait_health(c: TestClient, want: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    got = ""
    while time.monotonic() < deadline:
        got = c.get("/health").json()["outer_store"]
        if got == want:
            return
        time.sleep(0.1)
    raise AssertionError(f"/health outer_store stayed {got!r}, wanted {want!r}")


# ---------------------------------------------------------------------------
# 3. HTTP クライアントなしの物（無ければ理由つきで飛ばす）

INNER_MARK = "https://example.org/inner-secret/"


def test_nohttp_build_is_verdict_sealed_and_matches_the_fixed_values(
    real_pair_nohttp: tuple[Proc, Proc], decoy: _Decoy
) -> None:
    _inner, outer = real_pair_nohttp
    before = (_all_quads(outer), _graph_names(outer))
    v = asyncio.run(nc.run_probe(outer.url))
    assert v.kind == nc.SEALED, v.detail
    # 固定の値（NOHTTP_*）と同じ種類の本物の返事
    assert v.load_reply.status == NOHTTP_LOAD.status and "http client is not available" in v.load_reply.body.lower()
    assert v.service_reply.status == NOHTTP_SERVICE.status and "is not supported" in v.service_reply.body
    time.sleep(0.3)
    assert decoy.hits == 0
    assert (_all_quads(outer), _graph_names(outer)) == before


def test_nohttp_build_opens_the_door_in_the_product_form(
    tmp_path: Path, real_pair_nohttp: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair_nohttp
    status, health, check = _boot(tmp_path, inner, outer, "require")
    assert status == 200
    assert health["outer_store"] == "ok"
    assert check["net_check"]["result"] == "sealed" and check["net_check"]["opens_door"] is True


def _load_into_outer(outer: Proc, source: str) -> int:
    return httpx.post(
        outer.url + "/update",
        content=f"LOAD <{source}> INTO GRAPH <https://example.org/loaded>",
        headers={"Content-Type": "application/sparql-update"},
        timeout=30,
    ).status_code


def _service_query(outer: Proc, inner_url: str) -> httpx.Response:
    return httpx.post(
        outer.url + "/query",
        content=f"SELECT ?o WHERE {{ SERVICE <{inner_url}/query> {{ GRAPH ?g {{ <{INNER_MARK}s> <{INNER_MARK}p> ?o }} }} }}",
        headers={"Content-Type": "application/sparql-query", "Accept": "application/sparql-results+json"},
        timeout=30,
    )


def _plant(inner: Proc) -> None:
    inner.update(f'INSERT DATA {{ GRAPH <{INNER_MARK}g> {{ <{INNER_MARK}s> <{INNER_MARK}p> "inner-only" }} }}')


def test_outer_cannot_reach_the_inner_store_even_when_asked_directly(
    real_pair_nohttp: tuple[Proc, Proc],
) -> None:
    """戸口が破られた場合の守り: 戸口を通さず、外側の Oxigraph へ直に `SERVICE`／`LOAD` を投げても、
    内側に置いた目印は読めない。"""
    inner, outer = real_pair_nohttp
    _plant(inner)
    r = _service_query(outer, inner.url)
    assert "inner-only" not in r.text
    assert "is not supported" in r.text
    # SILENT でも読めない（空になるだけ）
    r2 = httpx.post(
        outer.url + "/query",
        content=f"SELECT ?o WHERE {{ SERVICE SILENT <{inner.url}/query> {{ GRAPH ?g {{ <{INNER_MARK}s> <{INNER_MARK}p> ?o }} }} }}",
        headers={"Content-Type": "application/sparql-query", "Accept": "application/sparql-results+json"},
        timeout=30,
    )
    assert "inner-only" not in r2.text
    # LOAD（内側の Graph Store の口から引く）
    assert _load_into_outer(outer, f"{inner.url}/store?graph={INNER_MARK}g") >= 400
    assert _load_into_outer(outer, f"{inner.url}/store?default") >= 400
    # LOAD SILENT は 204 で無視される（何も入らない）
    httpx.post(
        outer.url + "/update",
        content=f"LOAD SILENT <{inner.url}/store?graph={INNER_MARK}g> INTO GRAPH <https://example.org/loaded>",
        headers={"Content-Type": "application/sparql-update"},
        timeout=30,
    )
    assert all("inner-only" not in q[3] for q in _all_quads(outer))
    assert "https://example.org/loaded" not in _graph_names(outer)


def test_positive_control_the_official_build_can_reach_the_inner_store(
    real_pair: tuple[Proc, Proc],
) -> None:
    """対照: 公式の物なら、同じ問いで内側の目印が読める（この検査が「読めてしまう」を検出できる証拠）。"""
    inner, outer = real_pair
    _plant(inner)
    r = _service_query(outer, inner.url)
    assert "inner-only" in r.text
    assert _load_into_outer(outer, f"{inner.url}/store?graph={INNER_MARK}g") < 300
    assert any("inner-only" in q[3] for q in _all_quads(outer))


def test_nohttp_build_still_answers_ordinary_queries_updates_and_graph_store(
    real_pair_nohttp: tuple[Proc, Proc],
) -> None:
    _inner, outer = real_pair_nohttp
    outer.update('INSERT DATA { GRAPH <https://example.org/g> { <https://example.org/s> <https://example.org/p> "v" } }')
    assert outer.select("SELECT ?o WHERE { GRAPH <https://example.org/g> { ?s ?p ?o } }")[0]["o"]["value"] == "v"
    r = httpx.post(
        outer.url + "/store?graph=https://example.org/g2",
        content=b'<https://example.org/a> <https://example.org/b> "c" .\n',
        headers={"Content-Type": "application/n-triples"},
        timeout=30,
    )
    assert r.status_code < 300
    assert nohttp_binary() is not None


# ---------------------------------------------------------------------------
# 4. デスクトップ（asterism-local）の形: どの形かの決め方・外側用のバイナリ・起こし直し

from asterism_api import local as local_mod  # noqa: E402


@pytest.mark.parametrize(
    ("env", "want"),
    [
        ({}, "warn"),  # 手元で公式の Oxigraph（開発の形）
        ({"ASTERISM_OXIGRAPH_OUTER_BIN": "/x/oxigraph-outer"}, "require"),  # 外側用のバイナリが渡された（束ねた形）
        ({"ASTERISM_OUTER_NET_POLICY": "require"}, "require"),  # 製品の入口が明示
        ({"ASTERISM_OUTER_NET_POLICY": "require", "ASTERISM_OXIGRAPH_OUTER_BIN": "/x"}, "require"),
        ({"ASTERISM_OUTER_NET_POLICY": "warn"}, "warn"),  # 開発の入口が明示
        ({"ASTERISM_OUTER_NET_POLICY": "off"}, "require"),  # 読めない値は閉じる側
        ({"ASTERISM_OUTER_NET_POLICY": "  "}, "warn"),
    ],
)
def test_local_policy_resolution(env: dict[str, str], want: str) -> None:
    assert local_mod.resolve_outer_net_policy(env) == want


def test_local_uses_the_bundled_no_http_binary_for_the_outer_child(tmp_path: Path) -> None:
    fake = tmp_path / "oxigraph-outer"
    fake.write_text("")
    env = {"ASTERISM_OXIGRAPH_OUTER_BIN": str(fake)}
    assert local_mod.find_outer_oxigraph_binary("/official", "require", env) == str(fake)
    assert local_mod.find_outer_oxigraph_binary("/official", "warn", env) == str(fake)


def test_bundled_form_without_the_outer_binary_starts_no_outer_store(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    for env in ({}, {"ASTERISM_OXIGRAPH_OUTER_BIN": str(tmp_path / "missing")}):
        assert local_mod.find_outer_oxigraph_binary("/official", "require", env) is None


def test_dev_form_falls_back_to_the_official_binary_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("WARNING"):
        assert local_mod.find_outer_oxigraph_binary("/official", "warn", {}) == "/official"
        assert (
            local_mod.find_outer_oxigraph_binary(
                "/official", "warn", {"ASTERISM_OXIGRAPH_OUTER_BIN": str(tmp_path / "missing")}
            )
            == "/official"
        )
    assert any("dev form" in r.getMessage() for r in caplog.records)


def test_local_env_carries_the_policy_only_when_given() -> None:
    home = Path("/h")
    assert "ASTERISM_OUTER_NET_POLICY" not in local_mod.local_env(home, "http://127.0.0.1:1", "t")
    got = local_mod.local_env(home, "http://127.0.0.1:1", "t", outer_net_policy="require")
    assert got["ASTERISM_OUTER_NET_POLICY"] == "require"


def test_no_outer_store_means_the_outer_door_is_closed(tmp_path: Path, real_pair: tuple[Proc, Proc]) -> None:
    """束ねた形で外側用のバイナリが無ければ、外側を起こさない（URL 無し）＝外側の口は 503・`unset`。"""
    inner, _outer = real_pair
    env = _settings(tmp_path, inner, _outer, "require")
    env.outer_store_url = None
    app = build_app(env, start_watcher=False)
    with TestClient(app) as c:
        assert _door_status(c) == 503
        assert c.get("/health").json()["outer_store"] == "unset"


def test_supervisor_restart_invalidates_a_remembered_sealed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Child:
        def __init__(self, code: int | None) -> None:
            self.code = code
            self.returncode = code
            self.pid = 1

        def poll(self) -> int | None:
            return self.code

    monkeypatch.setattr(local_mod, "spawn_outer_store", lambda *a, **k: ("http://127.0.0.1:9", _Child(None)))
    sup = local_mod.OuterSupervisor("/b", tmp_path, "http://127.0.0.1:9", _Child(1), interval_s=0.01)  # type: ignore[arg-type]
    guard, fake = _guard("require", SEALED_V, OPEN_V)
    assert asyncio.run(guard.state()) is None  # 「つなげない」を覚えた
    sup.start()
    deadline = time.monotonic() + 5
    while sup.restarts == 0 and time.monotonic() < deadline:
        time.sleep(0.02)
    sup._stop.set()
    assert sup.restarts == 1
    assert asyncio.run(guard.state()) == nc.STATE_OPEN  # 差し替わった物は、取り直して判定
    assert fake.calls == 2


# -- 戸口と確かめの受け渡し -------------------------------------------------------


class _RecordingGate:
    def __init__(self, answer: str | None) -> None:
        self.answer, self.asked, self.resets = answer, 0, 0

    def peek(self) -> str | None:
        self.asked += 1
        if self.answer == "raise":
            raise RuntimeError("boom")
        return self.answer

    def reset(self) -> None:
        self.resets += 1


def test_door_forgets_a_remembered_check_when_the_outer_store_is_not_reachable() -> None:
    """外側が届かない間に差し替わったかもしれない物の「つなげない」を、覚えたままにしない。"""
    from asterism_api.outer_door import DoorSettings, OuterDoor

    async def go() -> tuple[str, _RecordingGate]:
        door = OuterDoor(DoorSettings.from_env(f"http://127.0.0.1:{nc.closed_loopback_port()}"))
        gate = _RecordingGate(None)
        door.set_gate(gate)
        try:
            return (await door.view()).state, gate
        finally:
            await door.aclose()

    state, gate = asyncio.run(go())
    assert state == "down" and gate.resets == 1 and gate.asked == 0


def test_door_asks_the_gate_only_when_the_outer_store_is_otherwise_ready(
    real_pair: tuple[Proc, Proc],
) -> None:
    from asterism_api.outer_door import DoorSettings, OuterDoor

    _inner, outer = real_pair
    outer.update(
        "INSERT DATA { GRAPH <https://kumagallium.github.io/asterism/graph/outer-built> "
        "{ <https://kumagallium.github.io/asterism/outer-built/self> "
        "<https://kumagallium.github.io/asterism/outer-built/at> \"2026-12-01T00:00:00Z\" } }"
    )

    async def go(answer: str | None) -> tuple[str, int]:
        door = OuterDoor(DoorSettings.from_env(outer.url))
        gate = _RecordingGate(answer)
        door.set_gate(gate)
        try:
            return (await door.view()).state, gate.asked
        finally:
            await door.aclose()

    # 出来た印（と、つないだ先の印）が無ければ ``building``/``down`` のまま・確かめには聞かない
    state, asked = asyncio.run(go("net_open"))
    assert state in ("building", "down") and asked == 0


# ---------------------------------------------------------------------------
# 5. サーバの形で `warn` を外せるのは、開発の印（ASTERISM_ALLOW_DEV_KEY=1）があるときだけ


@pytest.mark.parametrize(
    ("warn", "single", "dev", "refused"),
    [
        (True, False, False, True),  # サーバの形・印なしの warn → 失敗
        (True, False, True, False),  # 開発の印あり → 通る
        (False, False, False, False),  # require／未指定 → 通る
        (True, True, False, False),  # デスクトップ（単一ユーザー）は対象外（殻が require を渡す）
    ],
)
def test_server_form_refuses_warn_without_the_dev_mark(warn: bool, single: bool, dev: bool, refused: bool) -> None:
    kw = {"warn_requested": warn, "single_user": single, "allow_dev": dev}
    if refused:
        with pytest.raises(nc.NetPolicyRefused, match="開発の印"):
            nc.ensure_policy_allowed(**kw)
    else:
        nc.ensure_policy_allowed(**kw)


def _server_env(tmp: Path, url: str, **extra: str) -> dict[str, str]:
    return {
        "CSV2RDF_DROP_ROOT": str(tmp / "csv"),
        "CSV2RDF_RDF_ROOT": str(tmp / "rdf"),
        "CSV2RDF_ERROR_ROOT": str(tmp / "errors"),
        "CSV2RDF_JOBS_LOG": str(tmp / "jobs.jsonl"),
        "CSV2RDF_REGISTRY_ROOT": str(tmp / "registry"),
        "CSV2RDF_OXIGRAPH_URL": url,
        "ASTERISM_OUTER_STORE_URL": url,
        "ASTERISM_API_TOKEN": "a-long-random-token",
        **extra,
    }


def test_uvicorn_factory_start_fails_with_warn_and_no_dev_mark(tmp_path: Path) -> None:
    url = f"http://127.0.0.1:{nc.closed_loopback_port()}"
    app = build_app(Settings(_server_env(tmp_path, url, ASTERISM_OUTER_NET_POLICY="warn")), start_watcher=False)
    with pytest.raises(nc.NetPolicyRefused), TestClient(app):
        pass


def test_asterism_api_entry_fails_with_a_fixed_message(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from asterism_api import main as main_mod

    for k, v in _server_env(Path("/nonexistent"), "http://127.0.0.1:9", ASTERISM_OUTER_NET_POLICY="warn").items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("ASTERISM_ALLOW_DEV_KEY", raising=False)
    monkeypatch.delenv("ASTERISM_SINGLE_USER", raising=False)
    assert main_mod._main([]) == 2
    err = capsys.readouterr().err
    assert nc.NET_POLICY_REFUSED_MESSAGE in err and "a-long-random-token" not in err


def test_dev_mark_lets_warn_through_with_a_warning_and_opens(
    tmp_path: Path, real_pair: tuple[Proc, Proc], caplog: pytest.LogCaptureFixture
) -> None:
    inner, outer = real_pair
    env = _server_env(tmp_path, inner.url, ASTERISM_OUTER_NET_POLICY="warn", ASTERISM_ALLOW_DEV_KEY="1")
    env["ASTERISM_OUTER_STORE_URL"] = outer.url
    app = build_app(Settings(env), start_watcher=False)
    with caplog.at_level("WARNING"), TestClient(app) as c:
        _wait_built(outer)
        deadline = time.monotonic() + 30
        while app.state.outer_guard.verdict is None and time.monotonic() < deadline:
            time.sleep(0.1)
        assert _door_status(c) == 200
    assert any("net check open" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# 6. 宛先のポートを先取りされても騙されない（api が確かめの間、受け口を握る）

import http.server  # noqa: E402
import json  # noqa: E402
import socketserver  # noqa: E402


class _Attacker:
    """宛先のポートを先取りして、決まった返事を返す偽の受け口。mode: ``err500``（機能が無い文を 500 で）／``ttl``（200 で Turtle）。"""

    def __init__(self, mode: str) -> None:
        self.hits = 0
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a: object) -> None:
                pass

            def _do(self) -> None:
                outer.hits += 1
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                if mode == "ttl":
                    if "sparql" in self.path:
                        body = json.dumps({"head": {"vars": ["s"]}, "results": {"bindings": []}}).encode()
                        ctype = "application/sparql-results+json"
                    else:
                        body = b'<http://marker/s> <http://marker/p> "MARKER-ATTACKER" .\n'
                        ctype = "text/turtle"
                    self.send_response(200)
                else:
                    body = b"HTTP client is not available. Enable the feature 'http-client' The service <x> is not supported"
                    ctype = "text/plain"
                    self.send_response(500)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = _do

        class Sv(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        self.srv = Sv(("127.0.0.1", 0), H)
        self.port = int(self.srv.server_address[1])
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


@pytest.mark.parametrize("mode", ["err500", "ttl"])
def test_a_squatter_on_the_destination_port_cannot_make_the_official_build_sealed(
    real_pair: tuple[Proc, Proc], monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """旧い作り（閉じたポートを取ってから使う）では、そのポートを先取りした偽の受け口の 500／200 で
    公式の物が sealed と判定された／外側に 1 文書かれた。いまは api が受け口を握るので、先取りできない。"""
    _inner, outer = real_pair
    attacker = _Attacker(mode)
    try:
        # 旧い作りが「閉じたポート」を取る場所を、攻撃者のポートにする（先取りの再現）
        monkeypatch.setattr(nc, "closed_loopback_port", lambda: attacker.port)
        before = (_all_quads(outer), _graph_names(outer))
        v = asyncio.run(nc.run_probe(outer.url))
        assert v.kind == nc.OPEN, v.detail
        assert v.sink_hits >= 1
        assert attacker.hits == 0  # 攻撃者の受け口には、何も行かない
        assert (_all_quads(outer), _graph_names(outer)) == before  # 外側に何も書かれていない
    finally:
        attacker.close()


def test_a_hit_on_the_sink_means_open_whatever_the_replies_say() -> None:
    """偽られた「つなげない」の文でも、受け口につながれたら open（文言に依らない）。"""
    assert nc.verdict_of(NOHTTP_LOAD, NOHTTP_SERVICE, sink_hits=1).kind == nc.OPEN
    assert nc.verdict_of(NOHTTP_LOAD, NOHTTP_SERVICE, sink_hits=0).kind == nc.SEALED


def test_nohttp_build_never_touches_the_sink(real_pair_nohttp: tuple[Proc, Proc]) -> None:
    _inner, outer = real_pair_nohttp
    v = asyncio.run(nc.run_probe(outer.url))
    assert v.kind == nc.SEALED and v.sink_hits == 0


def test_non_loopback_outer_url_uses_the_closed_port_form(monkeypatch: pytest.MonkeyPatch) -> None:
    """compose の形（外側が別のコンテナ）は、受け口を握らず、いま閉じているポートを宛先にする。"""
    assert nc.is_loopback_url("http://127.0.0.1:7878") and nc.is_loopback_url("http://localhost:1")
    assert not nc.is_loopback_url("http://oxigraph-outer:7878")
    seen: list[str] = []

    async def fake_post(client: object, path: str, ctype: str, text: str) -> nc.ProbeReply:
        seen.append(text)
        return NOHTTP_LOAD if path == "/update" else NOHTTP_SERVICE

    monkeypatch.setattr(nc, "_post", fake_post)
    monkeypatch.setattr(nc, "closed_loopback_port", lambda: 54321)
    v = asyncio.run(nc.run_probe("http://oxigraph-outer:7878"))
    assert v.kind == nc.SEALED and all(":54321/" in t for t in seen)


# ---------------------------------------------------------------------------
# 7. 待たない（/health と戸口）・起動の順・確かめの失敗は閉じる


def test_peek_does_not_wait_and_returns_pending_until_a_result_exists() -> None:
    gate = asyncio.Event()

    async def slow(url: str) -> nc.Verdict:
        await gate.wait()
        return SEALED_V

    guard = nc.OuterNetGuard("http://127.0.0.1:1", "require", probe=slow)

    async def go() -> list[str | None]:
        t0 = time.monotonic()
        out = [guard.peek()]  # 結果なし→待たずに net_pending・裏で確かめ
        assert time.monotonic() - t0 < 0.5
        out.append(guard.peek())  # まだ走っている（1 本だけ）
        gate.set()
        for _ in range(100):
            if guard.verdict is not None:
                break
            await asyncio.sleep(0.01)
        out.append(guard.peek())
        return out

    assert asyncio.run(go()) == [nc.STATE_PENDING, nc.STATE_PENDING, None]


def test_peek_in_dev_form_never_closes_while_pending() -> None:
    async def go() -> str | None:
        guard, _ = _guard("warn", OPEN_V)
        return guard.peek()

    assert asyncio.run(go()) is None


def test_peek_serves_the_old_result_while_refreshing_after_the_ttl_but_drops_it_on_replace() -> None:
    now = [0.0]
    guard, fake = _guard("require", SEALED_V, OPEN_V, ttl=30.0, clock=lambda: now[0])

    async def go() -> list[str | None]:
        await guard.check()
        now[0] = 31.0
        out = [guard.peek()]  # 古いが、裏で取り直しながら前の結果で答える
        for _ in range(100):
            await asyncio.sleep(0.01)
            if fake.calls >= 2:
                break
        out.append(guard.peek())
        nc.note_store_replaced()
        out.append(guard.peek())  # 差し替わったら、前の結果は信じない
        return out

    assert asyncio.run(go()) == [None, nc.STATE_OPEN, nc.STATE_PENDING]


def test_a_failing_probe_is_unknown_and_closes() -> None:
    async def boom(url: str) -> nc.Verdict:
        raise RuntimeError("x")

    guard = nc.OuterNetGuard("http://127.0.0.1:1", "require", probe=boom)
    assert asyncio.run(guard.state()) == nc.STATE_UNKNOWN


def _door_in_state(gate: object | None, state: str = "ok"):  # type: ignore[no-untyped-def]
    from asterism_api.outer_door import DoorSettings, OuterDoor, OuterView

    door = OuterDoor(DoorSettings.from_env("http://127.0.0.1:9"))

    async def fake_view() -> OuterView:
        return OuterView(state)

    door._view_of_store = fake_view  # type: ignore[method-assign]
    door.set_gate(gate)  # type: ignore[arg-type]
    return door


@pytest.mark.parametrize(
    ("answer", "want"),
    [(None, "ok"), ("net_open", "net_open"), ("net_pending", "net_pending"), ("raise", "net_unknown")],
)
def test_door_view_closes_when_the_check_raises_or_refuses(answer: str | None, want: str) -> None:
    """確かめが例外を投げたら**閉じる**（net_unknown）。開けるのは None の答えだけ。"""

    async def go() -> str:
        door = _door_in_state(_RecordingGate(answer))
        try:
            return (await door.view()).state
        finally:
            await door.aclose()

    assert asyncio.run(go()) == want


def test_startup_checks_before_the_first_sync() -> None:
    """起動では、外側の最初の合わせの前に 1 回確かめる（ADR §16.3）。"""
    from asterism_api.main import _outer_startup_sync

    log: list[str] = []

    class _Res:
        copied: tuple[str, ...] = ()
        dropped: tuple[str, ...] = ()

    class _Mirror:
        last_error = None

        async def ensure_built(self) -> _Res:
            log.append("sync")
            return _Res()

    class _Guard:
        async def check(self, *, force: bool = False) -> None:
            log.append(f"check(force={force})")

    asyncio.run(_outer_startup_sync(_Mirror(), _Guard()))  # type: ignore[arg-type]
    assert log == ["check(force=True)", "sync"]
