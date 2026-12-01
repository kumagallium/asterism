# ruff: noqa: E501
"""外側の戸口の「台本つきの代役」（api のテスト用）。

外側の Oxigraph を起こさずに、戸口越しの口（``/describe``・``/api/sparql``・アプリ内 ``/mcp``）を
確かめる。戸口は本物（問いの読み手・範囲の足し方）で、その先の「外側の Oxigraph」だけを、台本の
``handler``（``httpx.MockTransport``）に差し替える。

* 戸口が最初に流す「外側の姿を読む問い」（出来た印・旗・グラフ名）には、``live``／``ontology`` から作った
  姿で答える（出来た印つき）。
* ``GRAPH ?g {}`` の名前の列挙は、``STRSTARTS`` の絞りも見て答える。
* それ以外の問い（範囲の ``FROM``／``FROM NAMED`` が足されたあと）は ``handler`` へ渡す。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable

import httpx
from asterism.store_role import STORE_ROLE_GRAPH

from asterism_api.outer_door import DoorSettings, OuterDoor


def _select_json(rows: list[dict[str, dict[str, str]]]) -> httpx.Response:
    return httpx.Response(
        200,
        json={"head": {"vars": []}, "results": {"bindings": rows}},
        headers={"Content-Type": "application/sparql-results+json"},
    )


def _uri(v: str) -> dict[str, str]:
    return {"type": "uri", "value": v}


def scripted_door(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    live: Iterable[str] = (),
    ontology: Iterable[str] = (),
    extra_graphs: Iterable[str] = (),
    built: bool = True,
) -> OuterDoor:
    """``live``＝旗が指す版（``…/canonical/{id}/v{n}``）・``ontology``＝その ID の ontology graph。"""
    live = list(live)
    names = [*live, *ontology, *extra_graphs]

    def view_rows() -> list[dict[str, dict[str, str]]]:
        rows: list[dict[str, dict[str, str]]] = [
            {"k": {"type": "literal", "value": "r"}, "a": {"type": "literal", "value": "outer"}}
        ]
        if built:
            rows.append(
                {"k": {"type": "literal", "value": "b"}, "a": {"type": "literal", "value": "t"}}
            )
        for g in names:
            rows.append({"k": {"type": "literal", "value": "g"}, "a": _uri(g)})
        for g in live:
            key = re.sub(r"/v\d+$", "", g)
            rows.append(
                {"k": {"type": "literal", "value": "c"}, "a": _uri(key), "b": _uri(g)}
            )
        return rows

    def wrapped(request: httpx.Request) -> httpx.Response:
        q = request.content.decode()
        if "SELECT ?k ?a ?b" in q:
            assert STORE_ROLE_GRAPH in q
            return _select_json(view_rows())
        if "GRAPH ?g {}" in q and "?k" not in q:
            m = re.search(r'STRSTARTS\(STR\(\?g\), "([^"]+)"\)', q)
            prefix = m.group(1) if m else ""
            scope = set(re.findall(r"FROM NAMED <([^>]+)>", q)) or set(names)
            return _select_json([{"g": _uri(g)} for g in sorted(scope) if g.startswith(prefix)])
        return handler(request)

    client = httpx.AsyncClient(base_url="http://outer-stub", transport=httpx.MockTransport(wrapped))
    return OuterDoor(DoorSettings(outer_url="http://outer-stub"), client=client)
