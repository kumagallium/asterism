"""型の前からある物に記録を付ける（P0 Step 3）の、api 側の口。

* :func:`make_backfill_reader` — 人の操作の正（registry のファイル）を**厳密に**読む。壊れた台帳・
  話・``meta.json`` は空として扱わず、飛ばして件数と名前を返す（ingest は api を知らないので、
  読む関数を渡す形）。ファイルは読むだけで、書き換えない（今の台帳の読み関数のように ``.bad`` へ
  退避しない）
* ``POST /api/records/backfill`` — 鍵が要る。既定は下見（何も書かない）。``{"apply": true}`` で書く
* CLI ``asterism-records-backfill`` — 同じ事をする（既定は下見・``--apply`` で書く）

**自動では走らせない。** 本番・利用者のインスタンスでは、利用者に確認してから走らせる。
"""

from __future__ import annotations

import argparse
import asyncio
import fnmatch
import json
import logging
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from asterism import pair_relations as pr
from asterism import record_backfill as bf
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from asterism_api import record_tickets

if TYPE_CHECKING:  # pragma: no cover
    from asterism_api.main import Settings

__all__ = ["make_backfill_reader", "read_inputs", "register_backfill"]

_CHAT_VERSION = 1
logger = logging.getLogger(__name__)


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _ls(path: Path, pattern: str = "*") -> list[Path] | None:
    """フォルダの中身。フォルダが無ければ空・権限が無いなど読めなければ ``None``。
    ``glob`` は権限の無いフォルダを黙って空にするので、``os.scandir`` で読む。"""
    try:
        with os.scandir(path) as it:
            names = sorted(e.name for e in it)
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError:
        return None
    return [path / n for n in names if fnmatch.fnmatch(n, pattern)]


def _is_file(path: Path) -> bool | None:
    try:
        return path.is_file()
    except OSError:
        return None


def read_inputs(root: Path) -> bf.BackfillInputs:
    """registry のファイルを厳密に読む（書かない）。同期。読めない物（壊れている・権限が無い）は
    飛ばして数える。**例外の文字列・パスは持たない**（データセットの ID・話の id だけ）。"""
    root = Path(root)
    root_unreadable = False
    if not os.path.isdir(root):  # 辿れない場合も False（OSError は飲まれる）
        try:
            os.stat(root)
        except (FileNotFoundError, NotADirectoryError):
            pass  # 無い＝場所が違う
        except OSError:
            root_unreadable = True  # 在るかもしれないが、辿れない＝読めない
        if not root_unreadable:
            raise bf.WrongRegistry("the registry folder does not exist")
    out = bf.BackfillInputs()
    out.unreadable_root = root_unreadable
    shared = root / "vocab-shared"
    # 台帳
    files = _ls(shared / "knowledge", "*.json")
    if files is None:
        out.unreadable_ledgers += 1
        files = []
    for path in files:
        try:
            data = _load_json(path)
            ok = (
                isinstance(data, dict)
                and data.get("version") == pr.LEDGER_VERSION
                and isinstance(data.get("pairs"), dict)
                and isinstance(data.get("source"), str)
                and bool(data["source"])
            )
        except (OSError, ValueError):
            ok = False
        if not ok:
            out.unreadable_ledgers += 1
            continue
        out.ledgers.append(data)
    # 話
    bad_chats: set[str] = set()
    files = _ls(shared / "chat", "*.json")
    if files is None:
        out.unreadable_chats += 1
        files = []
    for path in files:
        try:
            data = _load_json(path)
            ok = (
                isinstance(data, dict)
                and data.get("id") == path.stem
                and data.get("version") == _CHAT_VERSION
                and isinstance(data.get("turns"), list)
            )
        except (OSError, ValueError):
            ok = False
        if not ok:
            out.unreadable_chats += 1
            bad_chats.add(path.stem)
            continue
        out.chats.append(data)
    out.unreadable_chat_ids = frozenset(bad_chats)
    # テーマ
    tpath = shared / "themes.json"
    present = _is_file(tpath)
    if present is None:
        out.themes_readable = False
    elif present:
        try:
            data = _load_json(tpath)
            themes = data.get("themes") if isinstance(data, dict) else None
            if not isinstance(themes, list):
                raise ValueError("themes.json has no list")
            out.themes = [t for t in themes if isinstance(t, dict)]
        except (OSError, ValueError):
            out.themes_readable = False
    # データセットの meta.json・upper.json
    bad_metas: set[str] = set()
    bad_uppers: set[str] = set()
    uppers_ok: set[str] = set()
    children = _ls(root)
    if children is None:
        bad_metas.add("(registry)")
        out.unreadable_root = True
        children = []
    for child in children:
        name = child.name
        if name.startswith(("_", ".")) or name == "vocab-shared":
            continue
        try:
            if not child.is_dir():
                continue
        except OSError:
            bad_metas.add(name)
            continue
        mpath = child / "meta.json"
        has_meta = _is_file(mpath)
        if has_meta is None:
            bad_metas.add(name)
        elif has_meta:
            try:
                meta = _load_json(mpath)
                if not isinstance(meta, dict):
                    raise ValueError("meta.json is not an object")
                out.metas[name] = meta
            except (OSError, ValueError):
                bad_metas.add(name)
        upath = child / "upper.json"
        has_upper = _is_file(upath)
        if has_upper is None:
            bad_uppers.add(name)
        elif has_upper:
            try:
                text = upath.read_text(encoding="utf-8")
                if text.strip():  # 空のファイルは「項目なし」（今の読み関数と同じ）
                    up = json.loads(text)
                    items = up.get("upper") if isinstance(up, dict) else None
                    if not isinstance(items, list):
                        raise ValueError("upper.json has no list")
                    out.uppers[name] = [i for i in items if isinstance(i, dict)]
                uppers_ok.add(name)
            except (OSError, ValueError):
                bad_uppers.add(name)
    out.unreadable_metas = frozenset(bad_metas)
    out.unreadable_uppers = frozenset(bad_uppers)
    out.upper_datasets = frozenset(uppers_ok)
    return out


