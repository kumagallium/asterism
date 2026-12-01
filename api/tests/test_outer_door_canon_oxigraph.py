# ruff: noqa: E501, RUF001
"""正準形の文を、自前の字句分けと本物の Oxigraph が同じに読む（実行の確認）。

* コードの所の語（``SERVICE`` など）は実行される・文字列の中・コメントの中の物は実行されない
* 元の問いと正準形の問いは、Oxigraph で同じ答え（文字列の中身は変わらない）
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from asterism.sparql_canon import canonicalize

from tests.outer_real import Proc, oxigraph_binary

EX = "https://example.test/"


@pytest.fixture(scope="module")
def y(tmp_path_factory: pytest.TempPathFactory) -> Proc:
    if oxigraph_binary() is None:
        pytest.skip("no oxigraph binary")
    p = Proc(tmp_path_factory.mktemp("canon-y") / "y")
    p.update(
        f'INSERT DATA {{ <{EX}a> <{EX}name> "plain" . <{EX}b> <{EX}name> "日本" . <{EX}c> <{EX}name> "q\\"uo\'te" . '
        f'<{EX}d> <{EX}name> "SERVICE <http://127.0.0.1:9/q> {{ }}" . <{EX}e> <{EX}name> "# not a comment" . '
        f'<{EX}f> <{EX}name> "FROM <http://x>" . <{EX}g> <{EX}name> "multi\\nline" . <{EX}h> <{EX}name> "é" }}'
    )
    yield p
    p.stop()


def ask(y: Proc, q: str) -> list[str]:
    r = httpx.post(y.url + "/query", content=q.encode(), headers={"Content-Type": "application/sparql-query", "Accept": "application/sparql-results+json"}, timeout=30)
    assert r.status_code == 200, (q, r.text[:200])
    return sorted(b["s"]["value"].rsplit("/", 1)[1] for b in r.json()["results"]["bindings"])


CASES = {
    "string-with-service": f'SELECT ?s WHERE {{ ?s <{EX}name> ?n FILTER(?n = "SERVICE <http://127.0.0.1:9/q> {{ }}") }}',
    "string-with-from": f"SELECT ?s WHERE {{ ?s <{EX}name> ?n FILTER(?n = 'FROM <http://x>') }}",
    "string-with-hash": f'SELECT ?s WHERE {{ ?s <{EX}name> ?n FILTER(?n = "# not a comment") }}',
    "string-with-quote": f"SELECT ?s WHERE {{ ?s <{EX}name> ?n FILTER(?n = 'q\"uo\\'te') }}",
    "string-triple": f'SELECT ?s WHERE {{ ?s <{EX}name> ?n FILTER(?n = """multi\nline""") }}',
    "string-esc-u": f'SELECT ?s WHERE {{ ?s <{EX}name> ?n FILTER(?n = "\\u65E5\\u672C") }}',
    "string-non-ascii": f'SELECT ?s WHERE {{ ?s <{EX}name> ?n FILTER(?n = "日本") }}',
    "string-é": f'SELECT ?s WHERE {{ ?s <{EX}name> ?n FILTER(?n = "é") }}',
    "comment-with-quote": f"SELECT ?s # it's \"x\"\nWHERE {{ ?s <{EX}name> ?n FILTER(?n = 'plain') }}",
    "comment-with-from": f"SELECT ?s # FROM <http://nowhere>\nWHERE {{ ?s <{EX}name> 'plain' }}",
    "comment-trailing": f"SELECT ?s WHERE {{ ?s <{EX}name> 'plain' }} # SERVICE <http://x> {{}}",
    "lt-operator": f"SELECT ?s WHERE {{ ?s <{EX}name> ?n FILTER(STRLEN(?n)<4 && STRLEN(?n)>1) }}",
    "lang-and-datatype": f'SELECT ?s WHERE {{ ?s <{EX}name> ?n FILTER(?n = "plain"^^<http://www.w3.org/2001/XMLSchema#string>) }}',
    "crlf": f"SELECT ?s\r\nWHERE {{ ?s <{EX}name> 'plain' }}\r\n",
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_the_canonical_form_answers_like_the_original(y: Proc, name: str) -> None:
    q = CASES[name]
    original = ask(y, q.replace("\r\n", "\n") if name == "crlf" else q)
    canonical = canonicalize(q).text
    assert "\r" not in canonical
    assert ask(y, canonical) == original
    assert original  # どの問いも、何かに当たる（空振りで一致させていない）


def test_code_words_run_and_string_words_do_not(y: Proc) -> None:
    """コードの所の ``SERVICE`` は実行され、文字列・コメントの中の物は実行されない（Oxigraph の読みと合う）。"""
    live = f"SELECT ?s WHERE {{ SERVICE <{y.url}/query> {{ SELECT ?s WHERE {{ ?s <{EX}name> 'plain' }} }} }}"
    assert ask(y, canonicalize(live).text) == ["a"]  # コードの SERVICE は実行される
    in_string = f'SELECT ?s WHERE {{ ?s <{EX}name> ?n FILTER(?n = "SERVICE <{y.url}/query> {{ }}") }}'
    assert ask(y, canonicalize(in_string).text) == []  # 文字列の中は実行されない（値の比較になる）
    in_comment = f"SELECT ?s WHERE {{ ?s <{EX}name> 'plain' }} # SERVICE <{y.url}/query> {{ ?s ?p ?o }}\n"
    assert ask(y, canonicalize(in_comment).text) == ["a"]
    # 隠した形（\r のコメント・文字列の外の \u）は、正準形にする前に断られる
    for hidden in (f"SELECT ?s # x\r SERVICE <{y.url}/query> {{ ?s ?p ?o }} \n WHERE {{ ?s ?p ?o }}", 'SELECT ?s WHERE { \\u0053ERVICE <http://x> { } }'):
        with pytest.raises(Exception, match=r"."):
            canonicalize(hidden)


