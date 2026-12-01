# ruff: noqa: E501
'''`untyped_numeric_warnings`（呼び手の問いが届く助言）: 字句分けの実装が、前の正規表現の実装と同じ警告を出す。

期待値は、前の実装（`feat/outer-store-build:mcp/src/asterism_mcp/tools.py` の正規表現版）を同じ問いに当てた結果（変数の名前の並び）を
固定した物。前の実装は呼び手の長い入力で 2 乗に遅かった（CodeQL py/polynomial-redos）ので、字句分けに替えた。
'''

from __future__ import annotations

import re
import time

import pytest

from asterism.answer_tools import untyped_numeric_warnings

P = 'PREFIX ex: <https://example.test/>\n'

EXPECTED: dict[str, list[str]] = {
    'SELECT ?s ?v WHERE { ?s ex:value ?v } ORDER BY ?v': ['v'],
    'SELECT ?s ?v WHERE { ?s <https://example.test/value> ?v } ORDER BY DESC(?v) LIMIT 5': ['v'],
    'SELECT ?s ?v WHERE { ?s ex:value ?v } ORDER BY ?v LIMIT 5 OFFSET 2': ['v'],
    'SELECT (MAX(?v) AS ?m) WHERE { ?s ex:value ?v }': ['m', 'v'],
    'SELECT (MAX(?v) AS ?m) (MIN(?v) AS ?n) WHERE { ?s ex:value ?v }': ['m', 'n', 'v'],
    'SELECT ?k (SUM(?v) AS ?t) WHERE { ?s ex:kind ?k ; ex:value ?v } GROUP BY ?k': ['t', 'v'],
    'SELECT ?k (AVG(?v) AS ?a) WHERE { ?s ex:kind ?k ; ex:value ?v } GROUP BY ?k HAVING (AVG(?v) > 10)': ['a', 'v'],
    'SELECT ?k ?v WHERE { ?s ex:kind ?k ; ex:value ?v } GROUP BY ?k ?v HAVING (?v > 10) ORDER BY ?k': ['v'],
    'SELECT ?s ?v WHERE { ?s ex:value ?v FILTER(?v > 5) }': ['v'],
    'SELECT ?s ?v WHERE { ?s ex:value ?v FILTER(?v < 100 && ?v > 20) }': ['v'],
    'SELECT ?s ?v WHERE { ?s ex:value ?v FILTER(?v >= 5) }': ['v'],
    'SELECT ?s ?v WHERE { ?s ex:value ?v FILTER(?v = 5) }': [],
    "SELECT ?s ?v ?n WHERE { ?s ex:value ?v ; ex:name ?n FILTER(?n != 'x') }": [],
    "SELECT ?s ?v ?n WHERE { ?s ex:value ?v ; ex:name ?n FILTER(CONTAINS(?n, 'summary')) }": ['n'],
    'SELECT ?s ?v ?n WHERE { ?s ex:value ?v ; ex:name ?n FILTER(?n = <https://example.test/x>) }': ['n'],
    'SELECT ?s ?label WHERE { ?s ex:label ?label }': [],
    'SELECT ?s ?v WHERE { ?s ex:value ?v } # ORDER BY ?v': [],
    'SELECT ?s ?v WHERE { ?s <https://example.test/o#rder> ?v } ORDER BY ?s': ['s'],
    'SELECT ?s ?v WHERE { ?s ex:value ?v } ORDER BY ?v # trailing ORDER': ['v'],
    'SELECT ?s ?w WHERE { ?s ex:value ?v ; ex:w ?w FILTER(?w < 3) } ORDER BY ?v': ['v', 'w'],
    'SELECT (MAX(?i) AS ?m) WHERE { ?s ex:i ?i }': ['i', 'm'],
    'SELECT (MAX(xsd:double(?i)) AS ?m) WHERE { ?s ex:i ?i }': ['i'],
    'SELECT ?s ?i WHERE { ?s ex:i ?i } ORDER BY xsd:double(?i)': ['i'],
    'SELECT ?x ?y WHERE { ?s ex:x ?x ; ex:y ?y } ORDER BY ?x HAVING (?y > 1)': ['x', 'y'],
    'SELECT ?a ?b WHERE { ?s ex:a ?a ; ex:b ?b FILTER(?a < ?b) }': ['a', 'b'],
    'SELECT ?a ?b WHERE { ?s ex:a ?a ; ex:b ?b FILTER(STR(?a) = "order") }': [],
    'SELECT ?a WHERE { ?s ex:a ?a FILTER(?a > 1) FILTER(?a < 9) }': ['a'],
    'SELECT ?a ?b WHERE { ?s ex:a ?a ; ex:b ?b } ORDER BY ?a LIMIT 3': ['a'],
    'SELECT ?a ?b WHERE { ?s ex:a ?a ; ex:b ?b } ORDER BY ?a OFFSET 3': ['a'],
    'SELECT ?a ?b WHERE { ?s ex:a ?a ; ex:b ?b . FILTER(?b > 2) } ORDER BY ?a': ['a', 'b'],
    'SELECT ?a ?b WHERE { { SELECT ?a WHERE { ?s ex:a ?a } ORDER BY ?a LIMIT 2 } ?s ex:b ?b }': ['a'],
    'SELECT ?a WHERE { ?s ex:a ?a . BIND(?a * 2 AS ?c) }': [],
    'SELECT ?c WHERE { ?s ex:a ?a . BIND(?a * 2 AS ?c) } ORDER BY ?c': ['c'],
    'SELECT ?a WHERE { ?s ex:a ?a } ORDER  BY\n  ?a': ['a'],
    'select ?a where { ?s ex:a ?a } order by ?a': ['a'],
    'SELECT ?a WHERE { ?s ex:a ?a FILTER ( ?a > 1 ) }': ['a'],
    'SELECT ?日本 WHERE { ?s ex:a ?日本 } ORDER BY ?日本': ['日本'],
}


def _cols(q: str) -> list[str]:
    return sorted(set(re.findall(r"[?$](\w+)", q)))


@pytest.mark.parametrize("q", sorted(EXPECTED))
def test_same_warnings_as_the_regex_implementation(q: str) -> None:
    full = P + q
    cols = _cols(full)
    rows = [{c: {"type": "literal", "value": "9.4"} for c in cols}]
    got = sorted(w["variable"] for w in untyped_numeric_warnings(full, cols, rows))
    assert got == EXPECTED[q]


def test_the_expectations_are_not_all_empty() -> None:
    assert sum(1 for v in EXPECTED.values() if v) >= 15
    assert sum(1 for v in EXPECTED.values() if not v) >= 5


def test_a_query_the_lexer_refuses_gives_no_warning_without_raising() -> None:
    rows = [{"x": {"type": "literal", "value": "9.4"}}]
    for q in ('SELECT ?x WHERE { ?s ?p ?x } ORDER BY ?x "unterminated', "SELECT ?x \\u0057HERE { } ORDER BY ?x"):
        assert untyped_numeric_warnings(q, ["x"], rows) == []


@pytest.mark.parametrize(
    "text",
    [" " * 200_000, "(" * 200_000, "()" * 100_000, "ORDER" + " " * 200_000 + "BY ?x", "FILTER ( " * 25_000],
)
def test_long_inputs_return_within_a_second(text: str) -> None:
    rows = [{"x": {"type": "literal", "value": "9.4"}}]
    t = time.perf_counter()
    untyped_numeric_warnings("SELECT ?x WHERE { ?s ?p ?x } " + text, ["x"], rows)
    assert time.perf_counter() - t < 1.0
