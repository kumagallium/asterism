# ruff: noqa: E501
"""テスト用の記録の札の補助。

**製品のコードはこのモジュールを import しない**（検査で固定: ``test_record_store.py``）。
低い関数を直に呼ぶテストが、札を渡すために使う。
"""

from __future__ import annotations

from typing import Any

from asterism import record_store as rs
from asterism import record_ticket as rt
from asterism import records as rec


def testing_ticket(*, person: bool = False, entry: str = rt.ENTRY_TEST) -> rt.RecordTicket:
    """ストアに触らない札（開く・閉じる処理を持たない）。置いた・外した事実は札に溜まるだけ。"""
    if person:
        return rt.RecordTicket(
            kind=rt.TICKET_PERSON, entry=entry, confirmer=("person", "local-user")
        )
    return rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=entry)


_PROV = "http://www.w3.org/ns/prov#"


class RecordBuilder:
    """実在の型どおりの記録（事実・提案・確かめ・置いた記録・見立て）を、決めた時刻・種類・内訳・
    時期の印で溜めて 1 回で書く（外側へ添える確かめの種類の検査と、規模の測定に使う）。
    製品の札（``record_store`` の ①③）が書く形をそのまま写す。"""

    def __init__(self, entry: str = "test") -> None:
        self.entry = entry
        self.parts: list[str] = []
        self._seen: set[str] = set()
        self._batches: dict[str, str] = {}

    def _once(self, key: str, text: str) -> None:
        if key not in self._seen:
            self._seen.add(key)
            self.parts.append(text)

    def agent(self, kind: str, name: str) -> str:
        iri, trip = rs._agent_iri(kind, name)
        self._once(iri, trip)
        return iri

    def fact(self, ref: rt.FactRef) -> str:
        iri = rs._iri(rec.RESOURCE_FACT, ref.id)
        self._once(iri, rs._fact_triples(ref))
        return iri

    def batch(self, key: str = "b1") -> str:
        if key not in self._batches:
            bid = rec.batch_id(self.entry, key)
            biri = rs._iri(rec.RESOURCE_BATCH, bid)
            s_iri = self.agent("person", "local-user")
            self._batches[key] = biri
            self.parts.append(
                f"<{biri}> <{rs._RDF_TYPE}> <{rec.rec(rec.CLASS_BATCH)}> ; "
                f"<{rec.rec('entry')}> {rs._lit(self.entry)} ; <{rec.rec('batchKey')}> {rs._lit(key)} ; "
                f"<{_PROV}startedAtTime> {rs._time_lit('2026-01-01T00:00:00Z')} ; "
                f"<{rec.rec('sender')}> <{s_iri}> ."
            )
        return self._batches[key]

    def proposal(
        self,
        ref: rt.FactRef,
        *,
        says: str = "relation",
        by: tuple[str, str] = ("unknown", "unknown"),
        presupposes: tuple[rt.FactRef, ...] = (),
        replaces: tuple[rt.FactRef, ...] = (),
        batch: str = "b1",
    ) -> str:
        """提案を書き、提案の ID を返す。"""
        biri = self.batch(batch)
        by_iri = self.agent(*by)
        bid = rec.batch_id(self.entry, batch)
        pid = rec.proposal_id(says, ref.id, rec.agent_id(by[0], by[1], False), bid)
        self.fact(ref)
        trip = (
            f"<{rs._iri(rec.RESOURCE_PROPOSAL, pid)}> <{rs._RDF_TYPE}> <{rec.rec(rec.CLASS_PROPOSAL)}> ; "
            f"<{rec.rec('says')}> {rs._lit(says)} ; "
            f"<{rec.rec('fact')}> <{rs._iri(rec.RESOURCE_FACT, ref.id)}> ; "
            f"<{rec.rec('by')}> <{by_iri}> ; <{rec.rec('batch')}> <{biri}>"
        )
        for f in presupposes:
            self.fact(f)
            trip += f" ; <{rec.rec('presupposes')}> <{rs._iri(rec.RESOURCE_FACT, f.id)}>"
        for f in replaces:
            self.fact(f)
            trip += f" ; <{rec.rec('replaces')}> <{rs._iri(rec.RESOURCE_FACT, f.id)}>"
        self.parts.append(trip + " .")
        return pid

    def confirmation(
        self,
        verb: str,
        *,
        proposal: str | None = None,
        fact: rt.FactRef | None = None,
        at: str = "2026-12-01T00:00:00Z",
        kind: str = rec.KIND_SEEN_BY_PERSON,
        basis: str = "",
        era: str = "",
        by: tuple[str, str] = ("person", "local-user"),
        state: str = rec.STATE_SETTLED,
        batch: str = "b1",
    ) -> None:
        """確かめを書く。相手は提案（``proposal``）か事実（``fact``）。"""
        biri = self.batch(batch)
        by_iri = self.agent(*by)
        if proposal is not None:
            target_id = proposal
            tgt = f"<{rec.rec('of')}> <{rs._iri(rec.RESOURCE_PROPOSAL, proposal)}>"
        else:
            assert fact is not None
            self.fact(fact)
            target_id = fact.id
            tgt = f"<{rec.rec('aboutFact')}> <{rs._iri(rec.RESOURCE_FACT, fact.id)}>"
        cid = rec.confirmation_id(verb, target_id, at)
        trip = (
            f"<{rs._iri(rec.RESOURCE_CONFIRMATION, cid)}> <{rs._RDF_TYPE}> <{rec.rec(rec.CLASS_CONFIRMATION)}> ; "
            f"<{rec.rec('verb')}> {rs._lit(verb)} ; {tgt} ; "
            f"<{rec.rec('kind')}> {rs._lit(kind)} ; <{rec.rec('by')}> <{by_iri}> ; "
            f"<{rec.rec('confirmedAt')}> {rs._time_lit(rec.normalize_time(at))} ; "
            f"<{_PROV}generatedAtTime> {rs._time_lit('2026-12-02T00:00:00Z')} ; "
            f"<{rec.rec('state')}> {rs._lit(state)}"
        )
        if era:
            trip += f" ; <{rec.rec('era')}> {rs._lit(era)}"
        if basis:
            trip += f" ; <{rec.rec('basis')}> {rs._lit(basis)}"
        trip += f" ; <{rec.rec('inBatch')}> <{biri}>"
        self.parts.append(trip + " .")

    def confirm(self, ref: rt.FactRef, **kw: Any) -> str:
        """提案を書いて確かめる（よくある形）。提案の ID を返す。"""
        pk = {k: kw.pop(k) for k in ("says", "presupposes", "replaces") if k in kw}
        pid = self.proposal(ref, by=kw.pop("proposer", ("unknown", "unknown")), **pk)
        self.confirmation(rec.VERB_CONFIRM, proposal=pid, **kw)
        return pid

    def placement(
        self,
        ref: rt.FactRef,
        outcome: str = rec.PLACED,
        at: str = "2026-11-30T00:00:00Z",
        origin: str = rec.ORIGIN_DECLARED,
    ) -> None:
        self.fact(ref)
        _, trip = rs._placement_triples(ref, outcome, at, by="observed", reason="", origin=origin)
        self.parts.append(trip)

    def reading(self, ref: rt.FactRef, origin: str) -> None:
        self.fact(ref)
        iri = rs._iri(rec.RESOURCE_READING, rec.reading_id(ref.id))
        self.parts.append(
            f"<{iri}> <{rs._RDF_TYPE}> <{rec.rec(rec.CLASS_ORIGIN_READING)}> ; "
            f"<{rec.rec('fact')}> <{rs._iri(rec.RESOURCE_FACT, ref.id)}> ; "
            f"<{rec.rec('origin')}> {rs._lit(origin)} ; <{rec.rec('reason')}> {rs._lit('t')} ; "
            f"<{_PROV}atTime> {rs._time_lit('2026-11-30T00:00:00Z')} ."
        )

    async def write(self, client: Any, chunk: int = 2000) -> None:
        for i in range(0, len(self.parts), chunk):
            body = " ".join(self.parts[i : i + chunk])
            await client.sparql_update(f"INSERT DATA {{ GRAPH <{rec.RECORDS_GRAPH}> {{ {body} }} }}")
        self.parts = []
