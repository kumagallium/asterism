# ruff: noqa: E501
"""外側へ写す「線」の選び方が、本物の線の語（``crosswalk.XW``）で働く事の検査。

端点が読み範囲に無い（取り下げ・未公開・削除の）データセットの語である線は、線の三つ組だけでなく、
線のノードの来歴の行（理由・batch・draftedBy・日時・alignRelation…）も外側へ写らない。
線は ``crosswalk_runtime.assert_alignment`` で書く（手で三つ組を組まない）。
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from conftest import _Proc
from outer_world import EX, Stores, build_world, make_stores, put, ticket, toy_hub_builder

from asterism import crosswalk, substrate
from asterism.crosswalk_runtime import assert_alignment
from asterism.outer_mirror import XW as MIRROR_XW
from asterism.outer_mirror import nt_term

REL = "subClassOf"
AT = "2026-12-01T00:00:00+00:00"


@pytest.fixture
async def world(oxi_pair: tuple[_Proc, _Proc]) -> AsyncIterator[tuple[Stores, dict[str, str]]]:
    st = await make_stores(oxi_pair[0].url, oxi_pair[1].url, hub_builder=toy_hub_builder)
    names = await build_world(st.inner_client)
    try:
        yield st, names
    finally:
        await st.aclose()


async def _write_lines(st: Stores) -> dict[str, str]:
    """公開 A・B と、取り下げ R・削除 D・未公開 U の語を結ぶ線を、本物の道で書く。"""
    pairs = {
        "ok": (f"{EX}term/a", f"{EX}term/b"),
        "retracted": (f"{EX}term/a", f"{EX}term/r"),
        "deleted": (f"{EX}term/d", f"{EX}term/a"),
        "unpub": (f"{EX}term/u", f"{EX}term/b"),
    }
    nodes: dict[str, str] = {}
    for name, (s, t) in pairs.items():
        res = await assert_alignment(
            st.inner_client, s, t, REL, at=AT, reason=f"real_{name}", drafted_by="ai",
            batch="b1", ticket=ticket(),
        )
        nodes[name] = res["alignment_iri"]
    return nodes


async def _node_preds(client, node: str) -> set[str]:
    data = await client.sparql_select(
        f"SELECT ?p WHERE {{ GRAPH <{substrate.ALIGNMENT_GRAPH}> {{ <{node}> ?p ?o }} }}"
    )
    return {b["p"]["value"] for b in data["results"]["bindings"]}  # type: ignore[index]


def test_mirror_uses_the_real_crosswalk_namespace() -> None:
    assert MIRROR_XW == crosswalk.XW


async def test_outside_range_line_nodes_do_not_reach_outer(world: tuple[Stores, dict[str, str]]) -> None:
    st, _ = world
    nodes = await _write_lines(st)
    await st.mirror.rebuild()
    for name in ("retracted", "deleted", "unpub"):
        left = await _node_preds(st.outer, nodes[name])
        assert left == set(), (name, sorted(left))


async def test_in_range_line_node_is_fully_mirrored(world: tuple[Stores, dict[str, str]]) -> None:
    st, _ = world
    nodes = await _write_lines(st)
    await st.mirror.rebuild()
    inner = await _node_preds(st.inner_client, nodes["ok"])
    assert inner
    assert await _node_preds(st.outer, nodes["ok"]) == inner
    assert f"{crosswalk.XW}reason" in inner and f"{crosswalk.XW}alignRelation" in inner


async def test_startup_sync_removes_already_leaked_rows(world: tuple[Stores, dict[str, str]]) -> None:
    st, _ = world
    nodes = await _write_lines(st)
    await st.mirror.rebuild()
    # 直す前の写し方で漏れた状態を作る: 範囲外の線のノードの行を、外側の線のグラフへ直に足す
    for name in ("retracted", "deleted", "unpub"):
        data = await st.inner_client.sparql_select(
            f"SELECT ?s ?p ?o WHERE {{ GRAPH <{substrate.ALIGNMENT_GRAPH}> {{ ?s ?p ?o . FILTER(?s = <{nodes[name]}>) }} }}"
        )
        triples = " ".join(
            f"{nt_term(b['s'])} {nt_term(b['p'])} {nt_term(b['o'])} ."
            for b in data["results"]["bindings"]  # type: ignore[index]
        )
        await put(st.outer_writer_client, substrate.ALIGNMENT_GRAPH, triples)
    assert await _node_preds(st.outer, nodes["retracted"])  # 漏れた状態になっている
    # 起動（出来た印が在る外側 → 深い合わせ）で外れる
    await st.mirror.ensure_built()
    for name in ("retracted", "deleted", "unpub"):
        assert await _node_preds(st.outer, nodes[name]) == set(), name
    assert await _node_preds(st.outer, nodes["ok"])  # 消えすぎない
