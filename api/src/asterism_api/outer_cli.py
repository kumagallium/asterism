# ruff: noqa: RUF001, E501
"""``asterism-outer``: 外側のストアの検査と作り直しの道具（ADR ``proposal-confirmation-model.md``）。

アプリを止めたまま（または別のプロセスで）、内側から外側を作る・保つ。サブコマンド:

* ``check``   — 食い違い・遅れ・漏れを数えて返す（読むだけ）。0 でなければ終了コードは 1
* ``sync``    — 遅れている分だけ外側へ合わせる
* ``rebuild`` — 外側を、在るべき姿へ全部合わせ直す（外側を空にしてからではなく、違う所を直す）

内側・外側の URL は ``--inner-url``／``--outer-url``（なければ ``ASTERISM_INNER_STORE_URL``・
``CSV2RDF_OXIGRAPH_URL``・``ASTERISM_OUTER_STORE_URL``）。ハブの設定は ``--registry``
（``CSV2RDF_REGISTRY_ROOT``）から読む。巨大なストアでは、アプリを上げる前にこれで外側を作っておける。

**アプリが動いている間は、この道具でなく ``/api/outer/*`` の口を使う。** 2 つのプロセスが同時に
全部を作ると、両方が失敗する（走らせ直せば直る）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from asterism.outer_mirror import OuterIO, OuterMirror
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from asterism.store_copy import OuterStoreWriter
from asterism.store_outer import OuterStore
from asterism.store_role import verify_stores

from asterism_api.main import make_outer_hub_builder


def _env(*names: str) -> str | None:
    for n in names:
        v = (os.environ.get(n) or "").strip()
        if v:
            return v
    return None


async def _run(args: argparse.Namespace) -> int:
    inner_url = args.inner_url or _env("ASTERISM_INNER_STORE_URL", "CSV2RDF_OXIGRAPH_URL")
    outer_url = args.outer_url or _env("ASTERISM_OUTER_STORE_URL")
    if not inner_url or not outer_url:
        print("内側と外側の URL が要ります（--inner-url / --outer-url）", file=sys.stderr)
        return 2
    registry = Path(args.registry or _env("CSV2RDF_REGISTRY_ROOT") or "registry")
    await verify_stores(inner_url, outer_url)  # 取り違えを、書く前に止める
    inner = OxigraphClient(OxigraphConfig(base_url=inner_url))
    reader = OxigraphClient(OxigraphConfig(base_url=outer_url))
    writer = OxigraphClient(OxigraphConfig(base_url=outer_url))
    try:
        mirror = OuterMirror(
            inner,
            OuterIO(OuterStore.wrap(reader), OuterStoreWriter.wrap(writer)),
            hub_builder=make_outer_hub_builder(registry),
        )
        if args.command == "check":
            rep = await mirror.check(deep=not args.shallow)
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0 if rep["mismatch"] == 0 else 1
        if args.command == "sync":
            res = await mirror.sync(deep=True)
        else:
            res = await mirror.rebuild()
        print(json.dumps(res.as_dict(), ensure_ascii=False, indent=2))
        return 0
    finally:
        for c in (inner, reader, writer):
            await c.aclose()


def _main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="asterism-outer", description=__doc__)
    p.add_argument("command", choices=["check", "sync", "rebuild"])
    p.add_argument("--inner-url")
    p.add_argument("--outer-url")
    p.add_argument("--registry")
    p.add_argument("--shallow", action="store_true", help="check: 印だけで見る（中身は読まない）")
    return asyncio.run(_run(p.parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(_main())
