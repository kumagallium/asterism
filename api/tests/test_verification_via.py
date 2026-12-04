# ruff: noqa: E501
"""``/describe`` の確かめの文に、前提を求めた物（via）を出す事の検査（Step 6a-1）。

名前が引ければ「〈線〉の前提として」をリンクつきで足す・ハッシュや IRI は文に出さない・
名前が引けなければ今の文のまま。
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from asterism import crosswalk
from asterism import verification_graph as vg

from asterism_api import describe

XW = crosswalk.XW
HASH = "0123456789abcdef0123456789abcdef"
LINE = f"https://example.org/crosswalk/resource/alignment/{HASH}"
SALT, BREAD = "https://example.org/t/salt", "https://example.org/t/bread"
RDFS_LABEL = "http://www.w3.org/2000/01/rdf-schema#label"


def _u(v: str) -> dict[str, str]:
    return {"type": "uri", "value": v}


def _l(v: str, lang: str = "") -> dict[str, str]:
    d = {"type": "literal", "value": v}
    if lang:
        d["xml:lang"] = lang
    return d


class FakeClient:
    scoped = True  # 範囲は戸口が決める（describe_graphs を引かない）

    def __init__(self, labels: dict[str, list[dict[str, str]]], ends: bool = True, via: str = LINE) -> None:
        self.labels, self.ends, self.via = labels, ends, via

    async def sparql_select(self, q: str) -> dict[str, Any]:
        if "VALUES ?t" in q:
            rows = [{"t": _u(t), "l": lit} for t, ls in self.labels.items() for lit in ls if f"<{t}>" in q]
        elif "alignSource" in q:
            rows = [{"s": _u(SALT), "t": _u(BREAD)}] if self.ends else [{}]
        elif vg.AS_OF in q:
            rows = []
        else:
            rows = [
                {"p": _u(vg.KIND), "o": _u(vg.value_iri("asPrerequisite"))},
                {"p": _u(vg.VIA), "o": _u(self.via)},
            ]
        return {"results": {"bindings": rows}}


def _v(client: FakeClient) -> dict[str, Any]:
    v = asyncio.run(describe.fetch_verification(client, "https://example.org/t/term"))
    assert v is not None
    return v


def test_via_line_without_label_is_named_by_both_ends_and_linked() -> None:
    v = _v(FakeClient({SALT: [_l("塩の量", "ja")], BREAD: [_l("パンの膨らみ", "ja")]}))
    ja = describe.verification_sentence_html(v, "ja")
    assert ">塩の量 と パンの膨らみ の線</a>の前提として" in ja
    assert f'href="/describe?iri={LINE.replace(":", "%3A").replace("/", "%2F")}&amp;lang=ja"' in ja
    assert HASH not in re.sub(r"<a [^>]*>", "", ja)  # リンクの外（見える文）にハッシュは出ない
    assert HASH not in describe.verification_sentence(v, "ja")
    en = describe.verification_sentence_html(
        _v(FakeClient({SALT: [_l("Salt", "en")], BREAD: [_l("Bread rise", "en")]})), "en"
    )
    assert "as a prerequisite of <a " in en and ">line between Salt and Bread rise</a>" in en and "lang=en" in en


def test_via_line_with_own_label_uses_it() -> None:
    v = _v(FakeClient({LINE: [_l("塩と膨らみの線", "ja")]}, ends=False))
    assert ">塩と膨らみの線</a>の前提として" in describe.verification_sentence_html(v, "ja")


def test_via_that_is_not_a_line_uses_its_own_name() -> None:
    other = "https://example.org/t/other"
    v = _v(FakeClient({other: [_l("別の物", "ja")]}, ends=False, via=other))
    assert ">別の物</a>の前提として" in describe.verification_sentence_html(v, "ja")


def test_unnamed_via_is_not_shown() -> None:
    for client in (FakeClient({}), FakeClient({SALT: [_l("塩の量", "ja")]})):  # 全部／片方の端が引けない
        v = _v(client)
        assert describe.verification_sentence_html(v, "ja") == "前提として入った"
        assert describe.verification_sentence_html(v, "en") == "Entered as a prerequisite"
