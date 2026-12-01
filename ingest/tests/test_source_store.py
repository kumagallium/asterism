"""取り込み元の目録のストア側（S0・``source_store``）。"""

from __future__ import annotations

from typing import Any

import pyoxigraph
import pytest

from asterism import operation_catalog, operation_store, relation_catalog, relation_store, substrate
from asterism import source_store as ss
from asterism.records_testing import testing_ticket as _testing_ticket

AT = "2026-11-30T00:00:00+00:00"


class _Store:
    def __init__(self) -> None:
        self.store = pyoxigraph.Store()
        self.updates = 0

    async def sparql_update(self, update: str) -> None:
        self.updates += 1
        self.store.update(update)

    async def sparql_select(self, query: str) -> dict:
        result = self.store.query(query, use_default_graph_as_union=True)
        names = [v.value for v in result.variables]
        bindings = []
        for solution in result:
            row: dict[str, Any] = {}
            for name in names:
                term = solution[name]
                if term is None:
                    continue
                kind = "uri" if isinstance(term, pyoxigraph.NamedNode) else "literal"
                row[name] = {"type": kind, "value": term.value}
            bindings.append(row)
        return {"results": {"bindings": bindings}}


class _Broken:
    async def sparql_select(self, query: str) -> dict:
        raise RuntimeError("store down")


def _row(name: str, **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "name": name,
        "enabled": True,
        "transport": "stdio",
        "is_home": False,
        "reading": "copy",
        "roles": [
            {"role": "list", "tool": "list_media", "operation": "source_list"},
            {"role": "get", "tool": "get_media_file", "operation": "source_get"},
        ],
        "gives": ["file"],
        "takes": [],
    }
    row.update(over)
    return row


async def test_replace_then_read_round_trips() -> None:
    client = _Store()
    rows = [
        _row("graphium", is_home=True, takes=["table_original"]),
        _row("my.db-2", roles=[], gives=[]),
    ]
    assert await ss.replace(client, rows, at=AT) is True
    assert await ss.read_catalog(client) == rows


async def test_replace_is_idempotent_and_removes_gone_rows() -> None:
    client = _Store()
    rows = [_row("a"), _row("b")]
    await ss.replace(client, rows, at=AT)
    writes = client.updates
    assert await ss.replace(client, rows, at=AT) is False and client.updates == writes
    assert await ss.replace(client, rows[1:], at=AT) is True
    assert [r["name"] for r in await ss.read_catalog(client)] == ["b"]
    assert await ss.replace(client, [], at=AT) is True
    assert await ss.read_catalog(client) == []
    # 何も残さない（子の節も）
    left = await client.sparql_select(
        f"SELECT ?s WHERE {{ GRAPH <{ss.CATALOG_GRAPH}> {{ ?s ?p ?o }} }}"
    )
    assert left["results"]["bindings"] == []


@pytest.mark.parametrize("field", ["command", "args", "env", "cwd", "url", "description"])
async def test_unknown_fields_are_refused_and_nothing_is_written(field: str) -> None:
    client = _Store()
    await ss.replace(client, [_row("keep")], at=AT)
    with pytest.raises(ValueError):
        await ss.replace(client, [_row("bad", **{field: "/usr/bin/secret --flag"})], at=AT)
    assert [r["name"] for r in await ss.read_catalog(client)] == ["keep"]


def test_role_entries_may_only_carry_the_three_fields() -> None:
    role = {"role": "list", "tool": "t", "operation": "source_list", "command": "c"}
    bad = _row("x", roles=[role])
    with pytest.raises(ValueError):
        ss.catalog_triples([bad])
    with pytest.raises(ValueError):
        ss.catalog_triples([_row("x"), _row("x")])
    with pytest.raises(ValueError):
        ss.catalog_triples([_row("bad name")])


def test_source_iris_do_not_collide() -> None:
    names = ["a.b", "a-b", "a_b", "a_2eb", "A.b", "ab"]
    assert len({ss.source_iri(n) for n in names}) == len(names)
    assert all("-" not in str(ss.source_iri(n)).split("#")[1] for n in names)


async def test_the_three_catalogs_do_not_mix() -> None:
    client = _Store()
    await relation_store.seed_builtin(client, at=AT, ticket=_testing_ticket())
    await operation_store.seed_builtin(client, at=AT)
    await ss.replace(client, [_row("graphium")], at=AT)
    assert await relation_store.read_catalog(client) == relation_catalog.catalog_to_json()
    assert await operation_store.read_catalog(client) == operation_catalog.catalog_to_json()
    await relation_store.seed_builtin(client, at=AT, ticket=_testing_ticket())
    await operation_store.seed_builtin(client, at=AT)
    assert [r["name"] for r in await ss.read_catalog(client)] == ["graphium"]
    await ss.replace(client, [], at=AT)
    assert await operation_store.read_catalog(client) == operation_catalog.catalog_to_json()
    graphs = {
        substrate.RELATION_CATALOG_GRAPH,
        substrate.OPERATION_CATALOG_GRAPH,
        substrate.SOURCE_CATALOG_GRAPH,
    }
    assert len(graphs) == 3


async def test_listing() -> None:
    client = _Store()
    assert await ss.listing(client) == {"sources": [], "count": 0}
    assert await ss.listing(None) == {"sources": [], "count": 0}
    assert await ss.listing(_Broken()) == {"sources": [], "count": 0}
    await ss.replace(client, [_row("graphium")], at=AT)
    out = await ss.listing(client)
    assert out["count"] == 1 and out["sources"][0]["roles"][0]["operation"] == "source_list"


def test_the_operations_named_by_roles_exist() -> None:
    assert set(operation_catalog.roles().values()) >= {"source_list", "source_get"}


@pytest.mark.parametrize(
    "over",
    [
        {"transport": "/usr/bin/node /x/server.js"},
        {"reading": "http://host:9/mcp"},
        {"gives": ["/home/me/vault"]},
        {"takes": ["--flag"]},
        {"enabled": "yes"},
        {"roles": [{"role": "list", "tool": "/usr/bin/x --run", "operation": "source_list"}]},
        {"roles": [{"role": "list", "tool": "http://h/x", "operation": "source_list"}]},
        {"roles": [{"role": "run", "tool": "t", "operation": "source_list"}]},
        {"roles": [{"role": "list", "tool": "t", "operation": "rm -rf"}]},
        {"roles": [{"role": "list", "tool": "t"}]},
    ],
)
def test_values_that_are_not_names_are_refused(over: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        ss.catalog_triples([_row("x", **over)])


def test_a_row_must_carry_every_field() -> None:
    row = _row("x")
    del row["takes"]
    with pytest.raises(ValueError):
        ss.catalog_triples([row])
