# ruff: noqa: E501, RUF001
"""壊しても通っていた変異を落とす検査（反証 1 回目の 8）。

どれも、実装を 1 か所だけ壊すと落ちる事を確かめてある（``tests/test_outer_mutations.py`` の各検査の
下の「変異」の行）。外側が落ちたとき操作が失敗する検査（テーマ・目録・関係）は、外側を持つ形の
代役（``FailMirror``）で、内側が変わらない事まで見る。
"""

from __future__ import annotations

import pytest
from conftest import _Proc
from outer_world import EX, Stores, build_world, lit, make_stores, publish, put, toy_hub_builder
from test_confirmed_store import _Client as RelClient
from test_themes import _Client as ThemeClient
from test_themes import _heat

from asterism import outer_marks, substrate
from asterism import record_ticket as rt
from asterism import relation_store as rs
from asterism import source_store as ss
from asterism import themes
from asterism.outer_mirror import OuterWithdrawError
from asterism.records_testing import testing_ticket as _testing_ticket

AT = "2026-12-01T00:00:00+00:00"


class FailMirror:
    """外側を持つ形で、外側が落ちている代役。外す向きの口は、必ず ``OuterWithdrawError``。"""

    async def apply_removal(self, update: str, graphs=()) -> None:  # type: ignore[no-untyped-def]
        raise OuterWithdrawError("outer down")

    async def ensure_reachable(self) -> None:
        raise OuterWithdrawError("outer down")

    async def sync_after(self, graphs=(), *, hub: bool = False) -> None:  # type: ignore[no-untyped-def]
        return None


def _down(client) -> None:  # type: ignore[no-untyped-def]
    client.outer_mirror = FailMirror()


# ---------------------------------------------------------------------------
# 外側が落ちているとき、外す道は失敗し、内側は変わらない


async def test_theme_removal_fails_first_and_changes_nothing_when_outer_is_down(tmp_path) -> None:  # type: ignore[no-untyped-def]
    # 変異: remove_theme_cascade の require_outer を消す → テーマの記録が先に消える
    c = ThemeClient()
    await themes.commit_theme(c, tmp_path, _heat(id="heat"), at=AT, ticket=_testing_ticket())
    before = (tmp_path / "vocab-shared" / "themes.json").read_text(encoding="utf-8")
    shared = c.triples(substrate.SHARED_VOCAB_GRAPH)
    _down(c)
    with pytest.raises(OuterWithdrawError):
        await themes.remove_theme_cascade(c, tmp_path, "heat", ticket=_testing_ticket())
    assert (tmp_path / "vocab-shared" / "themes.json").read_text(encoding="utf-8") == before
    assert c.triples(substrate.SHARED_VOCAB_GRAPH) == shared


def _row(name: str):  # type: ignore[no-untyped-def]
    from test_source_store import _row as row

    return row(name)


async def test_catalog_replace_goes_outer_first_and_fails_with_inner_untouched() -> None:
    # 変異: source_store.replace の外側が先（outer_removal）を消す → 外側が落ちていても書き換わる
    c = RelClient()
    await ss.replace(c, [_row("a"), _row("b")], at=AT)
    before = await ss.read_catalog(c)
    _down(c)
    with pytest.raises(OuterWithdrawError):
        await ss.replace(c, [_row("a")], at=AT)
    assert await ss.read_catalog(c) == before


async def test_relation_delete_goes_outer_first_and_fails_with_inner_untouched() -> None:
    # 変異: relation_store の削除の outer_first を消す → 外側が落ちていても消える
    from asterism import relation_catalog as rc
    from test_relation_human import _spec

    rc.set_human((), ())
    try:
        c = RelClient()
        await rs.seed_builtin(c, at=AT, ticket=_testing_ticket())
        rel = await rs.add_relation(c, _spec(), at=AT, ticket=_testing_ticket())
        await rs.refresh_human(c)
        _down(c)
        with pytest.raises(OuterWithdrawError):
            await rs.delete_relation(c, rel.name, ticket=_testing_ticket())
        assert any(r.name == rel.name for r in (await rs.read_human(c))[0])
        # 直す（update）も、消す部分が外側が先
        with pytest.raises(OuterWithdrawError):
            await rs.update_relation(
                c, rel.name, definition={"ja": "別の説明"}, ticket=_testing_ticket()
            )
    finally:
        rc.set_human((), ())


# ---------------------------------------------------------------------------
# 旗の書き込みは 1 回の更新（分けると半端な姿ができる）


class _Spy:
    def __init__(self) -> None:
        self.updates: list[str] = []

    async def sparql_update(self, q: str) -> None:
        self.updates.append(q)

    async def sparql_select(self, q: str) -> dict:
        return {"results": {"bindings": []}}


def _control_updates(spy: _Spy) -> list[str]:
    return [u for u in spy.updates if substrate.CONTROL_GRAPH_IRI in u and "outer-marks" not in u]


async def test_flag_writes_are_one_update_each() -> None:
    # 変異: mark_graph_promoted / reinstate / promote の旗の書き込みを分割する → 回数が増えて落ちる
    key = substrate.canonical_graph_iri("ds")
    t = rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=rt.ENTRY_TEST)
    spy = _Spy()
    await substrate.mark_graph_promoted(spy, key, live_graph=key + "/v1", ticket=t)
    assert len(_control_updates(spy)) == 1
    spy = _Spy()
    await substrate.reinstate_canonical(spy, key, ticket=t)
    assert len(_control_updates(spy)) == 1
    spy = _Spy()
    await substrate.promote_to_canonical(spy, key, key + "/v2", ticket=t)
    assert len([u for u in _control_updates(spy) if "pendingDrop" not in u]) == 1


