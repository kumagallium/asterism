# ruff: noqa: E501
"""消えた ID の控えの鍵に使う秘密（契約 §6.5）。api のプロセスの中だけが持つ。

* 置き場: データの根のフォルダのファイル（0600・無ければ自動で作る・環境変数で上書き可）。
  ストアの中には置かない。外側のストア・単体の MCP・束には渡さない（この module を import するのは api だけ）。
* 32 バイト以上。空・短い物は拒否（黙って別の秘密を作らない）。作るときは排他で（同時に作っても 1 つだけ）。
* 権限が広い（グループ・その他に読み書き）なら警告を状態に出す。
* 控えが在るのにファイルが無い（環境変数も無い）ときは、新しい秘密を黙って作らない。
  この仕組みだけ止めて知らせる（アプリは起きる）。
* 替える操作は P0 では用意しない（替えると、削除の控えは二度と引けない）。
"""

from __future__ import annotations

import contextlib
import logging
import os
import secrets
import stat
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from asterism import retired_ids

logger = logging.getLogger(__name__)

ENV_NAME: Final[str] = "ASTERISM_RETIRED_ID_SECRET"
FILE_NAME: Final[str] = "retired-id-secret"
MIN_BYTES: Final[int] = 32

# 状態の語（``/health`` に出す。欄の語だけ）
OK: Final[str] = "ok"
CREATED: Final[str] = "created"  # このプロセスが作った
FROM_ENV: Final[str] = "env"
MISSING_WITH_RUNS: Final[str] = "missing_with_runs"  # 控えが在るのにファイルが無い（止める）
INVALID: Final[str] = "invalid"  # 空・短い・読めない（止める）
UNWRITABLE: Final[str] = "unwritable"  # 作れない（止める）
NO_ROOT: Final[str] = "no_root"  # 置き場が決まらない（止める）
STOPPED: Final[frozenset[str]] = frozenset({MISSING_WITH_RUNS, INVALID, UNWRITABLE, NO_ROOT})


@dataclass(frozen=True)
class SecretState:
    status: str
    secret: bytes | None = None
    #: 権限が広いか（警告）
    loose_permissions: bool = False

    @property
    def usable(self) -> bool:
        return self.secret is not None and self.status not in STOPPED

    @property
    def fingerprint(self) -> str | None:
        return retired_ids.fingerprint_of(self.secret) if self.secret else None

    def public(self) -> dict[str, object]:
        """鍵なしの ``/health`` に出してよい形（秘密・指紋・パスは出さない）。"""
        # 「いま作った」は起動の事実で、呼び順で変わるため、状態の語は ok にそろえる
        status = OK if self.status == CREATED else self.status
        return {
            "status": status,
            "stopped": self.status in STOPPED,
            "loose_permissions": self.loose_permissions,
        }


def secret_path(root: Path) -> Path:
    return Path(root) / FILE_NAME


def _from_text(raw: str) -> bytes | None:
    b = raw.strip().encode("utf-8")
    return b if len(b) >= MIN_BYTES else None


def _loose(path: Path) -> bool:
    try:
        return bool(stat.S_IMODE(path.stat().st_mode) & 0o077)
    except OSError:
        return False


async def resolve(
    root: Path | None,
    env: Mapping[str, str],
    runs_exist: Callable[[], Awaitable[bool]],
) -> SecretState:
    """起動で 1 回。環境変数 → ファイル → （控えが無ければ）自動で作る、の順。"""
    raw_env = env.get(ENV_NAME)
    if raw_env is not None and raw_env.strip() != "":
        b = _from_text(raw_env)
        return SecretState(FROM_ENV, b) if b else SecretState(INVALID)
    if raw_env is not None:  # 空の指定は拒否（黙って別の秘密にしない）
        return SecretState(INVALID)
    if root is None:
        return SecretState(NO_ROOT)
    path = secret_path(root)
    if path.exists():
        try:
            b = _from_text(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            return SecretState(INVALID)
        if b is None:
            return SecretState(INVALID)
        loose = _loose(path)
        if loose:
            # 緩い権限は 0600 に直す。直せなければ（持ち主でない・読み取り専用など）、
            # /health の ``loose_permissions`` に出し続ける
            try:
                os.chmod(path, 0o600)
            except OSError:
                logger.warning("retired-id secret file has loose permissions and cannot be fixed")
            else:
                loose = _loose(path)
                if loose:
                    logger.warning("retired-id secret file has loose permissions and cannot be fixed")
                else:
                    logger.warning("retired-id secret file had loose permissions; set them to 0600")
        return SecretState(OK, b, loose)
    # ファイルが無い。控えが在るなら、新しい秘密を黙って作らない
    try:
        exist = await runs_exist()
    except Exception:
        logger.warning("retired ids: cannot tell whether runs exist; staying stopped", exc_info=True)
        return SecretState(MISSING_WITH_RUNS)
    if exist:
        logger.error("retired-id secret is missing while retired runs exist; the feature is stopped")
        return SecretState(MISSING_WITH_RUNS)
    return _create(path)


def _create(path: Path) -> SecretState:
    """一時のファイルへ書いてから ``link`` で置く（置くのは排他。読み手が空のファイルを見ない）。"""
    token = secrets.token_hex(MIN_BYTES)
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(token + "\n")
        os.link(tmp, path)
    except FileExistsError:
        # 同時に作った相手が先に置いた。その値を読む（1 つだけが残る）
        _unlink(tmp)
        try:
            b = _from_text(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            return SecretState(INVALID)
        return SecretState(OK, b) if b else SecretState(INVALID)
    except OSError:
        logger.error("cannot create the retired-id secret file", exc_info=True)
        _unlink(tmp)
        return SecretState(UNWRITABLE)
    _unlink(tmp)
    return SecretState(CREATED, token.encode())


def _unlink(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink()


# ---------------------------------------------------------------------------
# 秘密が使えない間に、控えなしで外した操作の回数（起動をまたいで残す）

UNRECORDED_FILE: Final[str] = "retired-unrecorded.json"


def load_unrecorded(root: Path | None) -> int:
    """データの根の小さなファイルから、回数を読む（無い・壊れていれば 0）。削除した物は二度と控えを
    作れないので、再起動で黙って 0 に戻さない。"""
    if root is None:
        return 0
    try:
        import json

        data = json.loads((root / UNRECORDED_FILE).read_text(encoding="utf-8"))
        n = int(data.get("count", 0))
        return n if n > 0 else 0
    except (OSError, ValueError, TypeError, AttributeError):
        return 0


def save_unrecorded(root: Path | None, count: int) -> bool:
    """回数を書く（一時ファイル → 置き換え）。書けなければ ``False``（回数はこの起動のあいだだけ）。"""
    if root is None:
        return False
    try:
        import json

        root.mkdir(parents=True, exist_ok=True)
        tmp = root / (UNRECORDED_FILE + ".tmp")
        tmp.write_text(json.dumps({"count": int(count)}), encoding="utf-8")
        os.replace(tmp, root / UNRECORDED_FILE)
        return True
    except OSError:
        logger.warning("retired ids: could not persist the unrecorded count", exc_info=True)
        return False
