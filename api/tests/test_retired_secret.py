"""消えた ID の控えの秘密（契約 §6.5・達成条件 10）。"""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path

import pytest

from asterism_api import retired_secret as rs


async def _no_runs() -> bool:
    return False


async def _runs() -> bool:
    return True


async def _boom() -> bool:
    raise RuntimeError("store down")


def _resolve(root: Path | None, env: dict[str, str] | None = None, runs=_no_runs) -> rs.SecretState:
    return asyncio.run(rs.resolve(root, env or {}, runs))


def test_created_when_absent_and_no_runs_with_0600(tmp_path: Path) -> None:
    st = _resolve(tmp_path)
    assert st.status == rs.CREATED and st.usable and len(st.secret or b"") >= 32
    p = rs.secret_path(tmp_path)
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    again = _resolve(tmp_path)
    assert again.status == rs.OK and again.secret == st.secret  # 2 回目は同じ秘密
    assert [x.name for x in tmp_path.iterdir()] == [rs.FILE_NAME]  # 一時のファイルが残らない


def test_env_overrides_and_short_or_empty_is_refused(tmp_path: Path) -> None:
    ok = _resolve(tmp_path, {rs.ENV_NAME: "e" * 40})
    assert ok.status == rs.FROM_ENV and ok.secret == b"e" * 40
    assert not rs.secret_path(tmp_path).exists()  # 環境変数があればファイルは作らない
    for bad in ("", "   ", "short"):
        st = _resolve(tmp_path, {rs.ENV_NAME: bad})
        assert st.status == rs.INVALID and not st.usable


def test_short_or_empty_file_is_refused_and_never_overwritten(tmp_path: Path) -> None:
    p = rs.secret_path(tmp_path)
    for body in ("", "short\n"):
        p.write_text(body)
        st = _resolve(tmp_path)
        assert st.status == rs.INVALID and not st.usable
        assert p.read_text() == body  # 黙って別の秘密に替えない


def test_loose_permissions_are_set_to_0600(tmp_path: Path) -> None:
    p = rs.secret_path(tmp_path)
    p.write_text("a" * 40)
    os.chmod(p, 0o644)
    st = _resolve(tmp_path)
    assert st.status == rs.OK and st.usable and not st.loose_permissions
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert p.read_text() == "a" * 40  # 値は変えない


def test_loose_permissions_that_cannot_be_fixed_stay_on_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = rs.secret_path(tmp_path)
    p.write_text("a" * 40)
    os.chmod(p, 0o644)

    def refuse(*_a: object, **_k: object) -> None:
        raise PermissionError("not the owner")

    monkeypatch.setattr(rs.os, "chmod", refuse)
    st = _resolve(tmp_path)
    assert st.status == rs.OK and st.usable and st.loose_permissions
    assert st.public()["loose_permissions"] is True


def test_missing_file_with_runs_stops_the_feature_and_creates_nothing(tmp_path: Path) -> None:
    st = _resolve(tmp_path, runs=_runs)
    assert st.status == rs.MISSING_WITH_RUNS and not st.usable and st.secret is None
    assert not rs.secret_path(tmp_path).exists()
    # 控えが在るかを確かめられないときも、新しい秘密を作らない
    st = _resolve(tmp_path, runs=_boom)
    assert st.status == rs.MISSING_WITH_RUNS and not rs.secret_path(tmp_path).exists()


def test_unwritable_root_and_no_root(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    st = _resolve(blocker / "sub")  # 親がファイル: 作れない
    assert st.status == rs.UNWRITABLE and not st.usable
    assert _resolve(None).status == rs.NO_ROOT


def test_simultaneous_creation_leaves_one_secret(tmp_path: Path) -> None:
    async def run() -> list[rs.SecretState]:
        return await asyncio.gather(*(rs.resolve(tmp_path, {}, _no_runs) for _ in range(8)))

    states = asyncio.run(run())
    secrets_seen = {s.secret for s in states}
    assert len(secrets_seen) == 1 and None not in secrets_seen
    assert rs.secret_path(tmp_path).read_text().strip().encode() in secrets_seen


def test_public_form_has_no_secret_fingerprint_or_path(tmp_path: Path) -> None:
    st = _resolve(tmp_path)
    pub = st.public()
    text = str(pub)
    assert st.fingerprint and st.fingerprint not in text and str(tmp_path) not in text
    assert (st.secret or b"").decode() not in text
    assert set(pub) == {"status", "stopped", "loose_permissions"}


def test_replaced_secret_has_another_fingerprint(tmp_path: Path) -> None:
    a = _resolve(tmp_path, {rs.ENV_NAME: "a" * 40})
    b = _resolve(tmp_path, {rs.ENV_NAME: "b" * 40})
    assert a.fingerprint != b.fingerprint


@pytest.mark.parametrize("mode", [0o600])
def test_file_is_not_world_readable(tmp_path: Path, mode: int) -> None:
    _resolve(tmp_path)
    assert stat.S_IMODE(rs.secret_path(tmp_path).stat().st_mode) == mode
