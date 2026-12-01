"""記録を書く土台 — 各入口を通したあと、置いた記録の集合がストアの集合と一致する（X1 が 0）こと、
引く口の形・鍵、起動時の順、内部の呼びが札を運ぶこと。

ストアは本物の ``pyoxigraph.Store``（``test_upper_questions`` と同じ差し替え口）。確かめの記録は、
この段では入口が書かないので、確かめの軸は空のまま（置かれているかの軸だけが動く）。
"""

# ruff: noqa: RUF001
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from asterism import record_store, records, shared_vocab, substrate
from asterism import record_ticket as rt
from fastapi.testclient import TestClient

from asterism_api import record_tickets
from tests.test_crosswalk_api import _AUTH
from tests.test_sky_suggestions_api import _mint as _mint_labeled
from tests.test_upper_questions import EX, SV, _app, _dataset, _mint, _stage

pytest.importorskip("pyoxigraph")

XW_A = "https://example.org/onto#A"
XW_B = "https://example.org/onto#B"


def _check(client: TestClient) -> dict[str, Any]:
    r = client.get("/api/records/check")
    assert r.status_code == 200, r.text
    return r.json()


def _x1(client: TestClient) -> int:
    return _check(client)["mismatches"]["X1"]["count"]


def _placements(client: TestClient, **params: Any) -> list[dict]:
    r = client.get("/api/records/placements", params={"limit": 1000, **params})
    assert r.status_code == 200, r.text
    return r.json()["rows"]


def _last(client: TestClient, kind: str) -> dict[str, dict]:
    """事実ごとの最新の置いた記録（新しい順の先頭）。"""
    out: dict[str, dict] = {}
    for row in _placements(client, kind=kind):
        out.setdefault(row["fact"]["id"], row)
    return out


# ---------------------------------------------------------------------------
# 起動時・引く口


def test_the_routes_need_the_key(tmp_path: Path) -> None:
    app, _ = _app(tmp_path)
    with TestClient(app) as client:
        for path in (
            "/api/records",
            "/api/records/placements",
            "/api/records/check",
            "/api/records/facts/abc",
        ):
            assert client.get(path).status_code == 401, path
    with TestClient(app, headers=_AUTH) as client:
        assert client.get("/api/records").status_code == 200


def test_startup_copies_once_in_order_and_everything_matches(tmp_path: Path) -> None:
    app, store = _app(tmp_path)
    with TestClient(app, headers=_AUTH) as client:
        report = _check(client)
        assert report["ok_so_far"] is True and report["mismatches"]["X1"]["count"] == 0
        # X3（台帳・話・論文）・R1・R3 が全部入った: 全体の合否を言う
        assert report["ok"] is True and report["implemented_all"] is True
        rows = _placements(client, kind=records.FACT_CATALOG_ITEM)
        # 最初の写しは空のストアに対して先に走り、種まきは「同梱の見本」として置いた記録になる
        assert rows and {r["origin"] for r in rows} == {records.ORIGIN_BUILT_IN}
        assert {r["by"].split(":")[1] for r in rows} == {rt.ENTRY_SEED}
    n = len(store)
    with TestClient(app, headers=_AUTH) as client:  # 2 回目の起動は何も足さない
        assert _x1(client) == 0
    assert len(store) == n


def test_first_copy_marks_what_was_already_there_as_pre_model(tmp_path: Path) -> None:
    dsid = _dataset(tmp_path)
    app, store = _app(tmp_path)
    _stage(tmp_path, store, dsid)
    # 記録の無い時代から在る公開済みの版と線（札を通さずに置く）
    import asyncio

    from asterism.records_testing import testing_ticket

    from asterism_api.main import crosswalk_runtime  # noqa: F401  （同じモジュールを使う）
    from tests.test_upper_questions import _OxClient

    c = _OxClient(store)
    key = substrate.canonical_graph_iri(dsid)
    asyncio.run(
        substrate.promote_to_canonical(
            c, key, substrate.versioned_graph_iri(dsid, 1), ticket=testing_ticket()
        )
    )
    with TestClient(app, headers=_AUTH) as client:
        designs = _placements(client, kind=records.FACT_DESIGN)
        assert [r["origin"] for r in designs] == [records.ORIGIN_PRE_MODEL]
        assert _x1(client) == 0


