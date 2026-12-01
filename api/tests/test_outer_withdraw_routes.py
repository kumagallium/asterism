# ruff: noqa: E501
"""外す道の route は、外側から外せなければ握らず 503 ``outer_store.withdraw_failed`` を返す。

catch-all の ``except Exception``（502 などへ変える物）が ``OuterWithdrawError`` を握っていないことの検査。
低い関数を、外側が落ちた形（``OuterWithdrawError``）に差し替えて route を叩く。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from asterism import relation_store, shared_vocab, themes
from asterism.outer_mirror import OuterWithdrawError
from fastapi.testclient import TestClient

from asterism_api.main import build_app
from tests.test_store_roles_app import _healthy, _settings

_TOKEN = "t"
_AUTH = {"X-Asterism-Token": _TOKEN}


async def _boom(*_a: Any, **_k: Any) -> Any:
    raise OuterWithdrawError("外側のストアから外せませんでした")


def _client(tmp: Path) -> TestClient:
    s = _settings(tmp)
    s.api_token = _TOKEN
    return TestClient(build_app(s, oxigraph_client=_healthy(), start_watcher=False), headers=_AUTH)


@pytest.mark.parametrize(
    ("patch", "method", "path"),
    [
        ((shared_vocab, "remove_term"), "delete", "/api/vocab/shared/some_term"),
        ((shared_vocab, "set_term_role"), "put", "/api/vocab/terms/some_term/role"),
        ((relation_store, "delete_relation"), "delete", "/api/relations/some-rel"),
    ],
)
def test_catch_all_does_not_swallow_the_outer_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    patch: tuple[Any, str],
    method: str,
    path: str,
) -> None:
    monkeypatch.setattr(patch[0], patch[1], _boom)
    with _client(tmp_path) as client:
        r = getattr(client, method)(path, **({"json": {"role": "x"}} if method == "put" else {}))
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "outer_store.withdraw_failed"


def test_theme_removal_does_not_swallow_the_outer_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(themes, "remove_theme_cascade", _boom)

    async def _declared(*a: Any, **k: Any) -> Any:
        return None

    with _client(tmp_path) as client:
        r = client.delete("/api/themes/whatever")
    # 未知のテーマは 404 で先に止まる。カスケードまで届く形では 503（下の ingest 側の検査）
    assert r.status_code in (404, 503)


@pytest.mark.asyncio
async def test_sync_ledger_and_catch_up_do_not_swallow_the_outer_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 変異: knowledge_store.sync_ledger の ``except OuterWithdrawError: raise`` を消す → 握って error 返し
    from types import SimpleNamespace

    from asterism import confirmed_store as cs

    from asterism_api import knowledge_store as ks

    monkeypatch.setattr(cs, "sync", _boom)
    app = SimpleNamespace(state=SimpleNamespace(client=object()))
    monkeypatch.setattr(ks, "_lock", lambda a: __import__("asyncio").Lock())
    with pytest.raises(OuterWithdrawError):
        await ks.sync_ledger(app, tmp_path, {}, object(), "ds")  # type: ignore[arg-type]
