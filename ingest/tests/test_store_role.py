"""つないだ先のストアの「印」（内側／外側）の検査。

同じ本文を 2 つのストアで走らせる:

* ``rdflib`` — 常に走る（CI）。rdflib の Dataset の代役。
* ``oxigraph`` — 本物の Oxigraph。``ASTERISM_OXIGRAPH_BIN``（なければ PATH の ``oxigraph``）が
  あるときだけ走る。一時フォルダの store で起動する。例::

      ASTERISM_OXIGRAPH_BIN=/Applications/Asterism.app/Contents/Resources/backend/oxigraph \\
          uv run --extra dev pytest tests/test_store_role.py

代役だけで通って本物で落ちる差が無いように、印の検査は本物で必ず 1 回走らせる。
最後の ``real`` の節は、URL から作る型（``InnerStore`` など）の検査で、本物だけで走る。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest
import rdflib
import rdflib.plugins.sparql

from asterism import substrate
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from asterism.store_copy import OuterStoreWriter
from asterism.store_inner import InnerStore
from asterism.store_outer import OuterStore
from asterism.store_role import (
    RECOVERY_UPDATE,
    ROLE_INNER,
    ROLE_OUTER,
    STORE_ROLE_GRAPH,
    STORE_ROLE_PREDICATE,
    STORE_SUBJECT,
    StoreRoleError,
    ensure_seal,
    read_roles,
    seal_update,
    verify_clients,
    verify_stores,
)

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


def _oxigraph_binary() -> str | None:
    override = (os.environ.get("ASTERISM_OXIGRAPH_BIN") or "").strip()
    if override:
        path = Path(override).expanduser()
        return str(path) if path.is_file() else shutil.which(override)
    return shutil.which("oxigraph")


class _RdflibClient:
    """rdflib の Dataset の上の SELECT/UPDATE。読む前に 1 回譲る（同時の書き手が交互に走る）。"""

    def __init__(self, ds: rdflib.Dataset | None = None) -> None:
        self.ds = ds if ds is not None else rdflib.Dataset()
        self.updates: list[str] = []
        self.selects = 0

    async def sparql_select(self, query: str) -> dict[str, object]:
        await asyncio.sleep(0)
        self.selects += 1
        raw = self.ds.query(query).serialize(format="json")
        return json.loads(raw.decode() if isinstance(raw, bytes) else raw)  # type: ignore[no-any-return]

    async def sparql_update(self, update: str) -> None:
        await asyncio.sleep(0)
        self.updates.append(update)
        # rdflib 7.3.0 から、既定のグラフを「全部の和」と見る設定（既定で真）のまま
        # ``INSERT DATA { 三つ組 }`` を流すと、Dataset が三つ組を四つ組として受けて ValueError に
        # なる（上流の不具合 RDFLib/rdflib#2019・直しの PR RDFLib/rdflib#3755・未リリース）。
        # 更新の間だけ、既定のグラフを Dataset の既定のグラフそのものにする（どの版でも動く）。
        # 問い（SELECT）の見え方は変えない。この作り物は 1 つのスレッドで使う（設定は全体の物）。
        prev = rdflib.plugins.sparql.SPARQL_DEFAULT_GRAPH_UNION
        rdflib.plugins.sparql.SPARQL_DEFAULT_GRAPH_UNION = False
        try:
            self.ds.update(update)
        finally:
            rdflib.plugins.sparql.SPARQL_DEFAULT_GRAPH_UNION = prev


class _Barrier:
    """両方の書き手が読み終えるまで、どちらの更新も流さない（本物でも読み→書きを確実に重ねる）。"""

    def __init__(self, inner: _RdflibClient | OxigraphClient, barrier: asyncio.Barrier) -> None:
        self._inner = inner
        self._barrier = barrier

    async def sparql_select(self, query: str) -> dict[str, object]:
        return await self._inner.sparql_select(query)

    async def sparql_update(self, update: str) -> None:
        await self._barrier.wait()
        await self._inner.sparql_update(update)


class _Backend:
    """テストが触るストア 1 つ。``url`` は本物のときだけ。"""

    def __init__(self, kind: str, tmp_path: Path, name: str) -> None:
        self.kind = kind
        self.url: str | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self.client: _RdflibClient | OxigraphClient
        if kind == "rdflib":
            self.client = _RdflibClient()
        else:
            self._location = tmp_path / name
            self._start()
            self.client = OxigraphClient(OxigraphConfig(base_url=self.url or ""))

    def alias(self) -> _RdflibClient | OxigraphClient:
        """同じストアを指す、別のクライアント（同じストアを 2 つに渡す場合）。"""
        if isinstance(self.client, _RdflibClient):
            return _RdflibClient(self.client.ds)
        url = (self.url or "").replace("127.0.0.1", "localhost")
        return OxigraphClient(OxigraphConfig(base_url=url))

    def _start(self) -> None:
        binary = _oxigraph_binary()
        assert binary is not None
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        self.url = f"http://127.0.0.1:{port}"
        self._proc = subprocess.Popen(
            [binary, "serve", "--location", str(self._location), "--bind", f"127.0.0.1:{port}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                pytest.fail(f"oxigraph exited early (code {self._proc.returncode})")
            try:
                httpx.get(self.url + "/", timeout=0.5)
                return
            except httpx.HTTPError:
                time.sleep(0.1)
        self.stop()
        pytest.fail("oxigraph did not become ready")

    def stop(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=5)
        self._proc = None

    async def close(self) -> None:
        if isinstance(self.client, OxigraphClient):
            await self.client.aclose()
        self.stop()

    async def put_named(self, graph: str = "https://ex/g") -> None:
        await self.client.sparql_update(
            f'INSERT DATA {{ GRAPH <{graph}> {{ <https://ex#s> <https://ex#p> "v" }} }}'
        )

    async def put_default(self) -> None:
        await self.client.sparql_update('INSERT DATA { <https://ex#s> <https://ex#p> "v" }')

    async def roles(self) -> tuple[str, ...]:
        return await read_roles(self.client)

    async def seal_triples(self) -> int:
        data = await self.client.sparql_select(
            f"SELECT (COUNT(*) AS ?c) WHERE {{ GRAPH <{STORE_ROLE_GRAPH}> {{ ?s ?p ?o }} }}"
        )
        return int(data["results"]["bindings"][0]["c"]["value"])  # type: ignore[index]


@pytest.fixture(
    params=[
        "rdflib",
        pytest.param(
            "oxigraph",
            marks=pytest.mark.skipif(
                _oxigraph_binary() is None,
                reason="no oxigraph binary (ASTERISM_OXIGRAPH_BIN / PATH)",
            ),
        ),
    ]
)
async def make(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[Callable[[str], _Backend]]:
    made: list[_Backend] = []

    def _make(name: str) -> _Backend:
        b = _Backend(request.param, tmp_path, name)
        made.append(b)
        return b

    try:
        yield _make
    finally:
        for b in made:
            await b.close()


# ---------------------------------------------------------------------------
# 印の検査（5 つの場合）


async def test_existing_unsealed_store_becomes_inner(make: Callable[[str], _Backend]) -> None:
    inner = make("inner")
    await inner.put_named()
    await inner.put_default()
    await verify_clients(inner.client)
    assert await inner.roles() == (ROLE_INNER,)
    assert await inner.seal_triples() == 1
    await verify_clients(inner.client)  # 2 回目は何も足さない
    assert await inner.seal_triples() == 1


async def test_store_with_data_cannot_be_outer_and_nothing_is_written(
    make: Callable[[str], _Backend],
) -> None:
    inner = make("inner")
    stray = make("stray")
    await inner.put_named()
    await stray.put_named()  # データのあるストアを外側として渡す
    with pytest.raises(StoreRoleError, match="外側にできない"):
        await verify_clients(inner.client, stray.client)
    # 書く前に両方を読む: 内側にも印は付いていない
    assert await inner.roles() == ()
    assert await stray.roles() == ()


async def test_default_graph_only_data_also_counts_as_not_empty(
    make: Callable[[str], _Backend],
) -> None:
    inner = make("inner")
    stray = make("stray")
    if isinstance(stray.client, _RdflibClient):
        # 代役の限界: rdflib の Dataset は、INSERT DATA で入れた既定グラフの三つ組を SPARQL の
        # 既定グラフの問いで返さない。本物の Oxigraph でだけ確かめる。
        pytest.skip("rdflib Dataset hides default-graph triples from SPARQL")
    await stray.put_default()
    with pytest.raises(StoreRoleError, match="外側にできない"):
        await verify_clients(inner.client, stray.client)
    assert await inner.roles() == ()


async def test_opposite_seal_stops(make: Callable[[str], _Backend]) -> None:
    a = make("a")
    b = make("b")
    await ensure_seal(a.client, ROLE_OUTER, write=True, label="x")
    await ensure_seal(b.client, ROLE_INNER, write=True, label="y")
    # 外側の印のストアを内側として
    with pytest.raises(StoreRoleError, match="ASTERISM_INNER_STORE_URL"):
        await verify_clients(a.client)
    # 内側の印のストアを外側として
    with pytest.raises(StoreRoleError, match="ASTERISM_OUTER_STORE_URL"):
        await verify_clients(make("fresh").client, b.client)


async def test_same_store_passed_twice_stops(make: Callable[[str], _Backend]) -> None:
    s = make("s")
    # 同じ客体: 何も読む前に止まる
    with pytest.raises(StoreRoleError, match="同じストア"):
        await verify_clients(s.client, s.client)
    assert await s.roles() == ()
    # 別の入り口から同じ（空の）ストア: 内側に書いたあと、外側を書く前の読み直しで止まる
    twin = s.alias()
    with pytest.raises(StoreRoleError):
        await verify_clients(s.client, twin)
    assert await s.roles() == (ROLE_INNER,)
    if isinstance(twin, _RdflibClient):
        assert twin.updates == []  # 外側の印を書きに行っていない
    assert await s.seal_triples() == 1


async def test_two_concurrent_writers_never_leave_two_seals(
    make: Callable[[str], _Backend],
) -> None:
    s = make("s")
    # 両方が読み終えてから、両方が書く（本物の Oxigraph は、条件つきの更新でも両方入れる）
    barrier = asyncio.Barrier(2)
    results = await asyncio.gather(
        ensure_seal(_Barrier(s.client, barrier), ROLE_INNER, write=True, label="a"),
        ensure_seal(_Barrier(s.alias(), barrier), ROLE_OUTER, write=True, label="b"),
        return_exceptions=True,
    )
    failures = [r for r in results if isinstance(r, BaseException)]
    assert failures
    assert all(isinstance(f, StoreRoleError) for f in failures)
    assert await s.seal_triples() <= 1  # 印が 2 つ並んだまま残らない
    assert len(await s.roles()) <= 1
    # やり直せる: 印が無いか 1 つだけなので、内側として開ける（外側の印が残ったなら止まる）
    if await s.roles() == ():
        await verify_clients(s.client)
        assert await s.roles() == (ROLE_INNER,)


async def test_seal_update_itself_is_conditional(make: Callable[[str], _Backend]) -> None:
    # 条件つきの更新そのもの: 印がもうあれば入らない・外側はデータがあれば入らない
    s = make("s")
    await s.client.sparql_update(seal_update(ROLE_INNER))
    await s.client.sparql_update(seal_update(ROLE_OUTER))
    assert await s.roles() == (ROLE_INNER,)
    assert await s.seal_triples() == 1
    t = make("t")
    await t.put_named()
    await t.client.sparql_update(seal_update(ROLE_OUTER))
    assert await t.roles() == ()  # 空でないストアには外側の印が入らない
    await t.client.sparql_update(seal_update(ROLE_INNER))
    assert await t.roles() == (ROLE_INNER,)  # 内側は空でなくても入る


async def test_later_writer_withdraws_its_own_seal_only(make: Callable[[str], _Backend]) -> None:
    s = make("s")
    # 先に別の印が付いた（条件を通り抜けた）あとに自分の印が並んだ場合を作る
    await s.client.sparql_update(seal_update(ROLE_INNER))
    twin = s.alias()
    # 条件を外した更新で外側を並べる（本物の同時の場合と同じ姿）
    await twin.sparql_update(
        f"INSERT DATA {{ GRAPH <{STORE_ROLE_GRAPH}> "
        f'{{ <{STORE_SUBJECT}> <{STORE_ROLE_PREDICATE}> "outer" }} }}'
    )
    assert await s.seal_triples() == 2
    # 外側の書き手が読み直して気づく: 自分の分だけ取り下げる
    from asterism.store_role import _seal_and_confirm

    with pytest.raises(StoreRoleError, match="取り下げた"):
        await _seal_and_confirm(twin, ROLE_OUTER, label="b")
    assert await s.roles() == (ROLE_INNER,)


async def test_both_stores_are_read_before_either_is_written(
    make: Callable[[str], _Backend],
) -> None:
    inner = make("inner")
    outer = make("outer")
    await outer.put_named()
    if isinstance(inner.client, _RdflibClient):
        before = len(inner.client.updates)
    with pytest.raises(StoreRoleError):
        await verify_clients(inner.client, outer.client)
    if isinstance(inner.client, _RdflibClient):
        assert len(inner.client.updates) == before  # 更新は 1 回も流れていない
    assert await inner.roles() == ()


async def test_empty_outer_is_sealed_outer_and_inner_sealed_inner(
    make: Callable[[str], _Backend],
) -> None:
    inner = make("inner")
    outer = make("outer")
    await inner.put_named()
    await verify_clients(inner.client, outer.client)
    assert await inner.roles() == (ROLE_INNER,)
    assert await outer.roles() == (ROLE_OUTER,)
    await verify_clients(inner.client, outer.client)  # 付いたあとも通る（外側にデータがあっても）
    await outer.put_named()
    await verify_clients(inner.client, outer.client)


async def test_outer_reader_does_not_write(make: Callable[[str], _Backend]) -> None:
    outer = make("outer")
    await ensure_seal(outer.client, ROLE_OUTER, write=False, label="o")
    assert await outer.roles() == ()  # 空で印なしは通すが、書かない
    await outer.put_named()
    with pytest.raises(StoreRoleError):  # データがあって印なしは外側にできない
        await ensure_seal(outer.client, ROLE_OUTER, write=False, label="o")
    assert await outer.roles() == ()


async def test_two_seals_stop_and_recovery_update_clears(
    make: Callable[[str], _Backend],
) -> None:
    s = make("s")
    for role in (ROLE_INNER, ROLE_OUTER):
        await s.client.sparql_update(
            f"INSERT DATA {{ GRAPH <{STORE_ROLE_GRAPH}> "
            f"{{ <https://kumagallium.github.io/asterism/store> "
            f'<https://kumagallium.github.io/asterism/vocab#storeRole> "{role}" }} }}'
        )
    with pytest.raises(StoreRoleError, match="印が複数"):
        await verify_clients(s.client)
    await s.client.sparql_update(RECOVERY_UPDATE)  # 人が止めたあとに流す回復の手順
    assert await s.roles() == ()
    await verify_clients(s.client)
    assert await s.roles() == (ROLE_INNER,)


async def test_seal_is_invisible_to_the_citable_read_scope(
    make: Callable[[str], _Backend],
) -> None:
    s = make("s")
    await verify_clients(s.client)
    q = await substrate.canonical_merge_query(s.client, "SELECT ?s ?p ?o WHERE { ?s ?p ?o }")
    data = await s.client.sparql_select(q)
    assert data["results"]["bindings"] == []  # type: ignore[index]
    with pytest.raises(ValueError):
        await substrate.canonical_merge_query(s.client, "SELECT * WHERE { GRAPH ?g { ?s ?p ?o } }")


async def test_verify_stores_stops_on_the_same_url_before_any_io() -> None:
    # 何にもつながっていない URL でも、同じなら先に止まる（つなぎに行かない）
    with pytest.raises(StoreRoleError, match="同じストア"):
        await verify_stores("http://127.0.0.1:1", "http://127.0.0.1:1/")


# ---------------------------------------------------------------------------
# real: URL から作る型（本物の Oxigraph だけ）

_real = pytest.mark.skipif(
    _oxigraph_binary() is None, reason="no oxigraph binary (ASTERISM_OXIGRAPH_BIN / PATH)"
)


@pytest.fixture
async def real_pair(tmp_path: Path) -> AsyncIterator[tuple[_Backend, _Backend]]:
    a = _Backend("oxigraph", tmp_path, "inner")
    b = _Backend("oxigraph", tmp_path, "outer")
    try:
        yield a, b
    finally:
        await a.close()
        await b.close()


@_real
async def test_typed_clients_open_with_their_roles(real_pair: tuple[_Backend, _Backend]) -> None:
    inner_b, outer_b = real_pair
    await inner_b.put_named()
    inner = await InnerStore.open(inner_b.url or "")
    writer = await OuterStoreWriter.open(outer_b.url or "")
    try:
        assert await inner.ping()
        assert await writer.ping()
    finally:
        await inner.aclose()
        await writer.aclose()
    assert await inner_b.roles() == (ROLE_INNER,)
    assert await outer_b.roles() == (ROLE_OUTER,)
    reader = await OuterStore.open(outer_b.url or "")
    try:
        assert await reader.sparql_ask("ASK { GRAPH ?g { ?s ?p ?o } }") is True  # 印のグラフ
        assert not hasattr(reader, "sparql_update")
        assert not hasattr(reader, "post_turtle_bytes")
    finally:
        await reader.aclose()
    # 取り違え: 外側の印のストアを内側として開くと止まる
    with pytest.raises(StoreRoleError):
        await InnerStore.open(outer_b.url or "")
    with pytest.raises(StoreRoleError):
        await OuterStore.open(inner_b.url or "")
    with pytest.raises(StoreRoleError):
        await OuterStoreWriter.open(inner_b.url or "")


@_real
async def test_verify_stores_with_urls_and_same_store_by_two_names(
    real_pair: tuple[_Backend, _Backend],
) -> None:
    inner_b, outer_b = real_pair
    await verify_stores(inner_b.url or "", outer_b.url or "")
    assert await inner_b.roles() == (ROLE_INNER,)
    assert await outer_b.roles() == (ROLE_OUTER,)
    # 127.0.0.1 と localhost（URL の文字は違うが同じストア）
    url_a = inner_b.url or ""
    url_b = url_a.replace("127.0.0.1", "localhost")
    with pytest.raises(StoreRoleError):
        await verify_stores(url_a, url_b)


@_real
async def test_typed_client_classes_do_not_inherit_each_other() -> None:
    for a in (InnerStore, OuterStore, OuterStoreWriter):
        for b in (InnerStore, OuterStore, OuterStoreWriter):
            if a is not b:
                assert not issubclass(a, b)
        assert not any(c is OxigraphClient for c in a.__mro__)
        assert not hasattr(a, "client")


async def test_verify_stores_waits_for_a_store_that_is_not_up_yet_but_not_for_a_wrong_role(
    tmp_path: Path,
) -> None:
    # つながらない間は待って、時間が来たら接続の失敗をそのまま出す
    started = time.monotonic()
    with pytest.raises(httpx.HTTPError):
        await verify_stores("http://127.0.0.1:1", wait_s=1.0)
    assert time.monotonic() - started >= 1.0
    # 待たない（既定）なら、すぐ失敗する
    started = time.monotonic()
    with pytest.raises(httpx.HTTPError):
        await verify_stores("http://127.0.0.1:1")
    assert time.monotonic() - started < 1.0


@_real
async def test_verify_stores_does_not_wait_when_the_role_is_wrong(
    real_pair: tuple[_Backend, _Backend],
) -> None:
    inner_b, outer_b = real_pair
    await verify_stores(inner_b.url or "", outer_b.url or "")
    started = time.monotonic()
    with pytest.raises(StoreRoleError):  # 内側と外側を取り違える
        await verify_stores(outer_b.url or "", inner_b.url or "", wait_s=30.0)
    assert time.monotonic() - started < 10.0


@_real
async def test_outer_reader_open_does_not_seal_an_empty_store(
    real_pair: tuple[_Backend, _Backend],
) -> None:
    _inner_b, outer_b = real_pair
    reader = await OuterStore.open(outer_b.url or "")  # 空で印なし: 通すが、書かない
    await reader.aclose()
    assert await outer_b.roles() == ()
    assert await outer_b.seal_triples() == 0


@_real
async def test_seal_update_does_not_seal_a_store_with_default_graph_data_as_outer(
    real_pair: tuple[_Backend, _Backend],
) -> None:
    _inner_b, stray = real_pair
    await stray.put_default()  # 既定グラフだけにデータがある
    await stray.client.sparql_update(seal_update(ROLE_OUTER))
    assert await stray.roles() == ()  # 外側の印は入らない
    await stray.client.sparql_update(seal_update(ROLE_INNER))
    assert await stray.roles() == (ROLE_INNER,)  # 内側は入る


@_real
async def test_unreachable_outer_is_a_warning_but_a_wrong_outer_still_fails(
    real_pair: tuple[_Backend, _Backend], caplog: pytest.LogCaptureFixture
) -> None:
    inner_b, other = real_pair
    caplog.set_level("WARNING")
    assert await verify_stores(inner_b.url or "", "http://127.0.0.1:1") is False
    assert any("外側なしで続ける" in r.message for r in caplog.records)
    assert await inner_b.roles() == (ROLE_INNER,)  # 内側の印は付いた
    # 内側につながらないときは、外側が生きていても失敗する
    with pytest.raises(httpx.HTTPError):
        await verify_stores("http://127.0.0.1:1", other.url or "")
    # 届く外側の印が合わない（内側の印がある）ときは、これまでどおり失敗する
    await ensure_seal(other.client, ROLE_INNER, write=True, label="x")
    with pytest.raises(StoreRoleError):
        await verify_stores(inner_b.url or "", other.url or "")