# ---------------------------------------------------------------------------
# 各入口を通したあと、置いた記録の集合 ＝ ストアの集合


def test_manual_line_vocab_and_relations_paths(tmp_path: Path) -> None:
    app, _ = _app(tmp_path)
    with TestClient(app, headers=_AUTH) as client:
        # つながりを人が作る・消す（入口 manual-line）
        body = {"source": XW_A, "target": XW_B, "relation": "equivalentClass"}
        assert client.post("/api/crosswalk/align", json=body).status_code == 200
        lines = _last(client, records.FACT_LINE)
        assert [r["outcome"] for r in lines.values()] == ["placed"]
        assert next(iter(lines.values()))["by"].startswith("person:manual-line:")
        assert _x1(client) == 0
        assert client.post("/api/crosswalk/align", json={**body, "remove": True}).status_code == 200
        assert [r["outcome"] for r in _last(client, records.FACT_LINE).values()] == ["removed"]
        assert _x1(client) == 0

        # 用語を人が作る・役割の札・消す（入口 vocab）
        _mint(client, "specimen")
        terms = _last(client, records.FACT_TERM)
        assert [r["outcome"] for r in terms.values()] == ["placed"]
        assert next(iter(terms.values()))["by"].startswith("person:vocab:")
        r = client.put("/api/vocab/terms/specimen/role", json={"role": "material"})
        assert r.status_code in (200, 422)  # 役割の値は目録の物。どちらでも集合は変わらない
        assert _x1(client) == 0
        assert client.delete("/api/vocab/shared/specimen").status_code == 204
        assert [r["outcome"] for r in _last(client, records.FACT_TERM).values()] == ["removed"]
        assert _x1(client) == 0

        # 関係の目録を人が足す・直す・やめる・消す（入口 relation-catalog）
        added = client.post(
            "/api/relations",
            json={"label": {"ja": "支える"}, "definition": {"ja": "A が B を支える"}},
        )
        assert added.status_code == 201, added.text
        name = added.json()["relation"]["name"]
        assert (
            client.patch(f"/api/relations/{name}", json={"label": {"ja": "支持"}}).status_code
            == 200
        )
        assert client.post(f"/api/relations/{name}/retire").status_code == 200
        assert _x1(client) == 0
        assert client.delete(f"/api/relations/{name}").status_code == 200
        items = _last(client, records.FACT_CATALOG_ITEM)
        assert [r for r in items.values() if r["outcome"] == "removed"]
        assert _x1(client) == 0


def test_publish_retract_reinstate_delete_move_the_version_fact(tmp_path: Path) -> None:
    dsid = _dataset(tmp_path)
    app, store = _app(tmp_path)
    _stage(tmp_path, store, dsid)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(f"/api/datasets/{dsid}/promote")
        assert r.status_code == 200, r.text
        designs = _last(client, records.FACT_DESIGN)
        (placed,) = designs.values()
        assert placed["outcome"] == "placed" and placed["by"].startswith("person:table:")
        assert _x1(client) == 0
        # 新しい版を公開 → 前の版は外れる
        _stage(tmp_path, store, dsid, seq=2)
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        outcomes = sorted(r["outcome"] for r in _last(client, records.FACT_DESIGN).values())
        assert outcomes == ["placed", "removed"]
        assert _x1(client) == 0
        assert client.post(f"/api/datasets/{dsid}/retract").status_code == 200
        assert {r["outcome"] for r in _last(client, records.FACT_DESIGN).values()} == {"removed"}
        assert _x1(client) == 0
        assert client.post(f"/api/datasets/{dsid}/reinstate").status_code == 200
        assert sorted(r["outcome"] for r in _last(client, records.FACT_DESIGN).values()) == [
            "placed",
            "removed",
        ]
        assert _x1(client) == 0
        assert client.delete(f"/api/datasets/{dsid}", params={"force": "true"}).status_code == 200
        assert {r["outcome"] for r in _last(client, records.FACT_DESIGN).values()} == {"removed"}
        assert _x1(client) == 0
        # 線のグラフ・ハブの旗は版の事実ではない
        for row in _placements(client, kind=records.FACT_DESIGN):
            assert "crosswalk" not in "".join(row["fact"]["parts"])


