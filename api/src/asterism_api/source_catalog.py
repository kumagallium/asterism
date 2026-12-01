"""取り込み元の目録 — 設定の「説明の部分」だけを行にする（S0・ADR ``source-catalog.md``）。

設計 = AI for Science 側 ``design.md`` §24.3。1 行 = 登録した MCP サーバ 1 つ。行に出すのは
名前・有効か・transport の種類・家か・読み方・道具の役・読める種類・受け取る種類だけ。

**起動コマンド（``command``・``args``・``env``・``cwd``）と ``url`` は行に入れない。** 行は
ストア（:mod:`asterism.source_store`）と MCP（``list_sources``）に出る。起動コマンドの正本は
設定（``appdata/settings.json``）のままで、書けるのは画面だけ、も変えない。

行の ``name`` は設定のサーバ名そのまま。``meta.knowledge_source.name``・
``knowledge_sources.json`` のキー・``source_origins[].home.server`` と同じ値で突き合わせる。
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from pathlib import Path
from typing import Any

from asterism import operation_catalog, source_store
from asterism.outer_mirror import OuterWithdrawError

from asterism_api import appdata
from asterism_api.mcp_client import (
    SourceProvider,
    parse_servers,
    parse_source_home,
    parse_source_provider,
    send_originals_enabled,
)

logger = logging.getLogger(__name__)

#: 行に出してよい欄（これ以外を足すときは、秘密・環境の情報でないことを確かめる）。
ROW_FIELDS = ("name", "enabled", "transport", "is_home", "reading", "roles", "gives", "takes")

#: 読み方。今は「写す」だけ（置いたまま問う道は V1）。
READING_COPY = "copy"

_ROLE_ORDER = ("list", "get", "knowledge", "add")


def provider_for(settings: dict[str, Any], server: str) -> SourceProvider:
    """そのサーバの道具の役（``mcpServers.<名前>.roles``。無ければ共通の ``sourceProvider``）。
    呼び口（``McpServerRegistry.provider``）と同じ関数で引く。"""
    return parse_source_provider(settings, server)


def describe(settings: dict[str, Any]) -> list[dict[str, Any]]:
    """設定 → 行（純関数）。読めなかった設定（``invalid``）のサーバは行にしない。"""
    servers, _bad = parse_servers(settings)
    home = parse_source_home(settings)
    send = send_originals_enabled(settings)
    op_of = operation_catalog.roles()
    rows: list[dict[str, Any]] = []
    for name in sorted(servers):
        cfg = servers[name]
        provider = provider_for(settings, name)
        is_home = name == home
        roles = []
        for role in _ROLE_ORDER:
            tool = getattr(provider, role)
            if not tool:
                continue
            if role == "add" and not is_home:
                continue  # 書く道（add）の相手は家だけ
            if not source_store.TOOL_RE.match(tool):
                # 道具の名前に見えない値（パス・URL・長い文など）は行に出さない
                logger.warning(
                    "source catalog: role %s of %s is not listed (odd tool name)", role, name
                )
                continue
            roles.append({"role": role, "tool": tool, "operation": op_of[role]})
        have = {r["role"] for r in roles}
        gives = []
        if {"list", "get"} <= have:
            gives.append("file")
        if "knowledge" in have:
            gives.append("knowledge_bundle")
        # 受け取るのは、家が有効で・add があり・送りが切られていないときだけ
        takes = ["table_original"] if "add" in have and send and cfg.enabled else []
        rows.append(
            {
                "name": name,
                "enabled": cfg.enabled,
                "transport": cfg.transport,
                "is_home": is_home,
                "reading": READING_COPY,
                "roles": roles,
                "gives": gives,
                "takes": takes,
            }
        )
    return rows


def describe_root(appdata_root: Path) -> list[dict[str, Any]]:
    return describe(appdata.read_settings(appdata_root))


async def project(client: Any, appdata_root: Path, *, at: str) -> bool:
    """今の設定の行をストアに写す（まるごと置き換え）。書いたら真。失敗しても投げない
    （設定の保存・起動を、目録の写しで止めない）。"""
    # 直列にする: 設定の保存が並んだとき、古い設定の写しが後から着地しないように。
    # 設定は錠の中で読む（待っている間に保存された分も拾う）。
    async with _lock():
        try:
            return await source_store.replace(client, describe_root(appdata_root), at=at)
        except OuterWithdrawError:
            # 設定の保存に付いて走る写しだけ握る。外側から外せなければ内側も変えていない（外側が先）
            # ので、食い違わない。設定の保存は成功のまま、次の写し・起動が直す（ADR §13.7 W3）
            logger.warning("source catalog projection skipped: outer store unreachable")
            return False
        except Exception:
            logger.warning("source catalog projection failed (continuing)", exc_info=True)
            return False


_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _LOCKS.get(loop)
    if lock is None:
        lock = _LOCKS[loop] = asyncio.Lock()
    return lock
