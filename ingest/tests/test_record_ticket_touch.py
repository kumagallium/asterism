"""低い関数は、**最初の書き込みの前に** ``ticket.touch`` を呼ぶ（B-1）。

書いたあとの更新（版の読み・札への知らせ）が落ちても、置かれているかの写し（札を閉じるときの
差の拾い）が、書いた物を置いた記録に写せること。2 つの落とし方で、関数ごとに確かめる。

* ``later-updates``: 最初の書き込みのあとの更新（記録のグラフ以外）を全部落とす
* ``note``: 書いたあと、札への知らせ（``note_placed``・``note_removed``）の前に落ちる

どちらも、札を閉じたあとの検査の X1（ストアと置いた記録の食い違い）が 0 であること。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from asterism import crosswalk_runtime as cw
from asterism import record_store as rs
from asterism import record_ticket as rt
from asterism import records as rec
from asterism import relation_store, substrate
from asterism import shared_vocab as sv

pyoxigraph = pytest.importorskip("pyoxigraph")

AT = "2026-11-30T00:00:00+00:00"
A = "https://example.org/a"
B = "https://example.org/b"
C = "https://example.org/c"
REL = "equivalentClass"
KEY = substrate.canonical_graph_iri("ds1")
STAGED = KEY + "/v1"


class _Probe:
    """pyoxigraph を包み、最初の書き込みのあとの更新だけを落とせるクライアント。"""

    def __init__(self) -> None:
        self.store = pyoxigraph.Store()
        self.written = False  # 記録のグラフ以外へ書いた
        self.drop_later = False  # 真なら、最初の書き込みのあとの記録以外の更新を落とす

    async def sparql_update(self, update: str) -> None:
        if rec.RECORDS_GRAPH not in update:
            if self.drop_later and self.written:
                raise RuntimeError("update after the first write was lost")
            self.written = True
        self.store.update(update)

    async def sparql_select(self, query: str) -> dict:
        result = self.store.query(query, use_default_graph_as_union=True)
        if isinstance(result, bool):
            return {"boolean": result}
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

    async def sparql_ask(self, query: str) -> bool:
        return bool((await self.sparql_select(query)).get("boolean"))


Call = Callable[[Any, Path, rt.RecordTicket], Awaitable[Any]]


@dataclass
class Case:
    setup: Call
    op: Call
    needs_write: bool = True


async def _nothing(c: Any, root: Path, t: rt.RecordTicket) -> None:
    return None


async def _line(c: Any, root: Path, t: rt.RecordTicket) -> None:
    await cw.assert_alignment(c, A, B, REL, at=AT, ticket=t)


async def _mint(c: Any, root: Path, t: rt.RecordTicket) -> None:
    await sv.mint_term(
        c, root, slug="x1", kind="class", label="あ", cqs=[], at=AT, theme_id="th", ticket=t
    )


async def _promote(c: Any, root: Path, t: rt.RecordTicket) -> None:
    await substrate.promote_to_canonical(c, KEY, STAGED, ticket=t)


async def _promote_retract(c: Any, root: Path, t: rt.RecordTicket) -> None:
    await _promote(c, root, t)
    await substrate.retract_canonical(c, KEY, invalidated_at=AT, ticket=t)


_SPEC = {"label": {"ja": "支える"}, "definition": {"ja": "A が B を支える"}}
_RELATION: dict[str, str] = {}


async def _add_rel(c: Any, root: Path, t: rt.RecordTicket) -> None:
    rel = await relation_store.add_relation(c, dict(_SPEC), at=AT, ticket=t)
    _RELATION["name"] = rel.name


CASES: dict[str, Case] = {
    "assert_alignment": Case(_nothing, _line),
    "add_evidence": Case(
        _line, lambda c, r, t: cw.add_evidence(c, A, B, REL, [C], ticket=t)
    ),
    "remove_alignment": Case(_line, lambda c, r, t: cw.remove_alignment(c, A, B, REL, ticket=t)),
    "move_provenance": Case(
        _line, lambda c, r, t: cw.move_provenance(c, A, B, REL, batch="b", ticket=t)
    ),
    "remove_evidence": Case(
        _line, lambda c, r, t: cw.remove_evidence(c, A, B, REL, [C], ticket=t), needs_write=False
    ),
    "drop_evidence_in_graphs": Case(
        _line, lambda c, r, t: cw.drop_evidence_in_graphs(c, [], ticket=t), needs_write=False
    ),
    "mint_term": Case(_nothing, _mint),
    "remove_term": Case(_mint, lambda c, r, t: sv.remove_term(c, r, "x1", ticket=t)),
    "set_term_role": Case(
        _mint, lambda c, r, t: sv.set_term_role(c, "x1", "material", at=AT, ticket=t)
    ),
    "promote_to_canonical": Case(_nothing, _promote),
    "mark_graph_promoted": Case(
        _nothing, lambda c, r, t: substrate.mark_graph_promoted(c, KEY, ticket=t)
    ),
    "retract_canonical": Case(
        _promote,
        lambda c, r, t: substrate.retract_canonical(c, KEY, invalidated_at=AT, ticket=t),
    ),
    "reinstate_canonical": Case(
        _promote_retract, lambda c, r, t: substrate.reinstate_canonical(c, KEY, ticket=t)
    ),
    "tombstone_deleted": Case(
        _promote, lambda c, r, t: substrate.tombstone_deleted(c, KEY, deleted_at=AT, ticket=t)
    ),
    "add_relation": Case(_nothing, _add_rel),
    "update_relation": Case(
        _add_rel,
        lambda c, r, t: relation_store.update_relation(
            c, _RELATION["name"], label={"ja": "支えている"}, ticket=t
        ),
    ),
    "retire_relation": Case(
        _add_rel,
        lambda c, r, t: relation_store.retire_relation(c, _RELATION["name"], at=AT, ticket=t),
    ),
    "delete_relation": Case(
        _add_rel, lambda c, r, t: relation_store.delete_relation(c, _RELATION["name"], ticket=t)
    ),
    "seed_builtin": Case(
        _nothing, lambda c, r, t: relation_store.seed_builtin(c, at=AT, ticket=t)
    ),
}

LOW_FUNCTION_NAMES = [
    "assert_alignment", "add_evidence", "remove_alignment", "move_provenance",
    "remove_evidence", "drop_evidence_in_graphs", "mint_term", "remove_term",
    "set_term_role", "promote_to_canonical", "mark_graph_promoted", "retract_canonical",
    "reinstate_canonical", "tombstone_deleted", "add_relation", "update_relation",
    "retire_relation", "delete_relation", "seed_builtin",
]  # fmt: skip


def test_the_cases_cover_the_nineteen_low_functions() -> None:
    assert sorted(CASES) == sorted(LOW_FUNCTION_NAMES)


@pytest.mark.parametrize("mode", ["later-updates", "note"])
@pytest.mark.parametrize("name", LOW_FUNCTION_NAMES)
async def test_a_failure_after_the_first_write_leaves_no_mismatch(
    name: str, mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = CASES[name]
    c = _Probe()
    await rs.first_copy(c)
    async with rs.machine_ticket(c, "setup") as t:
        await case.setup(c, tmp_path, t)
    assert (await rs.check(c))["mismatches"]["X1"]["count"] == 0
    c.written = False
    if mode == "later-updates":
        c.drop_later = True
    else:

        def _boom(self: Any, *a: Any, **k: Any) -> None:
            raise RuntimeError("the note never arrived")

        monkeypatch.setattr(rt.RecordTicket, "note_placed", _boom)
        monkeypatch.setattr(rt.RecordTicket, "note_removed", _boom)
    try:
        async with rs.person_ticket(c, "op") as t:
            await case.op(c, tmp_path, t)
    except Exception:
        pass  # 操作は失敗してよい。写しが差を拾えることだけを見る
    c.drop_later = False
    if case.needs_write:
        assert c.written  # 作り物が効いている（何も書かずに通っていない）
    x1 = (await rs.check(c))["mismatches"]["X1"]
    assert x1["count"] == 0, x1
