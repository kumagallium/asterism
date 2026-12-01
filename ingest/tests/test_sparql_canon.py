# ruff: noqa: E501, RUF001
"""自前の字句分け（正準形）の単体の検査。"""

from __future__ import annotations

import pytest

from asterism.sparql_canon import CanonError, canonicalize


def canon(text: str) -> str:
    return canonicalize(text).text


@pytest.mark.parametrize(
    "text",
    [
        "SELECT * WHERE { ?s ?p ?o }",
        'SELECT ?s WHERE { ?s <http://x/p> "a\\u0022b" } # c\n',
        "SELECT * WHERE { ?a<?b && ?c>1 }",
        'ASK { ?s ?p """x"y""z""" }',
        "SELECT ?s WHERE { ?s ex:p 'it''s' }",
        'SELECT "日本"@ja ?温度 WHERE { ?s ex:温度 ?温度 . ?s <http://x/日本語> "x"^^<http://t> }',
        r'SELECT ?s WHERE { ?s ?p "line1\nline2\ttab\\ \" \'" }',
        'SELECT ?s WHERE { ?s ?p """multi\nline "quoted" """ }',
    ],
)
def test_round_trip_the_canonical_form_is_a_fixed_point(text: str) -> None:
    once = canon(text)
    assert canon(once) == once


def test_comments_are_dropped_and_strings_get_one_shape() -> None:
    assert "#" not in canon("SELECT * WHERE { ?s ?p ?o } # tail\n# more\n")
    assert canon("SELECT ?s WHERE { ?s ?p '''a\"b''' }") == 'SELECT ?s WHERE { ?s ?p "a\\"b" }'
    assert canon('SELECT ?s WHERE { ?s ?p "a\\u0022b" }') == 'SELECT ?s WHERE { ?s ?p "a\\"b" }'
    assert canon('SELECT ?s WHERE { ?s ?p "日" }') == 'SELECT ?s WHERE { ?s ?p "\\u65E5" }'
    assert canon('SELECT ?s WHERE { ?s ?p "x"^^<http://t> }').endswith('"x"^^<http://t> }')  # 隣り合わせを保つ
    assert canon("SELECT * WHERE {\r\n ?s ?p ?o\r\n}") == "SELECT * WHERE {\n ?s ?p ?o\n}"


@pytest.mark.parametrize(
    "text",
    [
        "SELECT * # x\r FROM <http://g>\n WHERE { ?s ?p ?o }",  # \r だけの改行
        "SELECT * WHERE { ?s ?p ?o }\r",
        'SELECT * WHERE { ?s ?p "unterminated }',
        'SELECT * WHERE { ?s ?p "a\\qb" }',  # 不正なエスケープ
        'SELECT * WHERE { ?s ?p "\\uD800" }',  # サロゲート
        "SELECT * WHERE { ?s ?p ex:a\\.b }",  # 接頭辞つき名前のバックスラッシュ
        'SELECT * WHERE { BIND("\\u0022" AS ?a) \\u0053ERVICE <http://x> { } }',  # 文字列の外の \u
        "SELECT　* WHERE { ?s ?p ?o }",  # 全角空白
        "SELECT ﻿* WHERE { ?s ?p ?o }",  # BOM
        "SELECT * WHERE { ?s ?p ?o }",  # 行区切り
        "SELECT * WHERE { ?s ?p ?o }\x00",
        "SELECT * WHERE { ?s ?p ?o }\x0b",
        "SELECT * WHERE { ?s <p\\u0061> ?o }",  # IRI の中の \u（IRIREF でない → コードのバックスラッシュ）
    ],
)
def test_refused_forms(text: str) -> None:
    with pytest.raises(CanonError):
        canonicalize(text)


def test_non_ascii_names_pass_but_other_non_ascii_does_not() -> None:
    assert "ex:温度" in canon("SELECT ?温度 WHERE { ?s ex:温度 ?温度 }")
    assert "<http://x/日本語>" in canon("SELECT * WHERE { ?s <http://x/日本語> ?o }")
    for bad in (" ", "​", "", "\u0085"):
        with pytest.raises(CanonError):
            canonicalize(f"SELECT{bad}* WHERE {{ ?s ?p ?o }}")


def test_words_are_decided_on_code_tokens_only() -> None:
    words = lambda t: canonicalize(t).words()  # noqa: E731
    assert "service" not in words('SELECT * WHERE { ?s ?p "SERVICE <http://x> {}" }')
    assert "from" not in words('SELECT * WHERE { ?s ?p ?o FILTER(?o != "FROM <x>") } # FROM <y>')
    assert "from" not in words("SELECT ?from WHERE { ?s ex:from ?from . from:x ?p ?o }")
    assert "from" not in words('SELECT * WHERE { ?s ?p "x"@from }')
    assert "from" in words("SELECT * FROM <http://g> WHERE { }")
    assert "service" in words("select * where { service <http://x> { } }")
    assert "from" in words("SELECT *\nfrom\n<http://g> WHERE { }")


def test_speed_one_megabyte() -> None:
    import time

    big = "SELECT * WHERE { " + " ".join(f'?s <http://x/p{i}> "val {i} é" . # c\n' for i in range(25000)) + "}"
    assert len(big) > 1_000_000
    t = time.perf_counter()
    canonicalize(big, max_tokens=10**7)  # 既定の字句の上限は戸口が付ける。ここは速さだけを見る
    assert time.perf_counter() - t < 3.0


def test_default_limits_refuse_too_many_tokens_and_too_deep() -> None:
    with pytest.raises(CanonError) as ei:
        canonicalize("SELECT * WHERE { " + " ".join(f"?s ?p ?o{i} ." for i in range(3000)) + " }")
    assert ei.value.code == "too_complex"
    with pytest.raises(CanonError) as ei:
        canonicalize("SELECT * WHERE " + "{ " * 50 + "?s ?p ?o" + " }" * 50)
    assert ei.value.code == "too_complex"
    with pytest.raises(CanonError):  # 孤立サロゲート
        canonicalize('SELECT * WHERE { ?s ?p "\ud800" }')