# ---------------------------------------------------------------------------
# 写す役の変異（本物の Oxigraph 2 つ）


async def _world(oxi_pair: tuple[_Proc, _Proc]) -> tuple[Stores, dict[str, str]]:
    st = await make_stores(oxi_pair[0].url, oxi_pair[1].url, hub_builder=toy_hub_builder)
    n = await build_world(st.inner_client)
    await st.mirror.rebuild()
    return st, n


async def test_mark_writing_marks_before_the_write_even_when_the_write_fails(oxi_pair) -> None:  # type: ignore[no-untyped-def]
    # 変異: mark_writing を空にする → 失敗した書き込みに w- が残らない
    st, _ = await _world(oxi_pair)
    try:
        g = substrate.ontology_graph_iri("ds-a")

        async def boom(q: str) -> None:
            raise ConnectionError("fail")

        with pytest.raises(ConnectionError):
            async with outer_marks.marking(st.inner_client, g):
                await boom("x")
        assert (await outer_marks.read_marks(st.inner_client))[g].startswith("w-")
    finally:
        await st.aclose()


async def test_a_stale_plan_does_not_copy_a_version_retracted_meanwhile(oxi_pair) -> None:  # type: ignore[no-untyped-def]
    # 変異: _still_wanted を常に真にする → 取り下げた版の本体が外側へ写る
    st, n = await _world(oxi_pair)
    try:
        vg = await publish(st.inner_client, "ds-n", 1, triples=f"<{EX}n/1> <{EX}p> {lit('n')} .")
        stale = await st.mirror.plan()  # 公開中の姿
        await substrate.retract_canonical(
            st.inner_client,
            substrate.canonical_graph_iri("ds-n"),
            invalidated_at="2026-12-01T00:00:00Z",
            ticket=rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=rt.ENTRY_TEST),
        )

        async def plan(**_k):  # type: ignore[no-untyped-def]
            return stale

        st.mirror.plan = plan  # type: ignore[method-assign]
        await st.mirror.sync(full=True)
        names = await st.outer.sparql_select("SELECT DISTINCT ?g WHERE { GRAPH ?g {} }")
        got = {b["g"]["value"] for b in names["results"]["bindings"]}  # type: ignore[index]
        assert vg not in got
    finally:
        await st.aclose()


async def test_lines_to_unpublished_terms_are_gone_including_the_line_triple(oxi_pair) -> None:  # type: ignore[no-untyped-def]
    # 変異: 線の ?o の端点の絞りを消す → 線の文そのもの（record ではない）が外側に残る
    st, _ = await _world(oxi_pair)
    try:
        d = await st.outer.sparql_select(
            f"SELECT (COUNT(*) AS ?c) WHERE {{ GRAPH <{substrate.ALIGNMENT_GRAPH}> {{ ?s ?p ?o "
            f"FILTER(?o IN (<{EX}term/r>, <{EX}term/d>, <{EX}term/u>) || ?s IN (<{EX}term/r>, <{EX}term/d>, <{EX}term/u>)) }} }}"
        )
        assert d["results"]["bindings"][0]["c"]["value"] == "0"  # type: ignore[index]
    finally:
        await st.aclose()


async def test_deep_check_compares_version_counts(oxi_pair) -> None:  # type: ignore[no-untyped-def]
    # 変異: 深い検査の版の件数比べを消す → 印が同じで中身が違う版を見落とす
    st, n = await _world(oxi_pair)
    try:
        await put(st.outer, n["b_v1"], f"<{EX}b/extra> <{EX}p> {lit('x')} .")
        rep = await st.mirror.check(deep=True)
        bad = [r for r in rep["graphs"] if r["graph"] == n["b_v1"]]
        assert bad and bad[0]["state"] == "mismatch"
    finally:
        await st.aclose()


async def test_prune_synced_forgets_graphs_that_are_no_longer_expected(oxi_pair) -> None:  # type: ignore[no-untyped-def]
    # 変異: _prune_synced を空にする → 消えたグラフの控えが残る
    st, n = await _world(oxi_pair)
    try:
        await substrate.retract_canonical(
            st.inner_client,
            substrate.canonical_graph_iri("ds-b"),
            invalidated_at="2026-12-01T00:00:00Z",
            ticket=rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=rt.ENTRY_TEST),
        )
        await st.mirror.sync()
        synced = await st.mirror._synced()
        assert n["b_v1"] not in synced
        assert substrate.ontology_graph_iri("ds-b") not in synced
    finally:
        await st.aclose()


async def test_hub_signature_follows_the_alignment_graph(oxi_pair) -> None:  # type: ignore[no-untyped-def]
    # 変異: ハブの署名から線のグラフを外す → 線が変わってもハブを作り直さない
    st, _ = await _world(oxi_pair)
    try:
        async with outer_marks.marking(st.inner_client, substrate.ALIGNMENT_GRAPH):
            await put(
                st.inner_client,
                substrate.ALIGNMENT_GRAPH,
                f"<{EX}term/a> <http://www.w3.org/2000/01/rdf-schema#subClassOf> <https://standard.example/qk/Mass> .",
            )
        res = await st.mirror.sync()
        assert substrate.ALIGNMENT_GRAPH in res.copied
        assert res.hubs_rebuilt, "線が変わったのにハブを作り直していない"
    finally:
        await st.aclose()
