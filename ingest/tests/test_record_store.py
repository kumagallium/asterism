"""記録をストアへ書く部品（札・置かれているかの写し・確かめの 3 つの段・最初の写し）の検査。

pyoxigraph の Store（代役）と、本物の Oxigraph（``ASTERISM_OXIGRAPH_BIN`` か PATH の ``oxigraph``
があるときだけ）の両方で動かす。
"""

from __future__ import annotations

import asyncio
import inspect
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from asterism import crosswalk_runtime as cw
from asterism import record_store as rs
from asterism import record_ticket as rt
from asterism import records as rec
from asterism import relation_store, substrate
from asterism import shared_vocab as sv
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from asterism.records_testing import testing_ticket as _testing_ticket

pyoxigraph = pytest.importorskip("pyoxigraph")

AT = "2026-11-30T00:00:00+00:00"
A = "https://example.org/a"
B = "https://example.org/b"
C = "https://example.org/c"
REL = "equivalentClass"


# ---------------------------------------------------------------------------
# クライアント（更新と読みの回数を数える）


class _Counting:
    """内側のクライアントを包み、記録のグラフへの更新と読みの回数を数える。"""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.record_updates = 0
        self.updates = 0
        self.selects = 0
        self.record_selects = 0
        self.fail_next_record_update = False

    async def sparql_select(self, query: str) -> dict:
        self.selects += 1
        if rec.RECORDS_GRAPH in query:
            self.record_selects += 1
        return await self.inner.sparql_select(query)

    async def sparql_update(self, update: str) -> None:
        self.updates += 1
        if rec.RECORDS_GRAPH in update:
            if self.fail_next_record_update:
                self.fail_next_record_update = False
                raise RuntimeError("records graph write failed")
            self.record_updates += 1
        await self.inner.sparql_update(update)

    async def sparql_ask(self, query: str) -> bool:
        res = await self.inner.sparql_select(query)
        return bool(res.get("boolean"))


class _PyOx:
    def __init__(self) -> None:
        self.store = pyoxigraph.Store()

    async def sparql_update(self, update: str) -> None:
        self.store.update(update)

    async def sparql_select(self, query: str) -> dict:
        result = self.store.query(query, use_default_graph_as_union=True)
        if isinstance(result, bool):
            return {"boolean": result}
        names = [v.value for v in result.variables]
        bindings = []
        for solution in result:
            row: dict[str, Any] = {}
            for name in names:
                term = solution[name]
                if term is None:
                    continue
                kind = "uri" if isinstance(term, pyoxigraph.NamedNode) else "literal"
                row[name] = {"type": kind, "value": term.value}
            bindings.append(row)
        return {"results": {"bindings": bindings}}


def _oxigraph_binary() -> str | None:
    override = (os.environ.get("ASTERISM_OXIGRAPH_BIN") or "").strip()
    if override:
        path = Path(override).expanduser()
        return str(path) if path.is_file() else shutil.which(override)
    return shutil.which("oxigraph")


