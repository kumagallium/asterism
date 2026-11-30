# ruff: noqa: E501
"""写し直しで「育った分」を数える（PR 14f・契約書 §4-2）。

作り物の束（``test_knowledge_relations`` と同じ）で取り込み → 関係を 2 本確認 → 知見を 10 件
（新しい語 1 つを含む）足して写し直し、AI に聞いた組・確認済みの不変・``growth`` の数・
``seen`` の進み方を見る。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from asterism import pair_relations as pr
from fastapi.testclient import TestClient

from asterism_api import knowledge_import as ki
from asterism_api import knowledge_relations as kr
from asterism_api import registry
from asterism_api.knowledge_copy import find_copy_dataset
from asterism_api.knowledge_import import run_import

from .test_ingest import _AUTH
from .test_knowledge_copy import _candidate, _claim
from .test_knowledge_import import _go
from .test_knowledge_relations import _Env, _StubAI, _terms_bundle

pytest.importorskip("morph_kgc", reason="the copy runs the real declarative ingest")


class _GrowAI(_StubAI):
    """``_StubAI`` に、新しい語「引張強さ」は相手の語が変える、という答えを足す。"""

    def complete(self, system: str, user: str) -> str:
        out = super().complete(system, user)
        a, b = self.names[-1]
        if "引張強さ" in (a, b):
            return json.dumps({"rel": "affects", "from": "a" if b == "引張強さ" else "b",
                               "evidence": ["c1"], "note": "引張強さに効く"})
        return out


def _grown_bundle(n_extra: int = 10) -> dict:
    """知見を足した束。先頭から: Mg2Si の熱伝導率 4 件・Mg2Sn のアーク溶解 3 件・
    Mg2Sn の X線回折 2 件・新しい語（引張強さ）の知見 1 件（合計 10）。"""
    extra = (
        [_claim(f"x{i}", f"Mg2Si の熱伝導率は条件 {i} で変わる") for i in range(4)]
        + [_claim(f"y{i}", f"Mg2Sn をアーク溶解で作った({i})") for i in range(3)]
        + [_claim(f"z{i}", f"Mg2Sn の相を X線回折 で確かめた({i})") for i in range(2)]
        + [_claim("w0", "Mg2Sn の引張強さを測った")]
    )[:n_extra]
    bundle = _terms_bundle(extra)
    if any("引張強さ" in c["title"] for c in extra):
        topic = dict(bundle["files"]["topics.json"][0])
        topic.update(id="tp-ts", iri=topic["iri"].replace(topic["id"], "tp-ts"), title="引張強さ")
        bundle["files"]["topics.json"].append(topic)
        bundle["files"]["term_candidates.json"].append(
            _candidate("tp-ts", "引張強さ", "property", None, "tp-ts")
        )
    return bundle


def _names(ai: _StubAI, start: int = 0) -> set[frozenset[str]]:
    return {frozenset(p) for p in ai.names[start:]}


def _pair(ledger: dict, terms: dict[str, str], a: str, b: str) -> str:
    """語の名前 2 つから台帳の組の鍵を引く。"""
    ids = {terms[a], terms[b]}
    return next(k for k in ledger["pairs"] if set(k.split("|")) == ids)


def _term_ids(root: Path, source: str) -> dict[str, str]:
    from asterism import knowledge_bundle as kb

    did = registry.list_datasets(root)[0]["id"]
    copy = kb.read_copy(registry.source_dir(root, did))
    return {t["name"]: str(t["id"]) for t in copy.terms}


def _confirm(env: _Env, *pairs: tuple[str, str]) -> dict[str, dict]:
    """名前の組の関係を確認して台帳に保存し、確認した件の写し（関係・両端・根拠・確認）を返す。"""
    ledger = pr.load_ledger(env.root, "lab")
    ids = _term_ids(env.root, "lab")
    keys = [_pair(ledger, ids, a, b) for a, b in pairs]
    for k in keys:
        assert ledger["pairs"][k]["state"] == "relation"
    out, res = pr.confirm(ledger, keys, at="2026-11-30T00:00:00+00:00")
    assert res["changed"] == keys
    pr.save_ledger(env.root, out, at="2026-11-30T00:00:00+00:00")
    return {k: _frozen(pr.load_ledger(env.root, "lab")["pairs"][k]) for k in keys}


def _frozen(e: dict) -> dict:
    return {f: e.get(f) for f in ("confirmed", "rel", "from", "to", "evidence")}


def test_a_rewrite_asks_only_the_pairs_the_new_claims_touch_and_keeps_confirmed(
    tmp_path: Path,
) -> None:
    env = _Env(tmp_path, _GrowAI())
    with TestClient(env.app, headers=_AUTH) as client:
        first = _go(client)
        assert first["growth"] is None  # 最初の取り込みは差を言わない
        # 確認する 2 本: 足した知見が触れる組（熱伝導率）と、触れない組（アーク溶解）
        frozen = _confirm(env, ("Mg2Si", "熱伝導率"), ("Mg2Si", "アーク溶解"))
        calls = env.ai.calls
        out = _go(client, {"bundle": _grown_bundle()})
    asked = _names(env.ai, calls)
    # 聞いた組 ＝ 新しい組 2（Mg2Sn×アーク溶解・Mg2Sn×引張強さ）＋ 知見が変わった確認なしの組 1（Mg2Sn×X線回折）
    assert asked == {
        frozenset({"Mg2Sn", "アーク溶解"}),
        frozenset({"Mg2Sn", "引張強さ"}),
        frozenset({"Mg2Sn", "X線回折"}),
    }
    assert env.ai.calls - calls == 3 and out["relations"]["asked"] == 3
    # 確認した 2 本は 1 バイトも変わらない（うち 1 本は知見が変わった組で、聞かれもしない）
    after = pr.load_ledger(env.root, "lab")
    for k, was in frozen.items():
        assert json.dumps(_frozen(after["pairs"][k]), sort_keys=True) == json.dumps(was, sort_keys=True)
    assert out["growth"] == {
        "claims": {"new": 10, "gone": 0},
        "terms": {"new": 1, "gone": 0, "paired": 1, "attached": 1, "attached_ratio": 1.0},
        "pairs": {"new": 2, "changed": 1, "retry": 0, "same": 3, "confirmed": 1,
                  "confirmed_changed": 1, "gone": 0},
        "complete": True,
    }
    # 控えが進む
    assert (len(after["seen"]["claims"]), len(after["seen"]["terms"])) == (14, 6)


def test_a_rewrite_of_the_same_bundle_asks_nothing_and_grows_nothing(tmp_path: Path) -> None:
    env = _Env(tmp_path, _GrowAI())
    with TestClient(env.app, headers=_AUTH) as client:
        _go(client)
        _go(client, {"bundle": _grown_bundle()})
        calls = env.ai.calls
        again = _go(client, {"bundle": _grown_bundle()})
    assert env.ai.calls == calls and again["relations"]["asked"] == 0
    g = again["growth"]
    assert g["claims"] == {"new": 0, "gone": 0}
    assert g["terms"]["new"] == 0 and g["terms"]["attached_ratio"] is None
    assert (g["pairs"]["new"], g["pairs"]["changed"], g["pairs"]["retry"]) == (0, 0, 0)
    assert g["pairs"]["same"] == 8


def test_the_previous_copy_stands_in_when_the_ledger_has_no_seen(tmp_path: Path) -> None:
    env = _Env(tmp_path, _GrowAI())
    with TestClient(env.app, headers=_AUTH) as client:
        _go(client)
        ledger = pr.load_ledger(env.root, "lab")
        assert "seen" in ledger
        del ledger["seen"]  # 14f より前の台帳
        pr.save_ledger(env.root, ledger, at="2026-11-30T00:00:00+00:00")
        out = _go(client, {"bundle": _grown_bundle()})
    assert out["growth"]["claims"] == {"new": 10, "gone": 0}
    assert out["growth"]["terms"]["new"] == 1


@pytest.mark.asyncio
async def test_a_cancelled_run_does_not_move_seen(tmp_path: Path) -> None:
    env = _Env(tmp_path, _GrowAI())
    token = _AUTH["X-Asterism-Token"]
    async with env.app.router.lifespan_context(env.app):
        await run_import(
            env.app, env.root, source="lab", raw_bundle=_terms_bundle(), token=token,
            make_llm=lambda: env.ai,
        )
        seen = pr.load_ledger(env.root, "lab")["seen"]
        assert seen["claims"]
        calls = env.ai.calls
        out = await run_import(  # 最初の 1 組を聞いたところで取り消す（聞く組は 3 つ）
            env.app, env.root, source="lab", raw_bundle=_grown_bundle(), token=token,
            make_llm=lambda: env.ai, concurrency=1,
            should_cancel=lambda: env.ai.calls > calls,
        )
        assert out["relations"]["cancelled"] is True and 0 < env.ai.calls - calls < 3
        assert pr.load_ledger(env.root, "lab")["seen"] == seen
        # 続きの走りは、取り消した回の差も含めて言う（前に読み終えた時点との差）
        calls = env.ai.calls
        rest = await run_import(
            env.app, env.root, source="lab", raw_bundle=_grown_bundle(), token=token,
            make_llm=lambda: env.ai,
        )
    assert rest["growth"]["claims"]["new"] == 10
    assert pr.load_ledger(env.root, "lab")["seen"] != seen


def test_without_an_ai_the_pairs_stay_unread_and_seen_stays_put(tmp_path: Path) -> None:
    env = _Env(tmp_path, _GrowAI())
    with TestClient(env.app, headers=_AUTH) as client:
        _go(client)
        seen = pr.load_ledger(env.root, "lab")["seen"]
        offline = _go(client, {"bundle": _grown_bundle()}, headers={})  # AI 未設定
        assert pr.load_ledger(env.root, "lab")["seen"] == seen
        online = _go(client, {"bundle": _grown_bundle()})
    # AI を使えなかった回も差は言える。次に AI で読んだ回も、前に読み終えた時点との差を言う
    assert offline["relations"]["skipped"] == "ai_unset"
    assert offline["growth"]["complete"] is False and online["growth"]["complete"] is True
    assert offline["growth"]["claims"]["new"] == online["growth"]["claims"]["new"] == 10
    assert online["relations"]["asked"] == 4  # 新しい組 2＋知見が変わった組 2（確認なし）


_ALL = {"Mg2Si", "Mg2Sn", "アーク溶解", "X線回折", "熱伝導率", "引張強さ"}


def test_a_run_with_a_failed_pair_is_not_complete_and_seen_stays_put(tmp_path: Path) -> None:
    env = _Env(tmp_path, _GrowAI())
    with TestClient(env.app, headers=_AUTH) as client:
        _go(client)
        seen = pr.load_ledger(env.root, "lab")["seen"]
        env.ai.boom = {"引張強さ"}  # 新しい語の組だけ落ちる
        bad = _go(client, {"bundle": _grown_bundle()})
        assert bad["relations"]["failed"] == 1
        assert bad["growth"]["complete"] is False and bad["growth"]["claims"]["new"] == 10
        assert pr.load_ledger(env.root, "lab")["seen"] == seen
        env.ai.boom = set()  # AI を直した次の回
        good = _go(client, {"bundle": _grown_bundle()})
    assert good["relations"]["asked"] == 1  # 失敗した組だけ聞き直す
    g = good["growth"]
    assert g["complete"] is True and g["claims"]["new"] == 10 and g["pairs"]["retry"] == 1
    assert pr.load_ledger(env.root, "lab")["seen"] != seen


def test_an_aborted_run_is_not_complete(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(kr, "ABORT_AFTER_FAILURES", 1)
    env = _Env(tmp_path, _GrowAI())
    with TestClient(env.app, headers=_AUTH) as client:
        _go(client)
        seen = pr.load_ledger(env.root, "lab")["seen"]
        env.ai.boom = set(_ALL)
        out = _go(client, {"bundle": _grown_bundle()})
    assert out["relations"]["aborted"] is True and out["growth"]["complete"] is False
    assert pr.load_ledger(env.root, "lab")["seen"] == seen


def test_relations_false_is_not_complete(tmp_path: Path) -> None:
    env = _Env(tmp_path, _GrowAI())
    with TestClient(env.app, headers=_AUTH) as client:
        _go(client)
        seen = pr.load_ledger(env.root, "lab")["seen"]
        out = _go(client, {"bundle": _grown_bundle(), "relations": False})
    assert out["relations"]["skipped"] == "off" and out["growth"]["complete"] is False
    assert pr.load_ledger(env.root, "lab")["seen"] == seen


@pytest.mark.asyncio
async def test_limit_and_force_never_move_seen_and_only_a_full_run_does(tmp_path: Path) -> None:
    env = _Env(tmp_path, _GrowAI())
    token = _AUTH["X-Asterism-Token"]
    async with env.app.router.lifespan_context(env.app):
        await run_import(env.app, env.root, source="lab", raw_bundle=_terms_bundle(), token=token,
                         make_llm=lambda: env.ai)
        seen = pr.load_ledger(env.root, "lab")["seen"]
        await run_import(env.app, env.root, source="lab", raw_bundle=_grown_bundle(), token=token,
                         relations=False)  # 写しだけ進める
        did = find_copy_dataset(env.root, "lab")
        limited = await kr.run_relations(env.root, "lab", did, make_llm=lambda: env.ai, limit=1)
        assert limited["asked"] == 1 and limited["growth"]["complete"] is False
        assert pr.load_ledger(env.root, "lab")["seen"] == seen
        key = next(k for k, e in pr.load_ledger(env.root, "lab")["pairs"].items()
                   if e.get("state") == "none")
        forced = await kr.run_relations(env.root, "lab", did, make_llm=lambda: env.ai,
                                        force=frozenset({key}))
        assert forced["growth"] is None
        assert pr.load_ledger(env.root, "lab")["seen"] == seen
        full = await kr.run_relations(env.root, "lab", did, make_llm=lambda: env.ai)
    assert full["growth"]["complete"] is True and full["growth"]["claims"]["new"] == 10
    assert pr.load_ledger(env.root, "lab")["seen"] != seen


@pytest.mark.asyncio
async def test_baseline_is_none_without_a_usable_copy(tmp_path: Path, monkeypatch) -> None:
    env = _Env(tmp_path, _GrowAI())
    token = _AUTH["X-Asterism-Token"]
    async with env.app.router.lifespan_context(env.app):
        assert await ki._baseline(env.root, "lab") is None  # 写しが無い
        await run_import(env.app, env.root, source="lab", raw_bundle=_terms_bundle(), token=token,
                         make_llm=lambda: env.ai)
        snap = await ki._baseline(env.root, "lab")
        assert snap and len(snap["claims"]) == 4 and len(snap["terms"]) == 5
        monkeypatch.setattr(ki, "copy_is_current", lambda meta: False)  # 作り直しの途中
        assert await ki._baseline(env.root, "lab") is None
        monkeypatch.undo()

        def boom(_src):
            raise OSError("unreadable")

        monkeypatch.setattr(ki.kb, "read_copy", boom)  # 写しが読めない
        assert await ki._baseline(env.root, "lab") is None
