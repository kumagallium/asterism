# ruff: noqa: E501
"""/describe の HTML の「準備中です」は、待てば開く状態のときだけ。閉じたままの語（net_open など）のときは別の文。"""

from __future__ import annotations

import pytest

from asterism_api import describe


@pytest.mark.parametrize("lang", ["ja", "en"])
@pytest.mark.parametrize("state", ["net_open", "net_unknown", "unset"])
def test_closed_states_get_their_own_page(lang: str, state: str) -> None:
    html = describe.render_not_ready(lang=lang, state=state)
    assert f": {state}" in html  # 状態の語が、文の末尾に添わる
    # 画面に比喩（「口」・door）を出さない
    assert "口" not in describe._t("ja")["nc_heading"] + describe._t("ja")["nc_body"]
    assert "door" not in (describe._t("en")["nc_heading"] + describe._t("en")["nc_body"]).lower()
    ready = describe.render_not_ready(lang=lang)
    assert html != ready
    t = describe._t(lang)
    assert t["np_heading"] not in html and t["nc_heading"] in html


@pytest.mark.parametrize("state", [None, "building", "net_pending", "down"])
def test_waiting_states_keep_the_preparing_page(state: str | None) -> None:
    html = describe.render_not_ready(lang="ja", state=state)
    assert describe._t("ja")["np_heading"] in html
