"""14f「育つ」: ``plan_reasons``・``snapshot``・``growth``・台帳の ``seen``。"""

from __future__ import annotations

import copy as _copy
import json
from pathlib import Path

import pytest
from test_pair_relations import _c, _copy_a, _ledger_for, _t, _tc

from asterism import pair_relations as pr
from asterism.knowledge_bundle import KnowledgeCopy

NOWHERE = Path("/nonexistent-root-xyz")


def _empty():
    return pr.load_ledger(NOWHERE, "s")


def _grown():
    """今の写し: _copy_a に新しい語 2 つ（片方は前からある語と同じ知見・片方は新しい語どうしだけ）と
    新しい知見 3 件。"""
    base = _copy_a()
    terms = [
        *base.terms,
        *(_t(f"new{i}", f"新語 {i}", kind="property") for i in (1, 2, 3)),
    ]
    claims = [*base.claims, _c("c10", "Mg2Si の新語 1"), _c("c11", "新語 2 と新語 3"),
              _c("c12", "Mg2Si の新語 1 を再び")]
    tcs = [
        *base.term_claims,
        *_tc(("c10", ["alloy1", "new1"]), ("c11", ["new2", "new3"]), ("c12", ["alloy1", "new1"])),
    ]
    return KnowledgeCopy(terms=terms, claims=claims, term_claims=tcs)


def _mixed():
    """無い／同じ／指紋違い／failed／confirmed／confirmed で指紋違い／state の無い件 を混ぜる。"""
    tasks = pr.build_tasks(_grown())
    keys = [t["key"] for t in tasks]
    assert len(keys) >= 7
    led = _ledger_for(tasks[:6])  # keys[6] は台帳に無い
    led["pairs"][keys[1]]["fingerprint"] = "0" * 16  # 指紋違い
    led["pairs"][keys[2]]["state"] = "failed"  # failed
    led["pairs"][keys[3]]["confirmed"] = {"at": "t", "by": "u"}  # confirmed・指紋同じ
    led["pairs"][keys[4]]["confirmed"] = {"at": "t", "by": "u"}  # confirmed・指紋違い
    led["pairs"][keys[4]]["fingerprint"] = "1" * 16
    led["pairs"][keys[5]] = {"key": keys[5], "rejected": [{"rel": "sub"}]}  # state の無い件
    return tasks, led, keys


def test_plan_reasons_は_plan_run_の聞く組と一致する():
    tasks, led, keys = _mixed()
    why = pr.plan_reasons(led, tasks)
    assert why[keys[0]] == "same"
    assert why[keys[1]] == "changed"
    assert why[keys[2]] == "retry"
    assert why[keys[3]] == "confirmed"
    assert why[keys[4]] == "confirmed_changed"
    assert why[keys[5]] == "new"
    assert why[keys[6]] == "new"
    todo, _ = pr.plan_run(led, tasks)
    asked = {k for k, v in why.items() if v in ("new", "changed", "retry")}
    assert asked == {t["key"] for t in todo} and asked  # 一度も当たらない検査にしない


def test_plan_reasons_取り込み元から確認した件は指紋が無くても_confirmed():
    tasks = pr.build_tasks(_copy_a())
    led = _ledger_for(tasks)
    k = tasks[0]["key"]
    led["pairs"][k]["confirmed"] = {"at": "t", "by": "u"}
    led["pairs"][k]["fingerprint"] = None
    assert pr.plan_reasons(led, tasks)[k] == "confirmed"


def test_plan_reasons_は台帳を変えない():
    tasks, led, _ = _mixed()
    before = _copy.deepcopy(led)
    pr.plan_reasons(led, tasks)
    assert led == before


def test_snapshot_は昇順で重複なし():
    c = KnowledgeCopy(
        terms=[_t("b", "B"), _t("a", "A"), _t("a", "A")],
        claims=[_c("c2", "x"), _c("c1", "y")],
        term_claims=[],
    )
    assert pr.snapshot(c) == {"terms": ["a", "b"], "claims": ["c1", "c2"]}


