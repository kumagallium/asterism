# ruff: noqa: E501
"""api のテストの共通の fixture。"""

import os

import pytest

from tests.outer_real import real_pair, real_pair_nohttp

# 実行時の見張り（外側へ写す小さいグラフへ、印の関数を通らずに書く製品の書き手を見つける）
os.environ.setdefault("ASTERISM_ASSERT_OUTER_MARKS", "1")

__all__ = ["real_pair", "real_pair_nohttp"]

# 製品の ``_make_readers``（外と中が別の子の集まり・数・上限の時間）。下の自動の差し替えより前に控える。
# 差し替えない検査（``test_outer_door_reader_procs.py``）が、これをそのまま使う
from asterism_api import outer_door as _outer_door

PRODUCT_MAKE_READERS = _outer_door._make_readers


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


@pytest.fixture(autouse=True)
def _warn_only_for_the_net_check_when_unspecified(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """外側の Oxigraph が外へつなげない物かの確かめ（P0 Step 4d）。既存の検査の大半は外側に
    **公式の Oxigraph**（HTTP クライアントあり）を使うので、方針が指定されていないときの既定を「警告だけ」に
    差し替える。製品の既定は ``require``（閉じる）。環境変数では変えられない。製品のコードがこの差し替え
    口に触らない事は ``test_outer_netcheck.py`` が固定する。製品の既定のまま走らせる検査は
    ``product_default`` の印を付ける。"""
    from asterism import outer_netcheck

    if request.node.get_closest_marker("product_default") is not None:
        return
    monkeypatch.setattr(outer_netcheck, "UNSET_POLICY", lambda: outer_netcheck.POLICY_WARN)


@pytest.fixture(scope="session")
def _shared_reader_sets():
    """公開データを読む子の集まりを、検査のプロセスで 1 組だけ使い回す（検査ごとに子を起こすと、全件の時間が
    大きく延びる）。子の起動は最初の読みのとき。終わりに止める。"""
    from asterism_api.sparql_readers import ReaderSet, ReaderSets

    sets = ReaderSets(
        ReaderSet(2, timeout_s=20.0, name="test-external", nice=10),
        ReaderSet(2, timeout_s=30.0, name="test-internal"),
    )
    yield sets
    sets.close()


@pytest.fixture(autouse=True)
def _fresh_sparql_reader_state(
    _shared_reader_sets, monkeypatch: pytest.MonkeyPatch
) -> None:
    """公開データを読む部品の状態（``/health`` の ``sparql_reader``）は、プロセスに 1 つ。

    読み手をわざと壊す検査（``test_outer_door_parse_threads.py``）のあとに ``rebuilt`` が残り、
    ``/health`` の形を確かめる別の検査が、走る順で落ちた。検査ごとに ``ok`` から始める。
    読みの子は、戸口の既定の作り方をこの 1 組に差し替える（持ち主にしないので ``aclose`` で止まらない）。
    前の検査が子の状態を ``ok`` 以外にしていたら、子を捨てて、きれいな子から始める。"""
    from asterism_api import outer_door

    monkeypatch.setattr(outer_door, "_make_readers", lambda settings: (_shared_reader_sets, False))
    if _shared_reader_sets.state() != "ok":
        _shared_reader_sets.discard_children()
    _shared_reader_sets.reset_state()
    guard = outer_door._GUARD
    guard.state = "ok"
    guard.rebuilds = 0
    guard._last_rebuild = -1e9
