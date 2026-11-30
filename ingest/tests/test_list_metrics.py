"""指標の一覧（``catalog.list_metrics``・設計 §24.6・ADR metric-list.md）。"""

from __future__ import annotations

import json
from pathlib import Path

from asterism import shared_vocab
from asterism.catalog import SHARED_OWNER_ID, find_datasets, list_metrics

TERM = "https://kumagallium.github.io/asterism/shared-vocab/price"

RANKED = """
  - name: {name}
    title: "値段の高い順"
    description: "店ごとの値段を高い順に返す"
    output_kind: ranked
    parameters:
      - name: top_n
        type: integer
        default: 5
        minimum: 1
        maximum: 50
        description: "何件返すか"
    query: |
      SELECT ?s ?v WHERE {{ ?s <http://e.test/p> ?v }} ORDER BY DESC(?v) LIMIT {{{{top_n}}}}
    result:
      item:
        shop_iri: {{var: s, role: subject}}
        price: {{var: v, number: true, role: value, unit: "JPY"}}
"""

FACTS = """
  - name: {name}
    title: "店を探す"
    description: "名前で店を探す"
    parameters:
      - name: text
        required: true
    query: |
      SELECT ?s ?n WHERE {{ ?s <http://example.test/name> ?n . FILTER(CONTAINS(?n, {{{{text}}}})) }}
    result:
      item:
        shop_iri: s
        name: n
"""

# 宣言に output_kind が無いが、COUNT の集計なので機械が breakdown と推定する形
INFERRED = """
  - name: {name}
    title: "種類ごとの件数"
    description: "種類ごとに数える"
    query: |
      SELECT ?kind (COUNT(?s) AS ?n) WHERE {{ ?s a ?kind }} GROUP BY ?kind
    result:
      item:
        kind: kind
        n: {{var: n, number: true}}
"""


def _dataset(reg: Path, ds_id: str, body: str, **meta) -> Path:
    d = reg / ds_id
    d.mkdir(parents=True, exist_ok=True)
    base = {"id": ds_id, "name": ds_id, "promoted": True, "status": "active"}
    base.update(meta)
    (d / "meta.json").write_text(json.dumps(base), encoding="utf-8")
    (d / "query_tools.yaml").write_text("tools:" + body, encoding="utf-8")
    return d


def _reg(monkeypatch, tmp_path: Path) -> Path:
    monkeypatch.delenv("ASTERISM_BUNDLED_TOOLS", raising=False)
    reg = tmp_path / "registry"
    reg.mkdir()
    monkeypatch.setenv("CSV2RDF_REGISTRY_ROOT", str(reg))
    return reg


def test_empty_registry_lists_nothing(monkeypatch, tmp_path) -> None:
    _reg(monkeypatch, tmp_path)
    assert list_metrics() == {"metrics": [], "count": 0, "truncated": False}


def test_no_registry_at_all_lists_nothing(monkeypatch) -> None:
    monkeypatch.delenv("ASTERISM_BUNDLED_TOOLS", raising=False)
    monkeypatch.delenv("CSV2RDF_REGISTRY_ROOT", raising=False)
    assert list_metrics()["count"] == 0


def test_a_metric_is_a_typed_tool_that_is_not_plain_facts(monkeypatch, tmp_path) -> None:
    reg = _reg(monkeypatch, tmp_path)
    _dataset(
        reg,
        "shop-11111111",
        RANKED.format(name="top_prices") + FACTS.format(name="find_shop"),
        name="店の値段",
    )
    out = list_metrics()
    assert [m["name"] for m in out["metrics"]] == ["top_prices"]
    m = out["metrics"][0]
    assert m["output_kind"] == "ranked" and m["output_kind_inferred"] is False
    assert m["owner"] == {"kind": "dataset", "id": "shop-11111111", "name": "店の値段"}
    assert m["params"] == [
        {
            "name": "top_n",
            "type": "integer",
            "required": False,
            "description": "何件返すか",
            "default": 5,
            "minimum": 1,
            "maximum": 50,
        }
    ]
    # 値の列だけ（主語の列は値でない）。単位は宣言のまま。
    assert m["values"] == [{"key": "price", "role": "value", "unit": "JPY"}]
    assert "terms" not in m and "answering_datasets" not in m


def test_an_undeclared_kind_is_inferred_and_flagged(monkeypatch, tmp_path) -> None:
    reg = _reg(monkeypatch, tmp_path)
    _dataset(reg, "shop-11111111", INFERRED.format(name="counts"))
    m = list_metrics()["metrics"][0]
    assert m["output_kind"] == "breakdown" and m["output_kind_inferred"] is True
    assert m["values"] == [{"key": "n", "role": "count"}]


def test_drafts_and_retracted_are_hidden_unless_asked(monkeypatch, tmp_path) -> None:
    reg = _reg(monkeypatch, tmp_path)
    _dataset(reg, "draft-11111111", RANKED.format(name="draft_metric"), promoted=False)
    _dataset(reg, "gone-22222222", RANKED.format(name="gone_metric"), status="retracted")
    _dataset(reg, "live-33333333", RANKED.format(name="live_metric"))
    assert [m["name"] for m in list_metrics()["metrics"]] == ["live_metric"]
    names = {m["name"] for m in list_metrics(include_drafts=True)["metrics"]}
    assert names == {"draft_metric", "gone_metric", "live_metric"}


