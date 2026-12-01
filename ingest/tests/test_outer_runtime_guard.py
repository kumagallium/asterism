"""実行時の見張り（``ASTERISM_ASSERT_OUTER_MARKS=1``）の検査。書き手の AST の検査を補う。"""

from __future__ import annotations

import httpx
import pytest

from asterism import outer_marks, substrate
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig

ONT = substrate.ontology_graph_iri("ds-x")
VER = substrate.versioned_graph_iri("ds-x", 1)


def _client() -> OxigraphClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(204)

    inner = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://t")
    return OxigraphClient(OxigraphConfig(base_url="http://t"), client=inner)


def test_update_targets_reads_only_the_write_targets() -> None:
    t = outer_marks.update_targets
    assert t(f"INSERT DATA {{ GRAPH <{ONT}> {{ <a> <b> <c> }} }}") == {ONT}
    assert t(f"DELETE WHERE {{ GRAPH <{ONT}> {{ <a> ?p ?o }} }}") == {ONT}
    assert t(f"DROP SILENT GRAPH <{ONT}>") == {ONT}
    assert t(f"CLEAR GRAPH <{ONT}>") == {ONT}
    assert t(f"MOVE SILENT GRAPH <{VER}> TO GRAPH <{ONT}>") == {VER, ONT}
    # 読むだけの WHERE の中の IRI は数えない
    assert t(
        f"DELETE {{ GRAPH <{ONT}> {{ ?s ?p ?o }} }} WHERE {{ GRAPH <{VER}> {{ ?s ?p ?o }} }}"
    ) == {ONT}
    assert t(
        f"INSERT {{ GRAPH <{VER}> {{ ?s ?p ?o }} }} WHERE {{ GRAPH <{ONT}> {{ ?s ?p ?o }} }}"
    ) == {VER}
    # 複数の操作
    assert t(f"DROP SILENT GRAPH <{ONT}> ; INSERT DATA {{ GRAPH <{VER}> {{ <a> <b> <c> }} }}") == {
        ONT,
        VER,
    }


def test_which_graphs_are_watched() -> None:
    assert outer_marks.is_mirrored_small(ONT)
    assert outer_marks.is_mirrored_small(substrate.meta_graph_iri("x"))
    assert outer_marks.is_mirrored_small(substrate.moved_graph_iri("x"))
    assert outer_marks.is_mirrored_small(substrate.ALIGNMENT_GRAPH)
    assert outer_marks.is_mirrored_small(substrate.SHARED_VOCAB_GRAPH)
    assert outer_marks.is_mirrored_small(substrate.RELATION_CATALOG_GRAPH)
    assert outer_marks.is_mirrored_small(substrate.OPERATION_CATALOG_GRAPH)
    assert outer_marks.is_mirrored_small(substrate.SOURCE_CATALOG_GRAPH)
    # 版のグラフ・旗は対象外
    assert not outer_marks.is_mirrored_small(VER)
    assert not outer_marks.is_mirrored_small(substrate.CONTROL_GRAPH_IRI)


async def test_a_product_writer_without_the_marks_is_caught_and_with_them_passes() -> None:
    c = _client()
    # 製品の書き手（substrate.drop_graph）が、印を通らずに ontology へ書く → 見つかる
    with pytest.raises(AssertionError):
        await substrate.drop_graph(c, ONT)
    # 印で挟めば通る
    async with outer_marks.marking(c, ONT):
        await substrate.drop_graph(c, ONT)
    # 版のグラフは対象外
    await substrate.drop_graph(c, VER)
    # 試験が直に流す書き込みは対象外（試験の準備）
    await c.sparql_update(f"DROP SILENT GRAPH <{ONT}>")


async def test_the_guard_is_off_without_the_environment_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(outer_marks.ASSERT_ENV)
    await substrate.drop_graph(_client(), ONT)  # 本番では効かない


async def test_without_the_variable_the_update_text_is_not_even_scanned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """環境変数が無いとき ``update_targets`` は呼ばれない（本番の経路に何も足さない）。"""
    monkeypatch.delenv(outer_marks.ASSERT_ENV)
    called: list[str] = []

    def spy(update: str) -> set[str]:
        called.append(update)
        return set()

    monkeypatch.setattr(outer_marks, "update_targets", spy)
    c = _client()
    await c.sparql_update("DROP SILENT GRAPH <https://x/y>")
    await c.post_turtle_bytes(b"", graph_iri=ONT)
    assert called == []
    monkeypatch.setenv(outer_marks.ASSERT_ENV, "1")
    await c.sparql_update("DROP SILENT GRAPH <https://x/y>")
    assert called  # 立てれば走査する（この検査が効いている事の確認）
