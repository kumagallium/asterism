"""api のテストの共通の fixture。"""

import os

import pytest

from tests.outer_real import real_pair

# 実行時の見張り（外側へ写す小さいグラフへ、印の関数を通らずに書く製品の書き手を見つける）
os.environ.setdefault("ASTERISM_ASSERT_OUTER_MARKS", "1")

__all__ = ["real_pair"]


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "product_default: 鍵が未設定のときの扱いを差し替えず、製品の既定 (閉じる) のまま走らせる",
    )


@pytest.fixture(autouse=True)
def _open_the_read_gate_when_no_key_is_set(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """鍵を決めずにアプリを組む検査（大半の既存の検査）のために、鍵が未設定のときの扱いを「開く」に
    差し替える。製品の既定は「閉じる」（503）。環境変数では開けない。製品のコードがこの差し替えを
    呼ばない事は ``test_read_keys.py`` が固定する。
    閉じる側の検査は ``closed_when_key_unset`` を使う。"""
    from asterism_api import read_keys

    if request.node.get_closest_marker("product_default") is not None:
        return  # 製品の既定のまま（差し替えない）
    monkeypatch.setattr(read_keys, "UNSET_KEY_POLICY", lambda: None)


@pytest.fixture
def closed_when_key_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """製品の既定（鍵が未設定なら閉じる）に戻す。"""
    from asterism_api import read_keys

    monkeypatch.setattr(read_keys, "UNSET_KEY_POLICY", read_keys.refuse_when_key_unset)