def test_the_name_is_the_served_name_find_datasets_reports(monkeypatch, tmp_path) -> None:
    reg = _reg(monkeypatch, tmp_path)
    # 同じ名前の 2 つ目と、サーバ自身の道具と同じ名前は ``{dataset}_`` が付く
    _dataset(reg, "a-11111111", RANKED.format(name="top_prices"))
    _dataset(
        reg, "b-22222222", RANKED.format(name="top_prices") + RANKED.format(name="list_metrics")
    )
    metric_names = {m["name"] for m in list_metrics()["metrics"]}
    assert metric_names == {"top_prices", "b-22222222_top_prices", "b-22222222_list_metrics"}
    tool_names = {t["name"] for d in find_datasets()["datasets"] for t in d["tools"]}
    assert metric_names == tool_names


def test_shared_owner_id_matches_shared_vocab() -> None:
    assert SHARED_OWNER_ID == shared_vocab.REGISTRY_ID


def test_cross_dataset_metrics_are_owned_by_the_shared_vocabulary(monkeypatch, tmp_path) -> None:
    reg = _reg(monkeypatch, tmp_path)
    _dataset(reg, "shop-11111111", RANKED.format(name="top_prices"), name="店の値段")
    shared = RANKED.format(name="price_ranking_all") + f"    for_terms: ['{TERM}']\n"
    orphan = RANKED.format(name="orphan_metric") + f"    for_terms: ['{TERM}-nobody']\n"
    _dataset(
        reg, SHARED_OWNER_ID, shared + orphan, name="共有のことば", is_shared_vocab=True
    )
    (reg / SHARED_OWNER_ID / "wired.json").write_text(
        json.dumps({"terms": {TERM: 2}}), encoding="utf-8"
    )
    out = list_metrics()
    # 共有のことばの指標が先。答えるデータセットの無い問い（orphan）は出ない。
    assert [m["name"] for m in out["metrics"]] == ["price_ranking_all", "top_prices"]
    m = out["metrics"][0]
    assert m["owner"] == {"kind": "shared", "id": SHARED_OWNER_ID, "name": "共有のことば"}
    assert m["terms"] == [TERM] and m["answering_datasets"] == 2


def test_keywords_all_must_match_and_limit_truncates(monkeypatch, tmp_path) -> None:
    reg = _reg(monkeypatch, tmp_path)
    _dataset(
        reg,
        "shop-11111111",
        RANKED.format(name="top_prices") + INFERRED.format(name="counts"),
        name="店の値段",
    )
    assert [m["name"] for m in list_metrics(["件数"])["metrics"]] == ["counts"]
    assert list_metrics("店の値段")["count"] == 2  # 持ち主の名前でも絞れる
    assert list_metrics(["件数", "高い"])["count"] == 0  # AND
    out = list_metrics(limit=1)
    assert out["count"] == 1 and out["truncated"] is True


def test_reads_the_registry_live(monkeypatch, tmp_path) -> None:
    reg = _reg(monkeypatch, tmp_path)
    assert list_metrics()["count"] == 0
    _dataset(reg, "late-11111111", RANKED.format(name="late_metric"))
    assert [m["name"] for m in list_metrics()["metrics"]] == ["late_metric"]


def test_bundled_examples_are_listed_only_on_opt_in(monkeypatch, tmp_path) -> None:
    _reg(monkeypatch, tmp_path)
    monkeypatch.setenv("ASTERISM_BUNDLED_TOOLS", "1")
    names = {m["name"] for m in list_metrics()["metrics"]}
    assert {"countries_by_population", "population_by_year"} <= names
    world = next(m for m in list_metrics()["metrics"] if m["name"] == "population_by_year")
    assert world["owner"]["kind"] == "dataset" and world["owner"]["id"] == "world"


def test_an_explicit_facts_declaration_is_never_inferred(monkeypatch, tmp_path) -> None:
    # 作者が「事実の一覧」と言った道具は、形が集計に見えても指標にしない（画面のカードと同じ）
    reg = _reg(monkeypatch, tmp_path)
    explicit = INFERRED.format(name="counts").replace(
        '    title: "種類ごとの件数"\n', '    title: "種類ごとの件数"\n    output_kind: facts\n'
    )
    assert "output_kind: facts" in explicit
    _dataset(reg, "shop-11111111", explicit)
    assert list_metrics()["count"] == 0


def test_listing_does_not_parse_dataset_descriptions(monkeypatch, tmp_path) -> None:
    reg = _reg(monkeypatch, tmp_path)
    _dataset(reg, "shop-11111111", RANKED.format(name="top_prices"))

    def boom(_dir):
        raise AssertionError("metadata.ttl must not be parsed for list_metrics")

    monkeypatch.setattr("asterism.catalog._ttl_description", boom)
    assert list_metrics()["count"] == 1
