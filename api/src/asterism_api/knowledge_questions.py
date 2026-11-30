"""取り込み元の「答えられる問い」を読む口（PR「問いの入口」）。

* ``GET /api/knowledge-questions?lang=ja|en`` — チャットの ``ask_ledger`` が答えられる取り込み元
  （取り下げ・削除した写し・壊れた台帳は飛ばす）ごとに、台帳の見せる関係（未確認も）から機械で
  数えた問いの全件 ``{total, sources: [{source, title, total, questions}]}``。

``/api/sky`` の欄は増やさない（欄の集合を完全一致で固定するテストがある）ので、別の口で渡す。
問いの数え方・並びは取り込みの結果の「答えられる問い」（``knowledge_import._questions``）と同じ
（:func:`asterism.ledger_answer.ledger_questions` の全件・切らない）。読むだけ（台帳もストアも
書き換えない・走っている作業があっても読める・AI は呼ばない）。出す側（MCP）からは import しない。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from asterism import ledger_answer
from asterism.themes import knowledge_tool_name
from fastapi import FastAPI, Query

from asterism_api import registry

logger = logging.getLogger(__name__)

__all__ = ["questions_of_sources", "register_knowledge_questions_routes"]


def _stored_slug(ledger: dict[str, Any], term_id: str) -> str | None:
    """台帳の ``stored_terms`` で、その語がストアに置かれていれば slug。"""
    stored = ledger.get("stored_terms")
    if not isinstance(stored, dict):
        return None
    v = stored.get(term_id)
    slug = v.get("slug") if isinstance(v, dict) else None
    return slug if isinstance(slug, str) and slug else None


def questions_of_sources(root: Path, lang: str) -> dict[str, Any]:
    """全部の取り込み元の問い（ブロッキング・読むだけ）。1 つの取り込み元が読めなくても
    ほかは返す。"""
    out: list[dict[str, Any]] = []
    for source, ledger, copy in ledger_answer.find_ledgers(root):
        try:
            items = ledger_answer.ledger_questions(ledger, copy, lang=lang)
            meta = registry.load_meta(root, str(ledger.get("dataset_id") or "")) or {}
            ks = meta.get("knowledge_source")
            title = ks.get("title") if isinstance(ks, dict) else None
            questions: list[dict[str, Any]] = []
            for q in items:
                row = dict(q)
                slug = _stored_slug(ledger, str(q["term"]["id"]))
                if slug:
                    row["store_name"] = knowledge_tool_name(slug, q["op"], q.get("direction"))
                questions.append(row)
        except Exception:  # 台帳の中身が壊れていても、その取り込み元だけ飛ばす
            logger.warning("knowledge questions: ledger unreadable: %s", source, exc_info=True)
            continue
        out.append(
            {
                "source": source,
                "title": title if isinstance(title, str) and title else source,
                "total": len(questions),
                "questions": questions,
            }
        )
    return {"total": sum(s["total"] for s in out), "sources": out}


def register_knowledge_questions_routes(
    app: FastAPI,
    cfg: Any,
    *,
    write_auth: Sequence[Any] = (),
) -> None:
    """読む口を登録する（``register_knowledge_import_routes`` の後）。認可は
    ``…/relations`` の読む口と同じ。"""
    deps = list(write_auth)
    root: Path = cfg.registry_root

    @app.get("/api/knowledge-questions", dependencies=deps)
    async def knowledge_questions(lang: str = Query("ja")) -> dict[str, Any]:
        """取り込み元ごとの答えられる問い（台帳の見せる関係の全部から数える）。"""
        lang = "en" if lang == "en" else "ja"
        return await asyncio.to_thread(questions_of_sources, root, lang)