def test_the_line_a_publish_applies_is_a_machine_side_effect_of_the_person_ticket(
    tmp_path: Path,
) -> None:
    dsid = _dataset(tmp_path)
    app, store = _app(tmp_path)
    _stage(tmp_path, store, dsid)
    line = {"subject": EX + "Sample", "term": SV + "specimen", "relation": "subClassOf"}
    with TestClient(app, headers=_AUTH) as client:
        _mint(client, "specimen")
        assert client.put(f"/api/datasets/{dsid}/upper", json={"upper": [line]}).status_code == 200
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        (row,) = _last(client, records.FACT_LINE).values()
        assert row["outcome"] == "placed"
        assert row["origin"] == records.ORIGIN_MACHINE_ADDED  # 公開の副作用の当てはめ
        assert row["by"].startswith("person:table:")  # 同じ札（公開の札）の中
        assert _x1(client) == 0


def test_suggested_lines_confirm_is_a_person_ticket(tmp_path: Path) -> None:
    dsid = _dataset(tmp_path)
    app, store = _app(tmp_path)
    _stage(tmp_path, store, dsid)
    with TestClient(app, headers=_AUTH) as client:
        _mint_labeled(client, "specimen", "試料", "class")
        assert client.post(f"/api/datasets/{dsid}/promote").status_code == 200
        got = client.get("/api/sky/suggestions").json()["suggestions"]
        assert got
        item = {k: got[0][k] for k in ("subject", "term", "relation")}
        r = client.post("/api/sky/suggestions/apply", json={"items": [item]})
        assert r.status_code == 200 and r.json()["applied"] == 1
        (row,) = _last(client, records.FACT_LINE).values()
        assert row["by"].startswith("person:suggested-lines:")
        assert _x1(client) == 0


def test_startup_flag_rebuild_is_a_machine_ticket(tmp_path: Path) -> None:
    """レジストリでは公開済みなのにストアに旗が無い（古い入れ方）→ 起動の旗の立て直しが置く。"""
    from asterism_api import registry

    dsid = _dataset(tmp_path)
    app, store = _app(tmp_path)
    graph = _stage(tmp_path, store, dsid)
    registry.mark_promoted(
        tmp_path / "registry",
        dsid,
        triples_promoted=3,
        alignment={},
        promoted_at="2026-11-30T00:00:00+00:00",
        canonical_graph=substrate.canonical_graph_iri(dsid),
        live_graph=graph,
    )
    with TestClient(app, headers=_AUTH) as client:
        (row,) = _last(client, records.FACT_DESIGN).values()
        assert row["outcome"] == "placed"
        assert row["by"].startswith("machine:startup:")
        assert row["origin"] == records.ORIGIN_MACHINE_ADDED
        assert _x1(client) == 0


def test_a_chat_confirm_and_its_revert_are_copied_with_one_person_ticket(tmp_path: Path) -> None:
    """話の ✓（入口 chat）で置かれた線・用語が写り、戻すと外れる。巻き戻しも同じ札のまま。"""
    from tests.test_chat_api import ASK, CONCEPT_A, CONCEPT_B, REL_AB, _client, _new, _ops, _say
    from tests.test_themes_api import Q_LOWER

    client, _ds = _client(tmp_path)
    with client:
        sid = _new(client)
        _say(client, sid, Q_LOWER)
        _ops(client, sid, [CONCEPT_A, CONCEPT_B, REL_AB, ASK])
        t = _say(client, sid, "格子熱伝導率を下げる要素は？")["turn"]
        r = client.post(f"/api/chat/sessions/{sid}/turns/{t['id']}/confirm", json={})
        assert r.status_code == 200 and r.json()["commit"] is not None, r.text
        lines = _last(client, records.FACT_LINE)
        terms = _last(client, records.FACT_TERM)
        assert lines and terms
        assert {x["outcome"] for x in [*lines.values(), *terms.values()]} == {"placed"}
        assert {x["by"].split(":")[:2][1] for x in [*lines.values(), *terms.values()]} == {"chat"}
        assert len({x["by"] for x in [*lines.values(), *terms.values()]}) == 1  # 札は 1 つ
        assert _x1(client) == 0
        r = client.post(f"/api/chat/sessions/{sid}/turns/t1/revert")
        assert r.status_code == 200, r.text
        assert {x["outcome"] for x in _last(client, records.FACT_LINE).values()} == {"removed"}
        assert _x1(client) == 0


