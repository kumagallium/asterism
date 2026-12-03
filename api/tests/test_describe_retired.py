# ruff: noqa: E501, RUF001
"""``/describe`` の返事の順と、410・503・404、文の一覧の固定（P0 Step 5・契約 §6.4・§6.6・§7.5）。

本物の Oxigraph 2 つ（内側・外側）＋アプリ。控えは内側へ書き、外側へ写して引く。"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from asterism import retired_ids, substrate
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from fastapi.testclient import TestClient

from asterism_api import describe as describe_mod
from asterism_api.main import build_app
from tests.outer_real import Proc
from tests.test_outer_startup import EX, _seed, _settings, _wait_outer_built

_AUTH = {"X-Asterism-Token": "test-token"}
AT = "2026-12-02T23:30:00Z"
GONE = f"{EX}gone/1"
POINTED = f"{EX}gone/2"
LIVE = f"{EX}p/1"
#: 利用者に見える文に入れない語（内部の名前・比喩）
BANNED = ("口", "札", "控え", "door", "ticket", "回の", "retired", "run")


def _app(tmp: Path, inner: Proc, outer: Proc):  # type: ignore[no-untyped-def]
    s = _settings(tmp, inner, outer)
    s.api_token = "test-token"
    s.expose_raw_sparql = True
    return build_app(s, start_watcher=False)


def _plant(inner: Proc, secret: bytes, **kw):  # type: ignore[no-untyped-def]
    """内側へ回を書く（外側へは、鍵つきの sync で写す）。"""

    async def go() -> str:
        c = OxigraphClient(OxigraphConfig(base_url=inner.url))
        try:
            return await retired_ids.write_run(
                c,
                fingerprint=retired_ids.fingerprint_of(secret),
                held=[retired_ids.key_of(secret, i) for i in kw.pop("held", [])],
                pointed=[retired_ids.key_of(secret, i) for i in kw.pop("pointed", [])],
                **kw,
            )
        finally:
            await c.aclose()

    return asyncio.run(go())


def _visible_text(markup: str) -> str:
    body = re.sub(r"<(script|style)\b.*?</\1>", "", markup, flags=re.S)
    body = re.sub(r"<title>.*?</title>", "", body, flags=re.S)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body))


@pytest.fixture
def booted(tmp_path: Path, real_pair: tuple[Proc, Proc]):  # type: ignore[no-untyped-def]
    inner, outer = real_pair
    _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)) as client:
        _wait_outer_built(outer)
        secret = client.app.state.retired_secret.secret  # type: ignore[attr-defined]
        assert secret
        yield client, inner, outer, secret


def _sync(client: TestClient) -> None:
    assert client.post("/api/outer/sync", headers=_AUTH).status_code == 200


def test_sentence_table_is_fixed_and_has_no_metaphor_or_internal_name() -> None:
    table = describe_mod.RETIRED_SENTENCES
    assert set(table) == {"ja", "en"}
    for lang, rows in table.items():
        assert len(rows) == 8 and set(rows) == {
            (k, r) for k in retired_ids.KINDS for r in retired_ids.ROLES
        }
        for sentence in [*rows.values(), describe_mod.CHECKING_SENTENCES[lang]]:
            assert not any(w in sentence for w in BANNED), sentence
    # 契約 §6.6 の文（日本語）。1 字も変えない
    ja = table["ja"]
    assert ja[("withdrawn", "held")] == "この ID のデータは、{date}（UTC）に取り下げられました"
    assert ja[("deleted", "pointed")] == "この ID を指していたデータは、{date}（UTC）に削除されました"
    assert ja[("replaced", "held")] == "この ID のデータは、{date}（UTC）の更新で無くなりました"
    assert ja[("detached", "pointed")] == "この ID を指していた内容は、{date}（UTC）に取り外されました"
    assert describe_mod.CHECKING_SENTENCES["ja"] == (
        "この ID の状態を確かめている所です。少し待ってから、もう一度開いてください"
    )


def test_date_is_utc() -> None:
    assert describe_mod.retired_date("2026-12-02T23:30:00-05:00") == "2026-12-03"
    assert describe_mod.retired_date("2026-12-02T00:00:00Z") == "2026-12-02"
    assert describe_mod.retired_date("2026-12-02T09:00:00+09:00") == "2026-12-02"
    assert describe_mod.retired_sentence("withdrawn", "held", AT, "en") == (
        "The data for this ID was withdrawn on 2026-12-02 (UTC)"
    )


@pytest.mark.parametrize("lang", ["ja", "en"])
def test_every_kind_and_role_renders_only_the_table_sentence(
    booted, lang: str  # type: ignore[no-untyped-def]
) -> None:
    client, inner, _outer, secret = booted
    for kind in retired_ids.KINDS:
        iri_h, iri_p = f"{EX}k/{kind}/h", f"{EX}k/{kind}/p"
        _plant(
            inner, secret, kind=kind, at=AT, held=[iri_h], pointed=[iri_p],
            state=retired_ids.STATE_SETTLED,
        )
    _sync(client)
    for kind in retired_ids.KINDS:
        for role, iri in ((retired_ids.ROLE_HELD, f"{EX}k/{kind}/h"), (retired_ids.ROLE_POINTED, f"{EX}k/{kind}/p")):
            r = client.get("/describe", params={"iri": iri, "lang": lang})
            assert r.status_code == 410, (kind, role, r.status_code)
            assert r.headers["cache-control"] == "no-store"
            assert r.headers["x-content-type-options"] == "nosniff"
            want = describe_mod.RETIRED_SENTENCES[lang][(kind, role)].format(date="2026-12-02")
            assert f"<h1>{want}</h1>" in r.text and f"<title>{want} " in r.text
            text = _visible_text(r.text)
            assert want in text
            assert not any(w in text for w in BANNED), text
            # Turtle（機械向け）: 3 文・値・データセットの ID は出ない
            t = client.get("/describe", params={"iri": iri}, headers={"Accept": "text/turtle"})
            assert t.status_code == 410 and t.headers["cache-control"] == "no-store"
            assert t.headers["content-type"].startswith("text/turtle")
            assert f"<{retired_ids.VOCAB_VALUE_BASE}{kind}>" in t.text
            assert f"<{retired_ids.VOCAB_VALUE_BASE}{role}>" in t.text
            assert '"2026-12-02T23:30:00Z"^^<http://www.w3.org/2001/XMLSchema#dateTime>' in t.text
            assert len([ln for ln in t.text.splitlines() if ln.strip()]) == 3
            assert "dataset-" not in t.text and "dataset-" not in r.text


def test_pending_run_answers_503_not_410_and_no_store(booted) -> None:  # type: ignore[no-untyped-def]
    client, inner, _outer, secret = booted
    run = _plant(inner, secret, kind="withdrawn", at=AT, held=[GONE], pointed=[])
    # 進行中の操作の回（索引に在る回は、合わせの絞りが触らない）
    other = substrate.canonical_graph_iri("dataset-inflight0")
    inner.update(f"INSERT DATA {{ GRAPH <{retired_ids.INDEX_GRAPH}> {{ <{other}> <{retired_ids.P_RUN}> <{run}> }} }}")
    _sync(client)
    r = client.get("/describe", params={"iri": GONE})
    assert r.status_code == 503 and r.headers["cache-control"] == "no-store"
    assert describe_mod.CHECKING_SENTENCES["ja"] in r.text
    assert "準備中" not in _visible_text(r.text)  # 「準備中」とは別の文
    t = client.get("/describe", params={"iri": GONE}, headers={"Accept": "text/turtle"})
    assert t.status_code == 503 and t.headers["cache-control"] == "no-store"
    assert "dataset-" not in t.text


def test_data_that_exists_is_200_even_if_a_pending_run_lists_it(booted) -> None:  # type: ignore[no-untyped-def]
    """候補の上位集合を書いた回が書きかけのまま残っても、データが在る ID は 503 にならない（§7.8）。"""
    client, inner, _outer, secret = booted
    _plant(inner, secret, kind="withdrawn", at=AT, held=[LIVE], pointed=[])
    _sync(client)
    r = client.get("/describe", params={"iri": LIVE})
    assert r.status_code == 200
    t = client.get("/describe", params={"iri": LIVE}, headers={"Accept": "text/turtle"})
    assert t.status_code == 200


def test_unknown_is_404_and_a_second_run_wins(booted) -> None:  # type: ignore[no-untyped-def]
    client, inner, _outer, secret = booted
    assert client.get("/describe", params={"iri": f"{EX}never"}).status_code == 404
    assert (
        client.get("/describe", params={"iri": f"{EX}never"}, headers={"Accept": "text/turtle"}).status_code
        == 404
    )
    _plant(inner, secret, kind="withdrawn", at="2026-12-01T00:00:00Z", held=[GONE], pointed=[],
           state=retired_ids.STATE_SETTLED)
    _plant(inner, secret, kind="deleted", at="2026-12-02T00:00:00Z", held=[GONE], pointed=[],
           state=retired_ids.STATE_SETTLED)
    _sync(client)
    r = client.get("/describe", params={"iri": GONE, "lang": "en"})
    assert r.status_code == 410 and "was deleted on 2026-12-02 (UTC)" in r.text


def test_control_graph_is_invisible_to_the_door_and_sparql(booted) -> None:  # type: ignore[no-untyped-def]
    client, inner, outer, secret = booted
    g = _plant(inner, secret, kind="withdrawn", at=AT, held=[GONE], pointed=[],
               state=retired_ids.STATE_SETTLED)
    _sync(client)
    names = {r["g"]["value"] for r in outer.select("SELECT DISTINCT ?g WHERE { GRAPH ?g {} }")}
    assert g in names  # 外側にはある（写し）
    for q in (
        "SELECT * WHERE { GRAPH ?g { ?s ?p ?o } }",
        f"SELECT * WHERE {{ GRAPH <{g}> {{ ?s ?p ?o }} }}",
        "SELECT * WHERE { ?s ?p ?o }",
    ):
        rr = client.post("/api/sparql", json={"query": q}, headers=_AUTH)
        assert "retired" not in rr.text and "Retired" not in rr.text, (q, rr.text[:200])
    rr = client.post("/api/sparql", json={"query": f"SELECT * FROM <{g}> WHERE {{ ?s ?p ?o }}"}, headers=_AUTH)
    assert rr.status_code == 400  # 範囲の外の名前は、ほかと同じ返事


def test_stopped_secret_never_answers_410(tmp_path: Path, real_pair: tuple[Proc, Proc]) -> None:
    """控えが在るのにファイルが無い: 新しい秘密を作らず、この仕組みだけ止める（アプリは起きる・404 に倒れない印は /health）。"""
    inner, outer = real_pair
    _seed(tmp_path, inner, store="promoted")
    secret = b"z" * 40
    _plant(inner, secret, kind="withdrawn", at=AT, held=[GONE], pointed=[],
           state=retired_ids.STATE_SETTLED)
    with TestClient(_app(tmp_path, inner, outer)) as client:
        _wait_outer_built(outer)
        h = client.get("/health").json()
        assert h["retired_ids"]["status"] == "missing_with_runs" and h["retired_ids"]["stopped"]
        assert not (tmp_path / "data-root" / "retired-id-secret").exists()
        assert client.get("/describe", params={"iri": GONE}).status_code == 404


def test_health_counts_pending_and_other_fingerprint(booted) -> None:  # type: ignore[no-untyped-def]
    client, inner, _outer, secret = booted
    _plant(inner, secret, kind="withdrawn", at=AT, held=[GONE], pointed=[])
    _plant(inner, b"o" * 40, kind="deleted", at=AT, held=[POINTED], pointed=[],
           state=retired_ids.STATE_SETTLED)
    h = client.get("/health").json()["retired_ids"]
    assert h["status"] == "ok" and h["pending_runs"] == 1 and h["other_fingerprint_runs"] == 1
    text = str(h)
    assert retired_ids.fingerprint_of(secret) not in text and secret.decode() not in text
    detail = client.get("/api/outer/check", headers=_AUTH).json()["retired_ids"]
    assert detail["pending"] == 1 and detail["other_fingerprint"] == 1
    assert "dataset-" not in str(detail)


def test_user_visible_sentences_have_no_internal_names() -> None:
    """利用者に見える文（410・503 の文の表と、外側の準備中の文）に、内部の名前を使わない（契約 §0-2）。"""
    from asterism import outer_errors

    banned = ("外側", "戸口", "写す役", "outer store", "door", "ticket", "控え", "札")
    texts = [*describe_mod.CHECKING_SENTENCES.values(), outer_errors.NOT_READY_MESSAGE]
    for table in describe_mod.RETIRED_SENTENCES.values():
        texts += list(table.values())
    for t in texts:
        for b in banned:
            assert b not in t, (t, b)
