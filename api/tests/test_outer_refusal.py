# ruff: noqa: E501
"""外側の口が 503 のとき、「待てば開く」と「閉じたまま」を分ける（P0 Step 4d）。

状態の語ごとに、どの口が・どの code・Retry-After の有無・どの文を返すか（表）。
"""

from __future__ import annotations

import pytest
from asterism import outer_errors as oe
from fastapi import FastAPI
from fastapi.testclient import TestClient

from asterism_api import describe
from asterism_api.outer_door import (
    DoorSettings,
    OuterDoor,
    OuterNotReady,
    OuterView,
    register_outer_door,
)
from asterism_api.outer_routes import _coded

#: 状態の語 → (code, 待てば開くか)
TABLE = [
    ("building", oe.CODE_NOT_READY, True),
    ("net_pending", oe.CODE_NOT_READY, True),
    ("down", oe.CODE_NOT_READY, True),
    ("net_open", oe.CODE_CLOSED, False),
    ("net_unknown", oe.CODE_CLOSED, False),
    ("unset", oe.CODE_CLOSED, False),
]


@pytest.mark.parametrize(("state", "code", "waits"), TABLE)
def test_door_exception_and_response(state: str, code: str, waits: bool) -> None:
    exc = OuterNotReady(state)
    assert (exc.status, exc.code) == (503, code)
    r = exc.response()
    assert r.status_code == 503
    assert ("retry-after" in r.headers) is waits
    if waits:
        assert exc.message == oe.NOT_READY_MESSAGE and r.headers["retry-after"] == oe.RETRY_AFTER_S
    else:
        assert exc.message == f"{oe.CLOSED_BODY_JA} {state}"
        assert "準備中" not in exc.message and "口" not in exc.message and "door" not in exc.message.lower()


def _app(state: str) -> TestClient:
    """/outer/query の口。外側の状態を ``state`` に固定する（view か確かめの答えで）。"""
    door = OuterDoor(DoorSettings.from_env("http://127.0.0.1:9"))

    async def view() -> OuterView:
        return OuterView(state if state in ("building", "down", "unset") else "ok")

    door._view_of_store = view  # type: ignore[method-assign]
    if state.startswith("net_"):

        class _Gate:
            def peek(self) -> str:
                return state

            def reset(self) -> None:
                pass

        door.set_gate(_Gate())  # type: ignore[arg-type]
    app = FastAPI()
    app.state.outer_door = door
    register_outer_door(app)
    return TestClient(app)


@pytest.mark.parametrize(("state", "code", "waits"), TABLE)
def test_outer_query_answers_by_state(state: str, code: str, waits: bool) -> None:
    # unset は URL 無しの状態。view を固定した戸口でも同じ形で返る
    with _app(state) as c:
        r = c.post("/outer/query", content="ASK { ?s ?p ?o }", headers={"Content-Type": "application/sparql-query"})
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == code
    assert ("retry-after" in r.headers) is waits
    assert r.headers["X-Asterism-Door"] == "1"


@pytest.mark.parametrize(("state", "code", "waits"), TABLE)
def test_api_coded_error_header(state: str, code: str, waits: bool) -> None:
    """`/api/sparql`・`/describe`（Turtle）・束が使う誤りの作り。"""
    e = _coded(503, code, oe.refusal_for(state)[1])
    assert (e.headers or {}).get("Retry-After") == (oe.RETRY_AFTER_S if waits else None)


@pytest.mark.parametrize("lang", ["ja", "en"])
@pytest.mark.parametrize(("state", "code", "waits"), TABLE)
def test_describe_page_uses_the_same_sentence(state: str, code: str, waits: bool, lang: str) -> None:
    html = describe.render_not_ready(lang=lang, state=state)
    t = describe._t(lang)
    if waits:
        assert t["np_heading"] in html
    else:
        body = oe.CLOSED_BODY_JA if lang == "ja" else oe.CLOSED_BODY_EN
        assert body in html and state in html and t["np_heading"] not in html


def test_the_waiting_text_is_the_same_in_the_relay_and_the_door() -> None:
    """4b: 準備中の本文は、戸口と中継（nginx）で同じ。"""
    from pathlib import Path

    conf = (Path(__file__).resolve().parents[2] / "infra/outer-relay/default.conf.template").read_text()
    assert oe.NOT_READY_MESSAGE in conf and oe.CODE_NOT_READY in conf
    assert oe.CODE_CLOSED not in conf  # 中継が作る 503 は「待てば開く」の側（api が落ちている間）