# ---------------------------------------------------------------------------
# 内部の呼びが札を運ぶ・新しい札を開かない（(vi)）


def test_a_carried_ticket_is_used_by_the_route_and_a_forged_one_is_not(tmp_path: Path) -> None:
    dsid = _dataset(tmp_path)
    app, store = _app(tmp_path)
    _stage(tmp_path, store, dsid)
    with TestClient(app, headers=_AUTH) as client:
        # 外から来た要求が、札の ID だけを書いても（合言葉が無い）新しい人の札が開く
        ticket = rt.RecordTicket(kind=rt.TICKET_MACHINE, entry="knowledge")
        rt.register_open(ticket)
        try:
            forged = {rt.TICKET_HEADER: f"guess.{ticket.id}"}
            assert client.post(f"/api/datasets/{dsid}/promote", headers=forged).status_code == 200
            (row,) = _last(client, records.FACT_DESIGN).values()
            assert row["by"].startswith("person:table:")  # 機械の札には乗らない
            assert not ticket.placed and not ticket.closed
            # 合言葉が合う（プロセスの中の呼び）と、その札に乗る
            _stage(tmp_path, store, dsid, seq=2)
            real = record_tickets.carry(ticket)
            assert client.post(f"/api/datasets/{dsid}/promote", headers=real).status_code == 200
            assert ticket.placed and not ticket.closed  # 札に知らされ、閉じるのは持ち主
        finally:
            rt.unregister(ticket)
        # 持ち主が閉じるときに写る（札は機械の札）
        import asyncio

        asyncio.run(record_store.sync_placements(_client_of(app), ticket, kinds=[rt.KIND_VERSIONS]))
        rows = _placements(client, kind=records.FACT_DESIGN)
        assert any(r["by"].startswith("machine:knowledge:") for r in rows)
        assert _x1(client) == 0


def _client_of(app: Any) -> Any:
    return app.state.client


def test_a_knowledge_copy_style_internal_call_does_not_open_a_new_ticket(tmp_path: Path) -> None:
    """内部の呼び（ASGI の自分のルート）は、``make_http(ticket=…)`` のヘッダで札を運ぶ。"""
    from asterism_api.chat_attach import make_http

    dsid = _dataset(tmp_path)
    app, store = _app(tmp_path)
    _stage(tmp_path, store, dsid)

    async def go() -> None:
        async with (
            record_store.machine_ticket(
                app.state.client, "knowledge", origin=records.ORIGIN_UNREVIEWED_SOURCE
            ) as ticket,
            make_http(app, _AUTH["X-Asterism-Token"], {}, ticket=ticket) as http,
        ):
            res = await http.post(f"/api/datasets/{dsid}/promote")
            assert res.status_code == 200, res.text

    with TestClient(app, headers=_AUTH) as client:
        # lifespan を起動したまま、同じアプリの内部の呼びを走らせる
        client.portal.call(go)  # type: ignore[union-attr]
        (row,) = _last(client, records.FACT_DESIGN).values()
        assert row["by"].startswith("machine:knowledge:")  # 札は 1 つ（機械の札）
        assert row["origin"] == records.ORIGIN_UNREVIEWED_SOURCE
        assert _x1(client) == 0


# ---------------------------------------------------------------------------
# 検査と引く口の形