def test_growth_各欄():
    before = pr.snapshot(_copy_a())
    now = _grown()
    tasks = pr.build_tasks(now)
    led = _empty()
    why = pr.plan_reasons(led, tasks)
    # new1 だけ前からある語（alloy1）と関係でつながる
    after = _empty()
    after["pairs"]["alloy1|new1"] = {
        "key": "alloy1|new1", "state": "relation", "rel": "sub", "from": "new1", "to": "alloy1",
    }
    g = pr.growth(before, now, tasks, why, after)
    assert g["claims"] == {"new": 3, "gone": 0}
    assert g["terms"] == {"new": 3, "gone": 0, "paired": 1, "attached": 1, "attached_ratio": 0.3333}
    assert g["pairs"]["new"] == len(tasks) and g["pairs"]["same"] == 0
    assert g["pairs"]["gone"] == 0


def test_growth_gone_と_なくなった知見と語():
    now = _copy_a()
    snap = pr.snapshot(now)
    before = {"terms": [*snap["terms"], "old"], "claims": [*snap["claims"], "cx"]}
    tasks = pr.build_tasks(now)
    led = _ledger_for(tasks)
    led["pairs"]["zzz|yyy"] = {"key": "zzz|yyy", "state": "none"}  # 組が消えた
    led["pairs"]["xxx|www"] = {"key": "xxx|www", "state": "none", "orphan": True}  # 数えない
    led["pairs"]["ooo|ppp"] = {  # 取り込み元の行から確認した件は plan_run が残す（数えない）
        "key": "ooo|ppp", "state": "relation", "by": "origin", "confirmed": {"at": "t"},
        "from": "ooo", "to": "ppp",
    }
    led["pairs"]["vvv|uuu"] = {"key": "vvv|uuu", "rejected": [{"rel": "sub"}]}  # 数えない
    g = pr.growth(before, now, tasks, pr.plan_reasons(led, tasks), led, led)
    assert g["complete"] is True  # 既定
    assert g["claims"] == {"new": 0, "gone": 1}
    assert (g["terms"]["gone"], g["terms"]["new"]) == (1, 0)
    assert g["terms"]["attached_ratio"] is None
    assert g["pairs"]["gone"] == 1 and g["pairs"]["same"] == len(tasks)


@pytest.mark.parametrize(
    "bad", [None, [], {}, {"terms": [], "claims": "x"}, {"terms": [1], "claims": []}, {"terms": []}]
)
def test_growth_before_が無い_形が違えば_None(bad):
    now = _copy_a()
    tasks = pr.build_tasks(now)
    assert pr.growth(bad, now, tasks, pr.plan_reasons(_empty(), tasks), _empty()) is None


def test_load_ledger_壊れた_seen_を外す_正しいものは残す(tmp_path: Path):
    led = _empty()
    led["seen"] = {"terms": ["a"], "claims": ["c1"]}
    pr.save_ledger(tmp_path, led, at="t")
    assert pr.load_ledger(tmp_path, "s")["seen"] == {"terms": ["a"], "claims": ["c1"]}
    for bad in ({"terms": "a"}, [1], {"terms": [1], "claims": []}, "x"):
        led["seen"] = bad
        pr.ledger_path(tmp_path, "s").write_text(json.dumps(led), encoding="utf-8")
        assert "seen" not in pr.load_ledger(tmp_path, "s")


def test_strip_unconfirmed_は_seen_を消す():
    tasks = pr.build_tasks(_copy_a())
    led = _ledger_for(tasks)
    led["seen"] = pr.snapshot(_copy_a())
    out, _ = pr.strip_unconfirmed(led)
    assert "seen" not in out
    assert "seen" in led  # 入力は変えない


def test_growth_complete_は呼び手の値をそのまま持つ():
    now = _copy_a()
    tasks = pr.build_tasks(now)
    args = (pr.snapshot(now), now, tasks, pr.plan_reasons(_empty(), tasks), _empty())
    assert pr.growth(*args, complete=False)["complete"] is False