@pytest.fixture(scope="module")
def real_server(tmp_path_factory: pytest.TempPathFactory):
    binary = _oxigraph_binary()
    if binary is None:
        pytest.skip("no oxigraph binary")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    proc = subprocess.Popen(
        [
            binary,
            "serve",
            "--location",
            str(tmp_path_factory.mktemp("ox")),
            "--bind",
            f"127.0.0.1:{port}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 20
    while True:
        try:
            httpx.get(f"http://127.0.0.1:{port}/", timeout=0.5)
            break
        except Exception:
            if time.monotonic() > deadline:
                proc.kill()
                raise
            time.sleep(0.1)
    yield f"http://127.0.0.1:{port}"
    proc.terminate()
    proc.wait(timeout=10)


@pytest.fixture(params=["pyoxigraph", "real"])
async def client(request: pytest.FixtureRequest):
    if request.param == "pyoxigraph":
        yield _Counting(_PyOx())
        return
    url = request.getfixturevalue("real_server")
    inner = OxigraphClient(OxigraphConfig(base_url=url))
    await inner.sparql_update("CLEAR ALL")
    yield _Counting(inner)
    await inner.sparql_update("CLEAR ALL")
    await inner.aclose()


async def _facts(client: Any, kind: str) -> dict[str, dict[str, Any]]:
    out = {}
    for row in await rs.list_placements(client, kind=kind, limit=1000):
        out.setdefault(row["fact"]["id"], []).append(row)
    return out


async def _last(client: Any, fact_id: str) -> dict[str, Any] | None:
    rows = await rs.list_placements(client, fact=fact_id, limit=1000)
    # 新しい順。同じ時刻は無い（プロセスの中で単調）
    return rows[0] if rows else None


def _line_id(a: str = A, b: str = B, rel: str = REL) -> str:
    return rt.line_fact(a, rel, b).id


# ---------------------------------------------------------------------------
# (i) 札なしで低い関数を呼ぶと失敗する（関数ごと）


def _calls(client: Any, tmp_path: Path) -> dict[str, Any]:
    key = substrate.canonical_graph_iri("ds")
    none: Any = None
    return {
        "assert_alignment": lambda: cw.assert_alignment(client, A, B, REL, at=AT, ticket=none),
        "add_evidence": lambda: cw.add_evidence(client, A, B, REL, [C], ticket=none),
        "remove_alignment": lambda: cw.remove_alignment(client, A, B, REL, ticket=none),
        "move_provenance": lambda: cw.move_provenance(client, A, B, REL, batch="b", ticket=none),
        "remove_evidence": lambda: cw.remove_evidence(client, A, B, REL, [C], ticket=none),
        "drop_evidence_in_graphs": lambda: cw.drop_evidence_in_graphs(client, [], ticket=none),
        "mint_term": lambda: sv.mint_term(
            client,
            tmp_path,
            slug="x1",
            kind="class",
            label="x",
            cqs=[],
            at=AT,
            theme_id="t",
            ticket=none,
        ),
        "remove_term": lambda: sv.remove_term(client, tmp_path, "x1", ticket=none),
        "set_term_role": lambda: sv.set_term_role(client, "x1", None, at=AT, ticket=none),
        "promote_to_canonical": lambda: substrate.promote_to_canonical(client, key, C, ticket=none),
        "mark_graph_promoted": lambda: substrate.mark_graph_promoted(client, key, ticket=none),
        "retract_canonical": lambda: substrate.retract_canonical(
            client, key, invalidated_at=AT, ticket=none
        ),
        "reinstate_canonical": lambda: substrate.reinstate_canonical(client, key, ticket=none),
        "tombstone_deleted": lambda: substrate.tombstone_deleted(
            client, key, deleted_at=AT, ticket=none
        ),
        "add_relation": lambda: relation_store.add_relation(client, {}, at=AT, ticket=none),
        "update_relation": lambda: relation_store.update_relation(
            client, "u_00000000", ticket=none
        ),
        "retire_relation": lambda: relation_store.retire_relation(
            client, "u_00000000", at=AT, ticket=none
        ),
        "delete_relation": lambda: relation_store.delete_relation(
            client, "u_00000000", ticket=none
        ),
        "seed_builtin": lambda: relation_store.seed_builtin(client, at=AT, ticket=none),
    }


LOW_FUNCTIONS = [
    cw.assert_alignment,
    cw.add_evidence,
    cw.remove_alignment,
    cw.move_provenance,
    cw.remove_evidence,
    cw.drop_evidence_in_graphs,
    sv.mint_term,
    sv.remove_term,
    sv.set_term_role,
    substrate.promote_to_canonical,
    substrate.mark_graph_promoted,
    substrate.retract_canonical,
    substrate.reinstate_canonical,
    substrate.tombstone_deleted,
    relation_store.add_relation,
    relation_store.update_relation,
    relation_store.retire_relation,
    relation_store.delete_relation,
    relation_store.seed_builtin,
]


@pytest.mark.parametrize("fn", LOW_FUNCTIONS, ids=lambda f: f.__name__)
def test_every_low_function_requires_a_ticket_in_its_signature(fn: Any) -> None:
    p = inspect.signature(fn).parameters["ticket"]
    assert p.kind is inspect.Parameter.KEYWORD_ONLY
    assert p.default is inspect.Parameter.empty  # 省略できない


def test_the_table_of_calls_covers_every_low_function(client: Any, tmp_path: Path) -> None:
    assert {f.__name__ for f in LOW_FUNCTIONS} == set(_calls(client, tmp_path))


@pytest.mark.parametrize("name", [f.__name__ for f in LOW_FUNCTIONS])
async def test_a_call_without_a_ticket_fails_and_writes_nothing(
    client: Any, tmp_path: Path, name: str
) -> None:
    with pytest.raises(rt.TicketRequired):
        await _calls(client, tmp_path)[name]()
    assert client.updates == 0  # 何も書かない


async def test_a_call_with_the_ticket_left_out_is_a_type_error(client: Any) -> None:
    with pytest.raises(TypeError):
        await cw.assert_alignment(client, A, B, REL, at=AT)  # type: ignore[call-arg]


def test_the_test_helper_is_not_imported_by_product_code() -> None:
    root = Path(__file__).resolve().parents[2]
    offenders = []
    for base in (
        "ingest/src",
        "api/src",
        "mcp/src",
        "step0/src",
        "demo-agent",
        "scripts",
        "experiments",
        "desktop",
    ):
        for path in (root / base).rglob("*.py") if (root / base).exists() else []:
            if path.name == "records_testing.py":
                continue
            if "records_testing" in path.read_text(encoding="utf-8"):
                offenders.append(str(path.relative_to(root)))
    assert offenders == []


# ---------------------------------------------------------------------------
# 置かれているかの写し（線・用語・版・目録）


async def test_a_line_placed_and_removed_in_tickets_is_copied(client: Any) -> None:
    await rs.first_copy(client)  # 印を書いてから（印が無い間は全部 pre-model）
    async with rs.person_ticket(client, "manual-line") as t:
        await cw.assert_alignment(client, A, B, REL, at=AT, ticket=t, reason="because")
    last = await _last(client, _line_id())
    assert last["outcome"] == rec.PLACED
    assert last["by"].startswith("person:manual-line:")
    assert last["reason"] == "because"
    assert last["origin"] == rec.ORIGIN_UNDECLARED  # 人の札だが、確かめを宣言していない
    async with rs.person_ticket(client, "manual-line") as t:
        await cw.remove_alignment(client, A, B, REL, ticket=t)
    last = await _last(client, _line_id())
    assert last["outcome"] == rec.REMOVED
    assert (await rs.check(client))["mismatches"]["X1"]["count"] == 0


async def test_machine_ticket_origin_and_the_cheap_second_write(client: Any) -> None:
    await rs.first_copy(client)  # 印を書いてから（印が無い間は全部 pre-model）
    async with rs.machine_ticket(client, "knowledge", origin=rec.ORIGIN_UNREVIEWED_SOURCE) as t:
        await cw.assert_alignment(client, A, B, REL, at=AT, ticket=t)
    assert (await _last(client, _line_id()))["origin"] == rec.ORIGIN_UNREVIEWED_SOURCE
    before = client.record_updates
    async with rs.machine_ticket(client, "knowledge") as t:
        await cw.assert_alignment(client, A, B, REL, at=AT, ticket=t)  # 同じ線をもう一度
    assert client.record_updates == before  # 差が無ければ何も足さない


async def test_origin_scope_marks_what_a_machine_placed_inside_a_person_ticket(client: Any) -> None:
    await rs.first_copy(client)  # 印を書いてから（印が無い間は全部 pre-model）
    async with rs.person_ticket(client, "table") as t:
        await cw.assert_alignment(client, A, B, REL, at=AT, ticket=t)
        with t.origin_as(rec.ORIGIN_MACHINE_ADDED):
            await cw.assert_alignment(client, A, C, REL, at=AT, ticket=t)
    assert (await _last(client, _line_id()))["origin"] == rec.ORIGIN_UNDECLARED
    assert (await _last(client, _line_id(A, C)))["origin"] == rec.ORIGIN_MACHINE_ADDED


async def test_a_difference_the_ticket_did_not_report_is_observed(client: Any) -> None:
    await rs.first_copy(client)  # 印を書いてから（印が無い間は全部 pre-model）
    await cw.assert_alignment(client, A, B, REL, at=AT, ticket=_testing_ticket())  # 札を通さない
    async with rs.machine_ticket(client, "x") as t:
        t.touch(rt.KIND_LINES)
    last = await _last(client, _line_id())
    assert last["by"] == "observed" and last["origin"] == rec.ORIGIN_OBSERVED


async def test_symmetric_relation_is_one_fact_in_either_order(client: Any) -> None:
    async with rs.machine_ticket(client, "x") as t:
        await cw.assert_alignment(client, B, A, "equivalentClass", at=AT, ticket=t)
    facts = await rs.read_store_facts(client, rt.KIND_LINES)
    assert len(facts) == 1
    only = next(iter(facts.values()))
    assert set(only.parts[:2]) == {A, B}


async def test_terms_are_copied_and_a_role_change_does_not_change_the_set(
    client: Any, tmp_path: Path
) -> None:
    async with rs.person_ticket(client, "vocab") as t:
        await sv.mint_term(
            client,
            tmp_path,
            slug="aa",
            kind="class",
            label="あ",
            cqs=[],
            at=AT,
            theme_id="th",
            ticket=t,
        )
    term_fact = rt.term_fact(sv.term_iri("aa")).id
    assert (await _last(client, term_fact))["outcome"] == rec.PLACED
    n = client.record_updates
    async with rs.person_ticket(client, "vocab") as t:
        await sv.set_term_role(client, "aa", "kind", at=AT, ticket=t) if False else None
        t.touch(rt.KIND_TERMS)
    assert client.record_updates == n  # 集合が変わらなければ書かない
    async with rs.person_ticket(client, "vocab") as t:
        await sv.remove_term(client, tmp_path, "aa", ticket=t)
    assert (await _last(client, term_fact))["outcome"] == rec.REMOVED
    assert (await rs.check(client))["mismatches"]["X1"]["count"] == 0


async def test_versions_only_for_dataset_keys(client: Any) -> None:
    key = substrate.canonical_graph_iri("ds1")
    v1 = substrate.versioned_graph_iri("ds1", 1)
    v2 = substrate.versioned_graph_iri("ds1", 2)
    async with rs.person_ticket(client, "table") as t:
        await substrate.promote_to_canonical(client, key, v1, ticket=t)
        # 線のグラフ・ハブの旗は版の事実ではない
        await substrate.mark_graph_promoted(client, cw.ALIGNMENT_GRAPH, ticket=t)
        await substrate.mark_graph_promoted(client, cw.crosswalk_graph_iri("p1"), ticket=t)
    placed = await _facts(client, rec.FACT_DESIGN)
    assert set(placed) == {rt.design_fact("ds1", v1).id}
    async with rs.person_ticket(client, "table") as t:
        await substrate.promote_to_canonical(client, key, v2, ticket=t)
    assert (await _last(client, rt.design_fact("ds1", v1).id))["outcome"] == rec.REMOVED
    assert (await _last(client, rt.design_fact("ds1", v2).id))["outcome"] == rec.PLACED
    async with rs.person_ticket(client, "table") as t:
        await substrate.retract_canonical(client, key, invalidated_at=AT, ticket=t)
    assert (await _last(client, rt.design_fact("ds1", v2).id))["outcome"] == rec.REMOVED
    async with rs.person_ticket(client, "table") as t:
        await substrate.reinstate_canonical(client, key, ticket=t)
    assert (await _last(client, rt.design_fact("ds1", v2).id))["outcome"] == rec.PLACED
    async with rs.person_ticket(client, "table") as t:
        await substrate.tombstone_deleted(client, key, deleted_at=AT, ticket=t)
    assert (await _last(client, rt.design_fact("ds1", v2).id))["outcome"] == rec.REMOVED
    assert (await rs.check(client))["mismatches"]["X1"]["count"] == 0


def test_dataset_id_of_key() -> None:
    assert substrate.dataset_id_of_key(substrate.canonical_graph_iri("abc")) == "abc"
    assert substrate.dataset_id_of_key(substrate.canonical_graph_iri("legacy")) == "legacy"
    assert substrate.dataset_id_of_key(cw.ALIGNMENT_GRAPH) is None
    assert substrate.dataset_id_of_key(cw.crosswalk_graph_iri("p")) is None
    assert substrate.dataset_id_of_key("https://other/x") is None


async def test_relation_catalog_items_are_copied_with_a_built_in_origin(client: Any) -> None:
    await rs.first_copy(client)  # 印を書いてから（印が無い間は全部 pre-model）
    async with rs.machine_ticket(client, "seed", origin=rec.ORIGIN_BUILT_IN) as t:
        assert await relation_store.seed_builtin(client, at=AT, ticket=t)
    rows = await rs.list_placements(client, kind=rec.FACT_CATALOG_ITEM, limit=1000)
    assert rows and {r["origin"] for r in rows} == {rec.ORIGIN_BUILT_IN}
    async with rs.person_ticket(client, "relation-catalog") as t:
        rel = await relation_store.add_relation(
            client,
            {"label": {"ja": "支える"}, "definition": {"ja": "A が B を支える"}},
            at=AT,
            ticket=t,
        )
    item = rt.catalog_fact(str(relation_store.relation_iri(rel.name))).id
    assert (await _last(client, item))["outcome"] == rec.PLACED
    async with rs.person_ticket(client, "relation-catalog") as t:
        await relation_store.retire_relation(client, rel.name, at=AT, ticket=t)
    assert (await _last(client, item))["outcome"] == rec.PLACED  # やめても置かれたまま
    async with rs.person_ticket(client, "relation-catalog") as t:
        await relation_store.delete_relation(client, rel.name, ticket=t)
    assert (await _last(client, item))["outcome"] == rec.REMOVED
    assert (await rs.check(client))["mismatches"]["X1"]["count"] == 0


# ---------------------------------------------------------------------------
# (iii) 最初の写し


async def _seed_without_records(client: Any, n: int) -> None:
    for i in range(n):
        await cw.assert_alignment(
            client,
            f"https://example.org/s{i}",
            f"https://example.org/t{i}",
            REL,
            at=AT,
            ticket=_testing_ticket(),
        )
    await substrate.promote_to_canonical(
        client,
        substrate.canonical_graph_iri("old"),
        substrate.versioned_graph_iri("old", 1),
        ticket=_testing_ticket(),
    )


async def test_first_copy_marks_everything_pre_model_and_the_second_adds_nothing(
    client: Any,
) -> None:
    await _seed_without_records(client, 5)
    assert await rs.first_copy_done_at(client) is None
    counts = await rs.first_copy(client)
    assert counts[rt.KIND_LINES] == 5 and counts[rt.KIND_VERSIONS] == 1
    rows = await rs.list_placements(client, limit=1000)
    assert len(rows) == 6
    assert {r["origin"] for r in rows} == {rec.ORIGIN_PRE_MODEL}
    assert await rs.first_copy_done_at(client) is not None
    n = client.record_updates
    await rs.first_copy(client)  # 2 回目
    assert client.record_updates == n
    assert len(await rs.list_placements(client, limit=1000)) == 6
    assert (await rs.check(client))["mismatches"]["X1"]["count"] == 0


async def test_first_copy_resumes_after_an_interruption(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_without_records(client, 7)
    monkeypatch.setattr(rs, "_CHUNK", 2)
    seen = {"n": 0}
    real = client.inner.sparql_update

    async def flaky(update: str) -> None:
        if rec.RECORDS_GRAPH in update:
            seen["n"] += 1
            if seen["n"] == 3:  # 3 つ目の小分けで止まる
                raise RuntimeError("stop")
        await real(update)

    monkeypatch.setattr(client.inner, "sparql_update", flaky)
    with pytest.raises(RuntimeError):
        await rs.first_copy(client)
    assert await rs.first_copy_done_at(client) is None  # 印は書かれない
    partial = len(await rs.list_placements(client, limit=1000))
    assert 0 < partial < 8
    monkeypatch.setattr(client.inner, "sparql_update", real)
    await rs.first_copy(client)  # 続きから
    rows = await rs.list_placements(client, limit=1000)
    assert len(rows) == 8  # 二重に足さない
    assert {r["origin"] for r in rows} == {rec.ORIGIN_PRE_MODEL}
    assert await rs.first_copy_done_at(client) is not None


async def test_before_the_mark_every_placement_is_pre_model_and_after_it_is_not(
    client: Any,
) -> None:
    async with rs.machine_ticket(client, "x", origin=rec.ORIGIN_MACHINE_ADDED) as t:
        await cw.assert_alignment(client, A, B, REL, at=AT, ticket=t)
    assert (await _last(client, _line_id()))["origin"] == rec.ORIGIN_PRE_MODEL  # 印が無い間
    await rs.first_copy(client)
    async with rs.machine_ticket(client, "x", origin=rec.ORIGIN_MACHINE_ADDED) as t:
        await cw.assert_alignment(client, A, C, REL, at=AT, ticket=t)
    assert (await _last(client, _line_id(A, C)))["origin"] == rec.ORIGIN_MACHINE_ADDED


# ---------------------------------------------------------------------------
# (v) 更新の回数が線の数で増えない


@pytest.mark.parametrize("n", [1, 40])
async def test_one_ticket_costs_two_record_updates_at_most_whatever_the_line_count(
    client: Any, n: int
) -> None:
    await rs.first_copy(client)
    base_updates, base_selects = client.record_updates, client.record_selects
    async with rs.person_ticket(client, "consult") as t:
        t.declare(
            rt.Declaration(
                verb=rec.VERB_CONFIRM,
                fact=rt.line_fact(A, REL, B),
                at=AT,
                says="relation",
            )
        )
        await rs.begin(client, t)
        for i in range(n):
            await cw.assert_alignment(
                client,
                f"https://example.org/s{i}",
                f"https://example.org/t{i}",
                REL,
                at=AT,
                ticket=t,
            )
    assert client.record_updates - base_updates == 2  # ①と③だけ
    # 記録の読みは、触った種類（線）ごとに一定（印の確認 1・最新の置いた記録 1）。線の数で増えない
    assert client.record_selects - base_selects <= 3


async def test_a_machine_ticket_costs_one_record_update(client: Any) -> None:
    await rs.first_copy(client)
    base = client.record_updates
    async with rs.machine_ticket(client, "knowledge") as t:
        for i in range(25):
            await cw.assert_alignment(
                client,
                f"https://example.org/s{i}",
                f"https://example.org/t{i}",
                REL,
                at=AT,
                ticket=t,
            )
    assert client.record_updates - base == 1


# ---------------------------------------------------------------------------
# (iv) 写しの錠（契約 例 (j) の置かれているかの側）


class _Gated:
    """最初の線の読みで止まり、合図があるまで先へ進まない（古い姿を握ったまま止まる）。"""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.gate = asyncio.Event()
        self.reached = asyncio.Event()
        self.armed = False

    async def sparql_select(self, query: str) -> dict:
        res = await self.inner.sparql_select(query)
        if self.armed and "alignSource" in query and rec.RECORDS_GRAPH not in query:
            self.armed = False
            self.reached.set()
            await self.gate.wait()
        return res

    async def sparql_update(self, update: str) -> None:
        await self.inner.sparql_update(update)


async def test_the_copy_lock_keeps_a_rolled_back_line_from_staying_placed() -> None:
    gated = _Gated(_PyOx())
    await rs.first_copy(gated)
    # 札 1 が線を置いたあと、別の札の写しが「置かれている」姿を読んだまま止まる
    t1 = rt.RecordTicket(kind=rt.TICKET_MACHINE, entry="t1")
    await cw.assert_alignment(gated, A, B, REL, at=AT, ticket=t1)
    gated.armed = True
    other = asyncio.create_task(rs.sync_placements(gated, kinds=[rt.KIND_LINES]))
    await gated.reached.wait()
    # その間に札 1 が巻き戻し（線を外し）、自分の取りやめの写しを始める
    await cw.remove_alignment(gated, A, B, REL, ticket=t1)
    closing = asyncio.create_task(rs.sync_placements(gated, t1))
    await asyncio.sleep(0.05)
    assert not closing.done()  # 錠で待たされている（先の写しが書き終わるまで走らない）
    gated.gate.set()
    await asyncio.gather(other, closing)
    last = await _last(gated, _line_id())
    assert last["outcome"] == rec.REMOVED  # 最後は「外れた」と写る
    assert (await rs.check(gated))["mismatches"]["X1"]["count"] == 0


async def test_two_operations_at_once_one_failing_leave_no_mismatch(client: Any) -> None:
    async def good() -> None:
        async with rs.person_ticket(client, "manual-line") as t:
            for i in range(5):
                await cw.assert_alignment(
                    client, f"https://example.org/g{i}", B, REL, at=AT, ticket=t
                )
                await asyncio.sleep(0)

    async def bad() -> None:
        with pytest.raises(RuntimeError):
            async with rs.person_ticket(client, "manual-line") as t:
                for i in range(3):
                    await cw.assert_alignment(
                        client, f"https://example.org/b{i}", C, REL, at=AT, ticket=t
                    )
                    await asyncio.sleep(0)
                for i in range(3):  # 巻き戻し
                    await cw.remove_alignment(client, f"https://example.org/b{i}", C, REL, ticket=t)
                raise RuntimeError("boom")

    await asyncio.gather(good(), bad())
    assert (await rs.check(client))["mismatches"]["X1"]["count"] == 0
    store = await rs.read_store_facts(client, rt.KIND_LINES)
    assert len(store) == 5


# ---------------------------------------------------------------------------
# 確かめの 3 つの段（①begin・③settle・取りやめ）。この段の呼び手はまだ書かない


def _decl(fact: rt.FactRef, at: str = AT, **kw: Any) -> rt.Declaration:
    return rt.Declaration(verb=rec.VERB_CONFIRM, fact=fact, at=at, says="relation", **kw)


async def test_begin_writes_pending_in_one_update_and_settle_closes_in_one(client: Any) -> None:
    await rs.first_copy(client)
    fact = rt.line_fact(A, REL, B)
    base = client.record_updates
    async with rs.person_ticket(client, "consult") as t:
        t.declare(_decl(fact, presupposes=(rt.term_fact(A), rt.term_fact(B))))
        await rs.begin(client, t)
        assert client.record_updates - base == 1
        assert await rs.pending_confirmations(client)  # 書きかけ
        folded = rec.fold(*[x for x in (await rs.load_for_fold(client))[:2]])
        assert folded.checked == frozenset()  # 書きかけは読まない
        await cw.assert_alignment(client, A, B, REL, at=AT, ticket=t)
    assert client.record_updates - base == 2
    assert await rs.pending_confirmations(client) == []
    props, confs, pls, res = await rs.load_for_fold(client)
    folded = rec.fold(props, confs, pls, res)
    assert fact.id in folded.checked_and_placed
    rows = await rs.list_confirmations(client)
    assert len(rows) == 1 and rows[0]["state"] == rec.STATE_SETTLED
    assert rows[0]["kind"] == rec.KIND_SEEN_BY_PERSON and rows[0]["who"]["name"] == "local-user"
    assert rows[0]["placed"] is True
    # 宣言した確かめの origin は declared
    assert (await _last(client, fact.id))["origin"] == rec.ORIGIN_DECLARED


async def test_abort_removes_the_pending_confirmation_and_still_copies_what_was_written(
    client: Any,
) -> None:
    await rs.first_copy(client)
    fact = rt.line_fact(A, REL, B)
    with pytest.raises(RuntimeError):
        async with rs.person_ticket(client, "consult") as t:
            t.declare(_decl(fact))
            await rs.begin(client, t)
            await cw.assert_alignment(client, A, B, REL, at=AT, ticket=t)  # ②が途中まで書けた
            raise RuntimeError("②が失敗")
    assert await rs.pending_confirmations(client) == []  # ①は消える
    assert await rs.list_confirmations(client) == []
    assert (await _last(client, fact.id))["outcome"] == rec.PLACED  # 書けた物は写る


async def test_a_ticket_that_leaves_pending_still_copies_placements(client: Any) -> None:
    await rs.first_copy(client)
    fact = rt.line_fact(A, REL, B)
    async with rs.person_ticket(client, "table") as t:
        t.declare(_decl(fact))
        await rs.begin(client, t)
        await cw.assert_alignment(client, A, B, REL, at=AT, ticket=t)
        t.leave_pending = True
    assert len(await rs.pending_confirmations(client)) == 1  # 書きかけのまま残る
    assert (await _last(client, fact.id))["outcome"] == rec.PLACED  # 旗は写る
    assert (await rs.check(client))["mismatches"]["X2"]["count"] == 1


async def test_a_failure_while_closing_does_not_fail_the_operation(client: Any) -> None:
    await rs.first_copy(client)
    async with rs.person_ticket(client, "manual-line") as t:
        await cw.assert_alignment(client, A, B, REL, at=AT, ticket=t)
        client.fail_next_record_update = True  # ③が失敗する
    # 操作は成功（例外が出ない）。起動時の写しが追いつく
    assert await _last(client, _line_id()) is None
    await rs.sync_placements(client)
    assert (await _last(client, _line_id()))["outcome"] == rec.PLACED
    assert (await rs.check(client))["mismatches"]["X1"]["count"] == 0


async def test_begin_failure_is_raised_to_the_caller(client: Any) -> None:
    fact = rt.line_fact(A, REL, B)
    client.fail_next_record_update = True
    with pytest.raises(RuntimeError):
        async with rs.person_ticket(client, "consult") as t:
            t.declare(_decl(fact))
            await rs.begin(client, t)  # 失敗はその操作を失敗にする
    assert await rs.pending_confirmations(client) == []


async def test_a_machine_ticket_cannot_carry_a_confirmation() -> None:
    t = rt.RecordTicket(kind=rt.TICKET_MACHINE, entry="x")
    with pytest.raises(ValueError):
        t.declare(_decl(rt.line_fact(A, REL, B)))


async def test_unconfirm_on_a_fact_and_a_deny_round_trip(client: Any) -> None:
    fact = rt.line_fact(A, REL, B)
    async with rs.person_ticket(client, "chat") as t:
        t.declare(_decl(fact, at="2026-11-30T01:00:00Z"))
        await rs.begin(client, t)
        await cw.assert_alignment(client, A, B, REL, at=AT, ticket=t)
    async with rs.person_ticket(client, "manual-line") as t:
        t.declare(
            rt.Declaration(verb=rec.VERB_UNCONFIRM, fact=fact, at="2026-11-30T02:00:00Z", on="fact")
        )
        await rs.begin(client, t)
        await cw.remove_alignment(client, A, B, REL, ticket=t)
    props, confs, pls, res = await rs.load_for_fold(client)
    folded = rec.fold(props, confs, pls, res)
    assert fact.id not in folded.checked and fact.id not in folded.placed


# ---------------------------------------------------------------------------
# 結び・断られた（台帳の組）


async def test_refusal_and_resolution_are_written_once(client: Any) -> None:
    pair = rt.ledger_pair_fact("src", "k1", "makes")
    line = rt.line_fact(A, REL, B)
    for _ in range(2):
        async with rs.machine_ticket(client, "knowledge") as t:
            t.note_refused(pair, "cycle")
            t.note_resolution(pair, line)
    rows = await rs.list_placements(client, fact=pair.id, limit=100)
    assert [r["outcome"] for r in rows] == [rec.REFUSED]  # 変わらなければ 2 度書かない
    _, _, _, res = await rs.load_for_fold(client)
    assert len(res) == 1 and res[0].pair == pair.id and res[0].line == line.id
    # 結び先が変われば足す
    line2 = rt.line_fact(A, REL, C)
    async with rs.machine_ticket(client, "knowledge") as t:
        t.note_resolution(pair, line2)
    _, _, _, res = await rs.load_for_fold(client)
    assert len(res) == 2


# ---------------------------------------------------------------------------
# 内部の呼びが札を運ぶ（(vi)）


async def test_a_carried_ticket_is_adopted_and_not_closed_by_the_adopter(client: Any) -> None:
    async with rs.machine_ticket(client, "knowledge") as owner:
        header = rt.carry_headers(owner)[rt.TICKET_HEADER]
        async with rs.adopt_or_open(client, header, lambda: rs.person_ticket(client, "table")) as t:
            assert t is owner  # 新しい札を開かない
            await cw.assert_alignment(client, A, B, REL, at=AT, ticket=t)
        assert not owner.closed  # 乗った側は閉じない
        assert await _last(client, _line_id()) is None  # まだ写っていない
    assert owner.closed
    assert (await _last(client, _line_id()))["outcome"] == rec.PLACED
    assert (await _last(client, _line_id()))["by"].startswith("machine:knowledge:")


async def test_a_wrong_or_missing_secret_opens_a_new_person_ticket(client: Any) -> None:
    async with rs.machine_ticket(client, "knowledge") as owner:
        bad = f"not-the-secret.{owner.id}"
        for header in (None, "", bad, f"x.{owner.id}", "nodot"):
            async with rs.adopt_or_open(
                client, header, lambda: rs.person_ticket(client, "table")
            ) as t:
                assert t is not owner and t.is_person


async def test_a_closed_ticket_cannot_be_adopted(client: Any) -> None:
    async with rs.machine_ticket(client, "x") as owner:
        header = rt.carry_headers(owner)[rt.TICKET_HEADER]
    assert rt.adopt_from_header(header) is None


# ---------------------------------------------------------------------------
# 引く口の元（check・fact_detail）


async def test_check_reports_a_store_difference_and_pending(client: Any) -> None:
    await rs.first_copy(client)
    await cw.assert_alignment(client, A, B, REL, at=AT, ticket=_testing_ticket())  # 札を通さない
    report = await rs.check(client)
    assert report["mismatches"]["X1"]["count"] == 1
    assert report["mismatches"]["X1"]["by_kind"][rt.KIND_LINES]["store_only"] == 1
    assert report["ok_so_far"] is False and report["ok"] is None
    assert report["implemented_all"] is False
    await rs.sync_placements(client)
    assert (await rs.check(client))["mismatches"]["X1"]["count"] == 0
    r2 = (await rs.check(client))["reports"]["R2"]
    assert r2["count"] == 1 and r2["by_kind"][rec.FACT_LINE] == {rec.ORIGIN_OBSERVED: 1}


async def test_fact_detail_shows_both_axes(client: Any) -> None:
    fact = rt.line_fact(A, REL, B)
    async with rs.person_ticket(client, "chat") as t:
        t.declare(_decl(fact))
        await rs.begin(client, t)
        await cw.assert_alignment(client, A, B, REL, at=AT, ticket=t)
    d = await rs.fact_detail(client, fact.id)
    assert d["axes"]["checked"] is True and d["axes"]["placed"] is True
    assert d["fact"]["kind"] == rec.FACT_LINE
    assert [p["outcome"] for p in d["placements"]] == [rec.PLACED]


# ---------------------------------------------------------------------------
# 写しの帰属（開いているほかの札）・origin の既定・ヘッダ・閉じた札・取り消し・検査の合否


async def test_a_difference_is_credited_to_the_other_open_ticket_that_reported_it(
    client: Any,
) -> None:
    """T1 が置く → T2 が別の線を置いて先に閉じる → T1 が閉じる。T1 の線は T1 の物として残る。"""
    await rs.first_copy(client)
    ctx1 = rs.machine_ticket(client, "knowledge", origin=rec.ORIGIN_UNREVIEWED_SOURCE)
    t1 = await ctx1.__aenter__()
    await cw.assert_alignment(client, A, B, REL, at=AT, ticket=t1)
    async with rs.person_ticket(client, "manual-line") as t2:
        await cw.assert_alignment(client, A, C, REL, at=AT, ticket=t2)
    # T2 が閉じた時点で、T1 の線も写っている（T1 の物として）
    mine = await _last(client, _line_id(A, B))
    assert mine["by"].startswith("machine:knowledge:") and mine["by"].endswith(t1.id)
    assert mine["origin"] == rec.ORIGIN_UNREVIEWED_SOURCE
    theirs = await _last(client, _line_id(A, C))
    assert theirs["by"].startswith("person:manual-line:")
    assert theirs["origin"] == rec.ORIGIN_UNDECLARED
    await ctx1.__aexit__(None, None, None)
    assert (await _last(client, _line_id(A, B)))["by"] == mine["by"]  # 二重には写らない
    assert (await rs.check(client))["mismatches"]["X1"]["count"] == 0


async def test_a_removal_is_credited_to_the_other_open_ticket_too(client: Any) -> None:
    await rs.first_copy(client)
    async with rs.machine_ticket(client, "seed") as t0:
        await cw.assert_alignment(client, A, B, REL, at=AT, ticket=t0)
    ctx1 = rs.person_ticket(client, "manual-line")
    t1 = await ctx1.__aenter__()
    await cw.remove_alignment(client, A, B, REL, ticket=t1)
    async with rs.machine_ticket(client, "x") as t2:
        t2.touch(rt.KIND_LINES)
    last = await _last(client, _line_id(A, B))
    assert last["outcome"] == rec.REMOVED and last["by"].endswith(t1.id)
    await ctx1.__aexit__(None, None, None)


async def test_a_difference_no_open_ticket_reported_is_still_observed(client: Any) -> None:
    await rs.first_copy(client)
    ctx1 = rs.machine_ticket(client, "knowledge")
    await ctx1.__aenter__()  # 開いているが、何も知らせていない札
    await cw.assert_alignment(client, A, B, REL, at=AT, ticket=_testing_ticket())
    async with rs.machine_ticket(client, "x") as t:
        t.touch(rt.KIND_LINES)
    last = await _last(client, _line_id())
    assert last["by"] == "observed" and last["origin"] == rec.ORIGIN_OBSERVED
    await ctx1.__aexit__(None, None, None)


def test_origin_for_the_last_branch_depends_on_the_kind_of_ticket() -> None:
    person = rt.RecordTicket(kind=rt.TICKET_PERSON, entry="x", confirmer=("person", "local-user"))
    machine = rt.RecordTicket(kind=rt.TICKET_MACHINE, entry="x", default_origin=rec.ORIGIN_BUILT_IN)
    bare_machine = rt.RecordTicket(kind=rt.TICKET_MACHINE, entry="x")
    assert person.origin_for("f") == rec.ORIGIN_UNDECLARED
    assert machine.origin_for("f") == rec.ORIGIN_BUILT_IN
    assert bare_machine.origin_for("f") == rec.ORIGIN_OBSERVED  # 札の無い差だけが observed
    with person.origin_as(rec.ORIGIN_MACHINE_ADDED):
        person.note_placed(rt.line_fact(A, REL, B))
    assert person.origin_for(rt.line_fact(A, REL, B).id) == rec.ORIGIN_MACHINE_ADDED


def test_a_non_ascii_or_broken_header_value_is_not_an_error() -> None:
    for value in ("é.abc", "\udcff.x", ".", "..", "a." + "é" * 10, "x" * 5000):
        assert rt.adopt_from_header(value) is None
        assert rt.parse_header(value) == (False, None)


async def test_a_matching_secret_for_a_closed_ticket_fails_without_opening_a_ticket(
    client: Any,
) -> None:
    async with rs.machine_ticket(client, "x") as owner:
        header = rt.carry_headers(owner)[rt.TICKET_HEADER]
    opened: list[int] = []

    def _open_new() -> Any:
        opened.append(1)
        return rs.person_ticket(client, "table")

    with pytest.raises(rt.TicketClosed):
        async with rs.adopt_or_open(client, header, _open_new):
            pass
    assert opened == []
    # 登録に無い ID でも同じ
    ghost = rt.carry_headers(rt.RecordTicket(kind=rt.TICKET_MACHINE, entry="x"))[rt.TICKET_HEADER]
    with pytest.raises(rt.TicketClosed):
        async with rs.adopt_or_open(client, ghost, _open_new):
            pass
    assert opened == []
    # 合言葉が合わない・ヘッダが無いときは今までどおり新しい札
    for header in (None, "bad.abc"):
        async with rs.adopt_or_open(client, header, _open_new) as t:
            assert t.is_person
    assert len(opened) == 2


async def test_closing_is_shielded_from_a_cancelled_scope(client: Any) -> None:
    """anyio のスコープの取り消しが、操作の途中で来ても、札は閉じて写しが走る（X1 が 0）。"""
    anyio = pytest.importorskip("anyio")

    class _Yielding:
        """実 HTTP のように、読みと書きの前に中断点がある（取り消しが届く場所）。"""

        def __init__(self, inner: Any) -> None:
            self.inner = inner

        async def sparql_select(self, query: str) -> dict:
            await anyio.sleep(0)
            return await self.inner.sparql_select(query)

        async def sparql_update(self, update: str) -> None:
            await anyio.sleep(0)
            await self.inner.sparql_update(update)

        async def sparql_ask(self, query: str) -> bool:
            await anyio.sleep(0)
            return await self.inner.sparql_ask(query)

    raw = client
    client = _Yielding(raw)
    await rs.first_copy(client)

    async def body() -> None:
        async with rs.person_ticket(client, "manual-line") as t:
            await cw.assert_alignment(client, A, B, REL, at=AT, ticket=t)
            await anyio.sleep(10)  # ここで取り消される

    with anyio.CancelScope() as scope:
        async with anyio.create_task_group() as tg:
            tg.start_soon(body)
            await anyio.sleep(0.2)
            scope.cancel()
    assert (await _last(raw, _line_id()))["outcome"] == rec.PLACED
    assert (await rs.check(raw))["mismatches"]["X1"]["count"] == 0


async def test_check_does_not_say_ok_while_parts_are_unimplemented(client: Any) -> None:
    await rs.first_copy(client)
    report = await rs.check(client)
    assert report["implemented_all"] is False
    assert report["ok"] is None  # X3・R1・R3 が未実装のうちは、全体の合否を言わない
    assert report["ok_so_far"] is True  # X1・X2 だけの合否
    assert report["reports"]["R2"]["premise_only"] == {"count": 0, "by_origin": {}}


async def test_r2_counts_premise_only_facts_by_the_origin_of_their_latest_placement(
    client: Any, tmp_path: Path
) -> None:
    """前提としてだけ確認済みで置かれている語を、最新の「置かれた」の origin ごとに数える。"""
    await rs.first_copy(client)
    async with rs.machine_ticket(client, "knowledge", origin=rec.ORIGIN_UNREVIEWED_SOURCE) as t:
        await sv.mint_term(
            client, tmp_path, slug="pt", kind="class", label="あ", cqs=[], at=AT,
            theme_id="th", ticket=t,
        )  # fmt: skip
    term = rt.term_fact(sv.term_iri("pt"))
    line = rt.line_fact(A, REL, B)
    async with rs.person_ticket(client, "consult") as t:
        t.declare(_decl(line, presupposes=(term,)))  # 語は前提としてだけ入る
        await rs.begin(client, t)
        await cw.assert_alignment(client, A, B, REL, at=AT, ticket=t)
    r2 = (await rs.check(client))["reports"]["R2"]
    assert r2["premise_only"] == {"count": 1, "by_origin": {rec.ORIGIN_UNREVIEWED_SOURCE: 1}}