def make_backfill_reader(root: Path) -> bf.InputsReader:
    async def read() -> bf.BackfillInputs:
        return await asyncio.to_thread(read_inputs, Path(root))

    return read


class BackfillBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    apply: bool = False


def register_backfill(
    app: FastAPI, cfg: Settings | None = None, *, write_auth: Sequence[Any] = ()
) -> None:
    def _client(request: Request) -> Any:
        client = getattr(request.app.state, "client", None)
        if client is None:
            raise HTTPException(503, "store is not available")
        return client

    @app.post("/api/records/backfill", dependencies=list(write_auth))
    async def records_backfill(request: Request, body: BackfillBody | None = None) -> JSONResponse:
        root = getattr(cfg, "registry_root", None) if cfg is not None else None
        if root is None:
            raise HTTPException(503, "registry is not available")
        confirmer = record_tickets.confirmer(bool(getattr(cfg, "single_user", True)))
        try:
            out = await bf.run(
                _client(request),
                make_backfill_reader(root),
                apply=bool(body and body.apply),
                confirmer=confirmer,
            )
        except HTTPException:
            raise
        except bf.NotReady as exc:
            raise HTTPException(409, "the first copy is not done yet") from exc
        except bf.WrongRegistry as exc:
            raise HTTPException(
                409,
                "registry の場所が違うようです。何も書いていません",
            ) from exc
        except bf.ConfirmerMismatch as exc:
            raise HTTPException(409, "確かめる人が、最初の実行と違います") from exc
        except Exception as exc:
            # 例外の文字列・パスは返さず、ログにも載せない（型の名前だけ）
            logger.warning("records backfill failed: %s", type(exc).__name__)
            raise HTTPException(502, "records backfill failed") from exc
        return JSONResponse(out)


# ---------------------------------------------------------------------------
# CLI


async def _run_cli(registry: Path, store_url: str, *, apply: bool, server: bool) -> dict[str, Any]:
    from asterism.oxigraph_client import OxigraphClient, OxigraphConfig

    async with OxigraphClient(OxigraphConfig(base_url=store_url)) as client:
        return await bf.run(
            client,
            make_backfill_reader(registry),
            apply=apply,
            confirmer=record_tickets.confirmer(not server),
        )


def _main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="asterism-records-backfill",
        description=(
            "Add records to things that existed before the record model, from the traces of the "
            "time. Default is a preview (writes nothing); --apply writes to the records graph "
            "only. Never run automatically."
        ),
    )
    p.add_argument("--registry", type=Path, required=True, help="Registry root directory.")
    p.add_argument("--store", required=True, help="Inner store URL (e.g. http://127.0.0.1:7878).")
    p.add_argument("--apply", action="store_true", help="Write (default: preview only).")
    who = p.add_mutually_exclusive_group(required=True)
    who.add_argument("--desktop", action="store_true", help="The confirmer is the desktop user.")
    who.add_argument(
        "--server", action="store_true", help="The confirmer is the server key holder."
    )
    args = p.parse_args(argv)
    try:
        out = asyncio.run(_run_cli(args.registry, args.store, apply=args.apply, server=args.server))
    except bf.NotReady:
        print("the first copy is not done yet", file=sys.stderr)
        return 2
    except bf.WrongRegistry:
        print("registry の場所が違うようです。何も書いていません", file=sys.stderr)
        return 2
    except bf.ConfirmerMismatch:
        print(
            "確かめる人が、最初の実行と違います (--desktop / --server を揃えてください)",
            file=sys.stderr,
        )
        return 2
    except Exception as exc:
        print(f"records backfill failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0
