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
import json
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


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def read_inputs(root: Path) -> bf.BackfillInputs:
    """registry のファイルを厳密に読む（書かない）。同期。"""
    root = Path(root)
    out = bf.BackfillInputs()
    shared = root / "vocab-shared"
    # 台帳
    kdir = shared / "knowledge"
    if kdir.is_dir():
        for path in sorted(kdir.glob("*.json")):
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
    cdir = shared / "chat"
    bad_chats: set[str] = set()
    if cdir.is_dir():
        for path in sorted(cdir.glob("*.json")):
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
    if tpath.is_file():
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
    if root.is_dir():
        for child in sorted(root.iterdir()):
            if (
                not child.is_dir()
                or child.name.startswith(("_", "."))
                or child.name == "vocab-shared"
            ):
                continue
            mpath = child / "meta.json"
            if mpath.is_file():
                try:
                    meta = _load_json(mpath)
                    if not isinstance(meta, dict):
                        raise ValueError("meta.json is not an object")
                    out.metas[child.name] = meta
                except (OSError, ValueError):
                    bad_metas.add(child.name)
            upath = child / "upper.json"
            if upath.is_file():
                try:
                    text = upath.read_text(encoding="utf-8")
                    if text.strip():  # 空のファイルは「項目なし」（今の読み関数と同じ）
                        up = json.loads(text)
                        items = up.get("upper") if isinstance(up, dict) else None
                        if not isinstance(items, list):
                            raise ValueError("upper.json has no list")
                        out.uppers[child.name] = [i for i in items if isinstance(i, dict)]
                except (OSError, ValueError):
                    bad_uppers.add(child.name)
    out.unreadable_metas = frozenset(bad_metas)
    out.unreadable_uppers = frozenset(bad_uppers)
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
            raise HTTPException(409, f"the first copy is not done yet: {exc}") from exc
        except Exception as exc:
            import logging

            logging.getLogger(__name__).warning("records backfill failed", exc_info=True)
            raise HTTPException(502, f"records backfill failed: {exc}") from exc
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
    p.add_argument(
        "--server",
        action="store_true",
        help="Confirmer is the key holder of a server (default: the local user of the desktop).",
    )
    args = p.parse_args(argv)
    try:
        out = asyncio.run(_run_cli(args.registry, args.store, apply=args.apply, server=args.server))
    except bf.NotReady as exc:
        print(f"the first copy is not done yet: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0
