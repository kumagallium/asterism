# ruff: noqa: E501, RUF001
"""付け替えの前と後で、外側の口の答えが同じ（契約 §2.6・金のファイル）。

金のファイル ``tests/data/outer_equivalence_golden.json`` は、**前のコード（#881 の枝）**に同じ作り物
（``tests/outer_equivalence.py`` の ``seed``）を作って同じ問いを投げた答え。作り方（別の worktree と
その venv。前の枝は読むだけ）::

    <前の枝>/api/.venv/bin/python -I tests/outer_equivalence.py --out golden.json \\
        --inner <内側の URL> --work <作業の場所>

ここでは、後のコード（外側を作り、戸口越しに読む）の答えが、金のファイルと同じであることを確かめる。
違ってよいのは ``EXPECTED_DIFFS`` に理由つきで挙げた物だけ（契約の C の一覧と、H29 の直し）。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from tests.outer_equivalence import collect, seed
from tests.outer_real import Proc

GOLDEN = Path(__file__).parent / "data" / "outer_equivalence_golden.json"

#: 答えが変わってよい物（キーと**ちょうど**一致。前置き一致にしない）と理由
_ALPHA_ONTO = "https://kumagallium.github.io/asterism/graph/ontology/<alpha-id>"
EXPECTED_DIFFS: dict[str, str] = {
    'mcp/answer_knowledge_question {"tool_name": "kq_a"}items': "C3: 知識の問いの根拠に、取り下げた知識の束の写しの文が出ない（前は本文が出た・後は根拠が空）",
    "describe/https://example.org/eq/nope": "C5: 知らない ID の Turtle は 404（前は 200・空）",
    "sparql/CONSTRUCT { <https://example.org/eq/alpha/sample/0> ?p ?o } WHERE { <https://example.org/eq/alpha/sample/0> ?p ?o }": "H29: 前は 502（足し方が CONSTRUCT で構文エラー）。後は読める",
    "sparql/DESCRIBE <https://example.org/eq/alpha/sample/0>": "H29: 前は 502（DESCRIBE <iri> に範囲が付かない・構文エラー）。後は読める",
    f"sparql/SELECT ?s ?l WHERE {{ GRAPH <{_ALPHA_ONTO}> {{ ?s <http://www.w3.org/2000/01/rdf-schema#label> ?l }} }} ORDER BY ?s": "範囲: 名前を挙げた ontology は、戸口の読み範囲に入る（前は FROM NAMED が版だけで 0 件）",
    "sparql/SELECT ?s ?l WHERE { GRAPH <https://kumagallium.github.io/asterism/graph/vocab/shared> { ?s <http://www.w3.org/2000/01/rdf-schema#label> ?l } } ORDER BY ?s": "範囲: 共通の語彙は、戸口の読み範囲に入る（前は 0 件）",
}


def _flatten(d: Any, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(d, dict) and prefix.count("/") < 2:
        for k, v in d.items():
            out.update(_flatten(v, f"{prefix}{k}/" if prefix.count("/") < 1 else f"{prefix}{k}"))
    else:
        out[prefix.rstrip("/")] = d
    return out


def _allowed(key: str) -> bool:
    return key in EXPECTED_DIFFS


def test_answers_are_the_same_before_and_after_the_switch(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    work = tmp_path / "w"
    work.mkdir()

    async def go() -> dict[str, Any]:
        ids = await seed(inner.url, work / "registry")
        res = await collect(work, inner.url, outer.url, ids)
        text = json.dumps(res, ensure_ascii=False, sort_keys=True)
        for tag, did in ids.items():
            text = text.replace(did, f"<{tag}-id>")
        return json.loads(text)  # type: ignore[no-any-return]

    new_raw = asyncio.run(go())
    golden = json.loads(GOLDEN.read_text())
    new = _flatten(new_raw)
    old = _flatten(golden)
    assert set(old) == set(new)
    diffs = sorted(k for k in old if old[k] != new[k])
    unexpected = [k for k in diffs if not _allowed(k)]
    assert unexpected == [], {k: (old[k], new[k]) for k in unexpected}
    # 許した差は、実際に差になっている（許可リストが古くならない）
    for key in EXPECTED_DIFFS:
        assert key in diffs, key
    # togomcp の説明ファイル（mie）は前と 1 字も違わない
    assert not [k for k in diffs if k.startswith("mie")]
    assert "FROM <https://kumagallium.github.io/asterism/graph/canonical/dataset-aaaaaaaa/v3>" in golden["mie"]["projected"]
    # MCP の読む道具・持ち帰りの束は、許可した C3 の 1 件のほかは 1 つも違わない
    assert [k for k in diffs if k.startswith(("mcp/", "export"))] == [
        'mcp/answer_knowledge_question {"tool_name": "kq_a"}items'
    ]
    # 知識の問いは実際に答えを返している（found:false で比べていない）。前は根拠の本文が出て、後は出ない
    k = 'answer_knowledge_question {"tool_name": "kq_a"}'
    old_a, new_a = golden["mcp"][k], new_raw["mcp"][k]
    assert old_a["found"] is True and new_a["found"] is True and new_a["count"] == 1
    assert "LEAKMARK" in json.dumps(old_a) and "LEAKMARK" not in json.dumps(new_a)