def test_check_reports_a_difference_made_without_a_ticket(tmp_path: Path) -> None:
    app, store = _app(tmp_path)
    with TestClient(app, headers=_AUTH) as client:
        import asyncio

        from asterism import crosswalk_runtime
        from asterism.records_testing import testing_ticket

        from tests.test_upper_questions import _OxClient

        asyncio.run(
            crosswalk_runtime.assert_alignment(
                _OxClient(store),
                XW_A,
                XW_B,
                "equivalentClass",
                at="2026-11-30T00:00:00Z",
                ticket=testing_ticket(),
            )
        )
        report = _check(client)
        assert report["mismatches"]["X1"]["count"] == 1 and report["ok_so_far"] is False
        assert report["ok"] is False and report["implemented_all"] is True
        # X3（台帳・話・論文）・R1・R3 は実装済み。食い違いがあれば全体の合否は落ちる
        assert report["mismatches"]["X3"]["implemented"] is True
        assert report["mismatches"]["X3"]["covers"][0] == "knowledge"
        assert report["reports"]["R1"]["implemented"] is True
        assert report["reports"]["R3"]["implemented"] is True


def test_the_fact_route_returns_both_axes_and_404s_for_an_unknown_fact(tmp_path: Path) -> None:
    app, _ = _app(tmp_path)
    with TestClient(app, headers=_AUTH) as client:
        body = {"source": XW_A, "target": XW_B, "relation": "equivalentClass"}
        assert client.post("/api/crosswalk/align", json=body).status_code == 200
        (fid,) = _last(client, records.FACT_LINE)
        r = client.get(f"/api/records/facts/{fid}")
        assert r.status_code == 200
        out = r.json()
        # つながりを人が作る入口は「人が決めた・画面なし」を書くので、確かめは効く
        assert out["axes"] == {
            "checked": True,
            "placed": True,
            "denied": False,
            "retracted": False,
            "needs_recheck": False,
        }
        assert out["fact"]["kind"] == records.FACT_LINE
        assert client.get("/api/records/facts/nope").status_code == 404
        rows = client.get("/api/records").json()["rows"]
        assert [(r["verb"], r["kind"], r["basis"]) for r in rows] == [
            ("confirm", "decided-by-person", "no-screen")
        ]  # つながりを人が作る入口が書いた確かめだけ


def test_confirmer_names_do_not_carry_a_person() -> None:
    assert record_tickets.confirmer(True) == ("person", "local-user")
    assert record_tickets.confirmer(False) == ("person", "key-holder")


def test_vocab_module_still_guards_against_a_missing_ticket(tmp_path: Path) -> None:
    import asyncio

    with pytest.raises(rt.TicketRequired):
        asyncio.run(
            shared_vocab.remove_term(None, tmp_path, "x", ticket=None)  # type: ignore[arg-type]
        )


# ---------------------------------------------------------------------------
# 札を運ぶヘッダの扱い（非 ASCII・閉じた札）


def test_a_non_ascii_or_broken_header_is_not_a_500_and_opens_a_new_ticket(tmp_path: Path) -> None:
    dsid = _dataset(tmp_path)
    app, store = _app(tmp_path)
    with TestClient(app, headers=_AUTH, raise_server_exceptions=False) as client:
        for n, raw in enumerate(["é.abc".encode(), b"\xff\xfe.\xff", b"..", b"x" * 4000]):
            _stage(tmp_path, store, dsid, seq=n + 1)
            r = client.post(f"/api/datasets/{dsid}/promote", headers={rt.TICKET_HEADER: raw})
            assert r.status_code == 200, (raw, r.status_code, r.text)
        assert _x1(client) == 0


def test_a_matching_secret_for_a_closed_ticket_is_a_conflict_and_opens_nothing(
    tmp_path: Path,
) -> None:
    dsid = _dataset(tmp_path)
    app, store = _app(tmp_path)
    _stage(tmp_path, store, dsid)
    with TestClient(app, headers=_AUTH, raise_server_exceptions=False) as client:
        ticket = rt.RecordTicket(kind=rt.TICKET_MACHINE, entry="knowledge")
        header = record_tickets.carry(ticket)  # 登録していない札（もう閉じた物と同じ扱い）
        before = len(_placements(client))
        r = client.post(f"/api/datasets/{dsid}/promote", headers=header)
        assert r.status_code == 409, r.text
        assert len(_placements(client)) == before  # 新しい札は開かれず、何も写らない
        # 合言葉が合わない物は今までどおり新しい札で通る
        r = client.post(f"/api/datasets/{dsid}/promote", headers={rt.TICKET_HEADER: "bad.abc"})
        assert r.status_code == 200, r.text
