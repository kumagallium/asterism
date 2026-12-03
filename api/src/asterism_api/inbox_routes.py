# ruff: noqa: E501
"""提案を届ける口（``POST /api/inbox/rows``・P0 Step 4b・契約 §2.3・§8.6 D7）。

MCP の書き込み（``append_rows``・``resync_rows``）は、ストアのクライアントもアプリの鍵も持たない。
この受け口を呼ぶだけ。取り込み・公開・回の記録（Step 2 のまとまり）は、**この受け口が**書く。

* 受けるのは決まった形だけ（``op``・``dataset_id``・行の束。余計な欄は断る）。送り手は自己申告
  （確かめは作らない）。届く物は「提案」で、P0 は今の動きのまま（通るかを決まりか人が決めるのは P2）。
* 鍵なしで開くのは、**単一ユーザーの形で、loopback から来た要求だけ**。サーバの形は鍵が要る（D7）。
* 動きは今までの ``append_rows``／``resync_rows`` と同じ（戻りの形も同じ。失敗も ``{dataset_id, error, status}``）。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

import httpx
from asterism import record_store, records
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, ValidationError

from asterism_api import registry

if TYPE_CHECKING:
    from asterism_api.main import Settings

logger = logging.getLogger(__name__)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


class InboxRowsBody(BaseModel):
    """提案の形（決まった形だけ）。``append`` は ``file_name``＋``rows``（＋``child_files``）、
    ``resync`` は ``files``。"""

    model_config = ConfigDict(extra="forbid")

    op: Literal["append", "resync"]
    dataset_id: str
    file_name: str | None = None
    rows: list[dict[str, Any]] | None = None
    child_files: dict[str, list[dict[str, Any]]] | None = None
    files: dict[str, list[dict[str, Any]]] | None = None
    #: 送り手の自己申告（確かめは作らない）
    sender: str | None = None


def _valid_id(dataset_id: str) -> bool:
    """id は URL に埋めるので、registry の id 形（[a-z0-9-]）以外は断る。"""
    return registry.is_valid_dataset_id(dataset_id)


def _detail_of(res: httpx.Response) -> Any:
    try:
        d = res.json().get("detail")
    except Exception:
        return res.text[:300]
    if isinstance(d, dict) and isinstance(d.get("message"), str) and not d.get("issues"):
        return d["message"]
    return d if d is not None else res.text[:300]


def register_inbox(app: FastAPI, cfg: Settings) -> None:
    def _gate(request: Request, authorization: str | None, x_asterism_token: str | None) -> None:
        host = request.client.host if request.client else ""
        if cfg.single_user and host in _LOOPBACK_HOSTS:
            return  # 単一ユーザーの形で、loopback から来た要求だけが、鍵なしで通る
        from asterism_api.main import _write_credential_ok

        if not cfg.api_token:
            raise HTTPException(
                503,
                "利用許可コード (管理者が設定する API token) が未設定のため、この操作はできません",
            )
        if not _write_credential_ok(cfg, authorization, x_asterism_token):
            raise HTTPException(401, "利用許可コードが違います")

    @app.post("/api/inbox/rows")
    async def inbox_rows(
        request: Request,
        authorization: str | None = Header(default=None),
        x_asterism_token: str | None = Header(default=None),
    ) -> JSONResponse:
        _gate(request, authorization, x_asterism_token)
        # 本文の大きさに上限（既存の /append と同じ上限）。読む前に宣言の大きさで断り、読んだあとも測る
        from asterism_api.main import _MAX_UPLOAD_BYTES

        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > _MAX_UPLOAD_BYTES:
            raise HTTPException(413, f"body is {declared} bytes, over the {_MAX_UPLOAD_BYTES} limit")
        raw = await request.body()
        if len(raw) > _MAX_UPLOAD_BYTES:
            raise HTTPException(413, f"body is {len(raw)} bytes, over the {_MAX_UPLOAD_BYTES} limit")
        try:
            body = InboxRowsBody.model_validate_json(raw)
        except ValidationError as exc:
            return JSONResponse({"detail": exc.errors(include_url=False, include_context=False, include_input=False)}, status_code=422)
        if body.op == "append":
            return JSONResponse(await _append(app, cfg, body))
        return JSONResponse(await _resync(app, cfg, body))


def _code_of(res: httpx.Response) -> str | None:
    """HTTP の失敗の ``detail.code``（``dataset.busy`` など）。無ければ ``None``。"""
    try:
        d = res.json().get("detail")
    except Exception:
        return None
    code = d.get("code") if isinstance(d, dict) else None
    return code if isinstance(code, str) else None


def _fail(dataset_id: str, status: int, detail: Any, code: str | None = None) -> dict[str, Any]:
    if not isinstance(detail, str):
        issues = detail.get("issues") if isinstance(detail, dict) else None
        detail = (
            "; ".join(str(i) for i in issues)
            if issues
            else json.dumps(detail, ensure_ascii=False)
        )
    out: dict[str, Any] = {"dataset_id": dataset_id, "error": detail, "status": status}
    if code is not None:
        out["code"] = code  # 機械の呼び手が見分ける（例: ``dataset.busy`` は押し直せば通る）
    return out


async def _append(app: FastAPI, cfg: Settings, body: InboxRowsBody) -> dict[str, Any]:
    # Imported here: main.py is large and imports this package's siblings.
    from asterism_api.main import AppendError, _append_batch_to_dataset, _log_job

    dataset_id = body.dataset_id
    if not _valid_id(dataset_id):
        return _fail(dataset_id, 400, f"invalid dataset id {dataset_id!r}")
    if not body.file_name or body.rows is None:
        return _fail(dataset_id, 400, "append needs file_name and rows")
    files: list[tuple[str, list[dict[str, Any]]]] = [(body.file_name, body.rows)]
    files.extend((body.child_files or {}).items())
    lowered = [n.lower() for n, _ in files]
    if len(set(lowered)) != len(lowered):
        return _fail(dataset_id, 400, "file_name and child_files must name different files")
    for name, rows in files:
        if not name.lower().endswith(".json"):
            return _fail(dataset_id, 400, f"file name {name!r} must end with .json")
        if not rows:
            return _fail(dataset_id, 400, f"{name!r} has no rows to append")
    batch = [
        (name, json.dumps(rows, ensure_ascii=False, indent=2).encode("utf-8"))
        for name, rows in files
    ]
    names = ", ".join(name for name, _ in batch)
    try:
        result = await _append_batch_to_dataset(
            cfg.registry_root,
            app.state.client,
            dataset_id,
            batch,
            rebuilder=getattr(app.state, "crosswalk_rebuilder", None),
        )
    except AppendError as exc:
        _log_job(
            cfg,
            {
                "kind": "append",
                "dataset_id": dataset_id,
                "file": names,
                "status": "error",
                "error": exc.detail,
                "ended_at": datetime.now(UTC).isoformat(),
            },
        )
        return _fail(dataset_id, exc.status, exc.detail, exc.code)
    # 記録: まとまりだけ（送り手は自己申告・確かめは作らない）
    await record_store.try_record_batch(
        app.state.client,
        entry=records.ENTRY_OUTSIDE,
        batch_key=f"append:{dataset_id}:{result.get('append_seq')}",
        sender=(records.AGENT_UNKNOWN, body.sender or "unknown"),
        self_reported=True,
        round_kind=records.ROUND_APPEND,
        count=result.get("triples_in_batch"),
    )
    _log_job(
        cfg,
        {
            "kind": "append",
            "dataset_id": dataset_id,
            "file": names,
            "status": "ok",
            "triples_in_batch": result["triples_in_batch"],
            "append_seq": result["append_seq"],
            "ended_at": datetime.now(UTC).isoformat(),
        },
    )
    return {
        k: result.get(k)
        for k in (
            "dataset_id",
            "live_graph",
            "triples_in_batch",
            "append_seq",
            "idempotent_replay",
            "advisories",
        )
    }


async def _resync(app: FastAPI, cfg: Settings, body: InboxRowsBody) -> dict[str, Any]:
    from asterism_api.chat_attach import make_http

    dataset_id = body.dataset_id
    files = body.files or {}
    if not _valid_id(dataset_id):
        return _fail(dataset_id, 400, f"invalid dataset id {dataset_id!r}")
    if not files:
        return _fail(dataset_id, 400, "files must name at least one .json source")
    lowered = [n.lower() for n in files]
    if len(set(lowered)) != len(lowered):
        return _fail(dataset_id, 400, "files must name different files")
    for name in files:
        if not name.lower().endswith(".json"):
            return _fail(dataset_id, 400, f"file name {name!r} must end with .json")
    if not any(files.values()):
        return _fail(dataset_id, 400, "every file is empty; refusing to empty a published dataset")
    data = registry.load_dataset(cfg.registry_root, dataset_id)
    if data is None:
        return _fail(dataset_id, 404, f"dataset {dataset_id!r} not found")
    meta = data["meta"]
    if not meta.get("promoted"):
        return _fail(
            dataset_id,
            409,
            "publish the dataset first; the first design is approved by a person "
            "in the app (attach a file in the chat)",
        )
    if meta.get("status") in ("retracted", "deleted"):
        return _fail(dataset_id, 409, f"dataset is {meta.get('status')}; reinstate it before resyncing")
    upload = [
        (
            "files",
            (
                name,
                json.dumps(rows, ensure_ascii=False, indent=2).encode("utf-8"),
                "application/json",
            ),
        )
        for name, rows in files.items()
    ]

    async def run() -> dict[str, Any]:
        # ingest → 再確認 → promote を 1 つにまとめる（待ち手が消えても公開まで走る）
        # 記録の札: 上げ直しは人の確認なしで入る取り込み（機械の札）。札の ID を内部の呼びが運ぶ。
        # アプリの鍵は、この受け口の中で内部の呼びに使うだけ（MCP の道具は持たない）。
        async with contextlib.AsyncExitStack() as stack:
            ticket = await stack.enter_async_context(
                record_store.machine_ticket(
                    app.state.client,
                    records.ENTRY_OUTSIDE,
                    origin=records.ORIGIN_UNREVIEWED_SOURCE,
                )
            )
            http = await stack.enter_async_context(
                make_http(app, cfg.api_token, {}, ticket=ticket)
            )
            res = await http.post(f"/api/datasets/{dataset_id}/ingest", files=upload)
            if res.status_code != 202:
                return _fail(dataset_id, res.status_code, _detail_of(res), _code_of(res))
            job = app.state.jobs.get(res.json()["job_id"])
            if job is None or job.task is None:
                return _fail(dataset_id, 500, "ingest job not found")
            with contextlib.suppress(Exception):  # job.status / job.error carry the cause
                await asyncio.shield(job.task)
            if job.status != "done":
                return _fail(dataset_id, 500, f"ingest {job.status}: {job.error}")
            triples = (job.result or {}).get("triple_count")
            # ingest が長いあいだに retract されうる
            now = registry.load_dataset(cfg.registry_root, dataset_id)
            if now is None or (now["meta"].get("status") in ("retracted", "deleted")):
                return {
                    "dataset_id": dataset_id,
                    "error": "取り込み中に引用対象から外されたため公開しませんでした",
                    "status": 409,
                    "ingested": True,
                    "promoted": False,
                }
            res = await http.post(f"/api/datasets/{dataset_id}/promote")
            if res.status_code != 200:
                return {
                    **_fail(dataset_id, res.status_code, _detail_of(res), _code_of(res)),
                    "ingested": True,
                    "promoted": False,
                    "hint": (
                        "ingest は終わっている。"
                        f"POST /api/datasets/{dataset_id}/promote を手で呼ぶか、"
                        "resync_rows をもう一度"
                    ),
                }
            promoted = res.json()
        await record_store.try_record_batch(
            app.state.client,
            entry=records.ENTRY_OUTSIDE,
            batch_key=f"resync:{dataset_id}:{promoted.get('live_graph')}",
            sender=(records.AGENT_UNKNOWN, body.sender or "unknown"),
            self_reported=True,
            round_kind=records.ROUND_RESYNC,
            count=triples,
        )
        return {
            "dataset_id": dataset_id,
            "version": promoted.get("live_graph"),
            "triples": triples,
            "promoted": True,
        }

    # 待ち手（MCP 呼び出し）がキャンセルされても、取り込みと公開は最後まで走る
    task = asyncio.create_task(run())
    return await asyncio.shield(task)
