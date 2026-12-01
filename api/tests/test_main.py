"""FastAPI surface tests.

We start the app with ``start_watcher=False`` and an injected mock
OxigraphClient so the test stays inside a single process and doesn't touch
the filesystem outside ``tmp_path``.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import httpx
import pytest
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from fastapi.testclient import TestClient

from asterism_api.main import Settings, build_app

# Mutating + raw-SPARQL routes are token-gated (fail-closed). The integration
# tests configure a token and send it by default via TestClient(app, headers=_AUTH).
_TEST_TOKEN = "test-token"
_AUTH = {"X-Asterism-Token": _TEST_TOKEN}


def _settings(tmp: Path) -> Settings:
    env = {
        "CSV2RDF_DROP_ROOT": str(tmp / "csv"),
        "CSV2RDF_RDF_ROOT": str(tmp / "rdf"),
        "CSV2RDF_ERROR_ROOT": str(tmp / "errors"),
        "CSV2RDF_JOBS_LOG": str(tmp / "jobs.jsonl"),
        "CSV2RDF_REGISTRY_ROOT": str(tmp / "registry"),
        "CSV2RDF_OXIGRAPH_URL": "http://test",
        "CSV2RDF_SETTLE_S": "0.0",
    }
    s = Settings(env)
    # The raw-SPARQL escape now defaults CLOSED (safe-by-default for a sensitive
    # store). These integration tests exercise the relay, so enable it
    # explicitly here; the default-closed behaviour is unit-tested in
    # ingest/tests/test_exposure.py and test_sparql_disabled_returns_403.
    s.expose_raw_sparql = True
    # Token-gated routes are fail-closed when this is None; configure it so the
    # integration tests (which send _AUTH) can reach the handlers.
    s.api_token = _TEST_TOKEN
    return s


def _mock_client(handler) -> OxigraphClient:
    inner = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    )
    return OxigraphClient(OxigraphConfig(base_url="http://test"), client=inner)


@pytest.fixture
def healthy_client() -> OxigraphClient:
    def handler(request: httpx.Request) -> httpx.Response:
        # Used by /health (ASK) and POST /store; both succeed.
        if request.url.path == "/query":
            return httpx.Response(
                200,
                text=json.dumps({"head": {}, "boolean": True}),
                headers={"content-type": "application/sparql-results+json"},
            )
        return httpx.Response(204)

    return _mock_client(handler)


@pytest.fixture
def unreachable_client() -> OxigraphClient:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    return _mock_client(handler)


def test_health_ok(tmp_path: Path, healthy_client: OxigraphClient) -> None:
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.get("/health")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok"
        assert body["oxigraph"] is True


def test_health_degraded_when_oxigraph_unreachable(
    tmp_path: Path, unreachable_client: OxigraphClient
) -> None:
    app = build_app(
        _settings(tmp_path), oxigraph_client=unreachable_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.get("/health")
        assert r.status_code == 503
        body = r.json()
        assert body["status"] == "degraded"
        assert body["oxigraph"] is False


def test_upload_writes_to_drop_dir(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/upload/papers",
            files={"file": ("hello.csv", b"SID,DOI\n1,10.x\n", "text/csv")},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["kind"] == "papers"
        assert body["queued"] is True

    dest = tmp_path / "csv" / "papers" / "hello.csv"
    assert dest.exists()
    assert dest.read_bytes() == b"SID,DOI\n1,10.x\n"
    # No leftover .tmp
    assert not dest.with_suffix(".csv.tmp").exists()


def test_upload_rejects_bad_kind(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/upload/junk",
            files={"file": ("x.csv", b"a,b\n", "text/csv")},
        )
        assert r.status_code == 400


def test_upload_rejects_unsafe_filename(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/upload/papers",
            files={"file": ("../etc/passwd.csv", b"x\n", "text/csv")},
        )
        assert r.status_code == 400


def test_upload_rejects_non_csv_suffix(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/upload/papers",
            files={"file": ("notes.txt", b"x\n", "text/plain")},
        )
        assert r.status_code == 400


def test_upload_enforces_byte_cap(
    tmp_path: Path, healthy_client: OxigraphClient, monkeypatch
) -> None:
    """A file larger than the cap is rejected with 413 and leaves no partial."""
    import asterism_api.main as main_mod

    monkeypatch.setattr(main_mod, "_MAX_UPLOAD_BYTES", 16)
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/upload/papers",
            files={"file": ("big.csv", b"x" * 64, "text/csv")},
        )
        assert r.status_code == 413
    papers = tmp_path / "csv" / "papers"
    assert not (papers / "big.csv").exists()
    assert not (papers / "big.csv.tmp").exists()  # partial cleaned up


def test_jobs_returns_recent(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    s = _settings(tmp_path)
    s.jobs_log.parent.mkdir(parents=True, exist_ok=True)
    s.jobs_log.write_text(
        json.dumps({"kind": "papers", "status": "ok", "rows_in": 1}) + "\n"
        + json.dumps({"kind": "samples", "status": "ok", "rows_in": 2}) + "\n",
        encoding="utf-8",
    )
    app = build_app(s, oxigraph_client=healthy_client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.get("/jobs", params={"limit": 1})
        assert r.status_code == 200
        body = r.json()
        assert body["count"] == 1
        assert body["jobs"][0]["kind"] == "samples"


def test_jobs_rejects_invalid_limit(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.get("/jobs", params={"limit": 0})
        assert r.status_code == 400


# ----------------------------------------------------------------------------
# Phase 4 (M0): /api/inspect — step0 structure inspection, no LLM
# ----------------------------------------------------------------------------


def test_inspect_returns_markdown(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/inspect",
            files={"files": ("samples.csv", b"SID,sample_id\n1,10\n1,11\n2,10\n", "text/csv")},
        )
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/markdown")
        body = r.text
        assert "## CSV: samples.csv" in body
        assert "sample_id" in body


def test_inspect_json_returns_markdown(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """#19: /api/inspect dispatches a .json upload to the JSON inspector."""
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/inspect",
            files={
                "files": (
                    "mp.json",
                    b'[{"mp_id":"mp-1","structure":{"spacegroup":"Fm-3m"}}]',
                    "application/json",
                )
            },
        )
        assert r.status_code == 200, r.text
        body = r.text
        assert "## JSON: mp.json" in body
        assert "iterator `$[*]`" in body
        # nested object surfaces as a dot-path leaf usable as an rml:reference
        assert "`structure.spacegroup`" in body


def test_inspect_rejects_unsupported_source_extension(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    # .txt/.dat/.asc are tabular now (ADR source-dialect.md); .md is still not a source.
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/inspect",
            files={"files": ("notes.md", b"hello\n", "text/plain")},
        )
        assert r.status_code == 400


def test_inspect_multi_csv_with_fk(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/inspect",
            params={"fk": "SID"},
            files=[
                ("files", ("papers.csv", b"SID,DOI\n1,10.1/a\n2,10.2/b\n", "text/csv")),
                ("files", ("samples.csv", b"SID,sample_id\n1,10\n2,11\n", "text/csv")),
            ],
        )
        assert r.status_code == 200
        body = r.text
        assert "## CSV: papers.csv" in body
        assert "## CSV: samples.csv" in body


def test_inspect_neutralizes_path_traversal_filename(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    # A traversal-shaped name is reduced to its basename (the same neutralization
    # documents get) — the file can only ever land inside the temp dir.
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/inspect",
            files={"files": ("../../etc/passwd.csv", b"a,b\n1,2\n", "text/csv")},
        )
        assert r.status_code == 200
        assert r.headers["X-Asterism-Source-Names"] == "passwd.csv"
        assert "## CSV: passwd.csv" in r.text


# ----------------------------------------------------------------------------
# Phase 4 (M1a): /api/propose + SSE job stream — mock LLM, no API key
# ----------------------------------------------------------------------------


class _MockLLM:
    """Records the prompts and returns canned proposal text (no network)."""

    def __init__(self, captured: dict[str, object], key: str | None) -> None:
        self.captured = captured
        self.key = key

    def complete(self, system_prompt: str, user_message: str) -> str:
        self.captured["system"] = system_prompt
        self.captured["user"] = user_message
        self.captured["key"] = self.key
        return "## Proposed schema\n\nMOCK PROPOSAL for the uploaded CSV."


def _parse_sse(text: str) -> list[tuple[str, dict]]:
    """Parse an SSE response body into (event_name, data_dict) pairs."""
    events: list[tuple[str, dict]] = []
    name = ""
    for line in text.splitlines():
        if line.startswith("event:"):
            name = line[len("event:"):].strip()
        elif line.startswith("data:"):
            payload = line[len("data:"):].strip()
            events.append((name, json.loads(payload) if payload else {}))
    return events


def test_propose_starts_job_and_streams_done(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    captured: dict[str, object] = {}
    app = build_app(
        _settings(tmp_path),
        oxigraph_client=healthy_client,
        start_watcher=False,
        llm_factory=lambda key: _MockLLM(captured, key),
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/propose",
            # autocorrect=0 → plain single-shot propose (the self-correction loop has its
            # own tests in test_design_loop.py); this test pins the base propose + SSE.
            params={"fk": "SID", "autocorrect": 0},
            data={"domain": "thermoelectric measurement curves; PROV-O; no bnodes"},
            files={"files": ("samples.csv", b"SID,sample_id\n1,10\n1,11\n2,10\n", "text/csv")},
            headers={"X-API-Key": "sk-user-test"},
        )
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        assert job_id

        stream = client.get(f"/api/jobs/{job_id}/stream")
        assert stream.status_code == 200
        assert stream.headers["content-type"].startswith("text/event-stream")
        events = _parse_sse(stream.text)
        names = [n for n, _ in events]
        assert "started" in names
        assert "done" in names
        done_payload = next(d for n, d in events if n == "done")
        assert "MOCK PROPOSAL" in done_payload["result"]["proposal_md"]

    # D7: the user-brought key reached the LLM client for this run...
    assert captured["key"] == "sk-user-test"
    # ...and the inspection Markdown was assembled into the user message.
    assert "sample_id" in str(captured["user"])


def test_propose_without_domain_hint(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """Domain hint is optional (案 A): propose must run with no `domain` field."""
    captured: dict[str, object] = {}
    app = build_app(
        _settings(tmp_path),
        oxigraph_client=healthy_client,
        start_watcher=False,
        llm_factory=lambda key: _MockLLM(captured, key),
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/propose",
            params={"autocorrect": 0},
            files={"files": ("s.csv", b"SID,sample_id\n1,10\n2,11\n", "text/csv")},
        )
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        events = _parse_sse(client.get(f"/api/jobs/{job_id}/stream").text)
        assert "done" in [n for n, _ in events]


_RML_MD_TMPL = (
    "## Schema proposal\n\n### RML\n\n```turtle\n"
    "@prefix rr:  <http://www.w3.org/ns/r2rml#> .\n"
    "@prefix rml: <http://semweb.mmlab.be/ns/rml#> .\n"
    "@prefix ql:  <http://semweb.mmlab.be/ns/ql#> .\n"
    "<#M> a rr:TriplesMap ;\n"
    '  rml:logicalSource [ rml:source "samples.csv" ; rml:referenceFormulation ql:CSV ] ;\n'
    '  rr:subjectMap [ rr:template "http://x/{SID}" ] ;\n'
    "  rr:predicateObjectMap [ rr:predicate <http://x/c> ;\n"
    '    rr:objectMap [ rml:reference "%s" ] ] .\n'
    "```\n"
)


class _ScriptedSSELLM:
    """Bad design first, then a corrected one — so /api/propose's loop runs one refine
    round and converges. Returns the last response once exhausted."""

    def __init__(self, key: str | None) -> None:
        self._responses = [_RML_MD_TMPL % "sample_idX", _RML_MD_TMPL % "sample_id"]
        self.key = key

    def complete(self, system_prompt: str, user_message: str) -> str:
        if len(self._responses) > 1:
            return self._responses.pop(0)
        return self._responses[0]


def test_propose_autocorrect_loop_streams_rounds_and_converges(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """The self-correction loop (TODO ④) runs inside /api/propose: it streams per-round
    progress frames and the done result carries the autocorrect summary. The scripted
    LLM emits a bad column then the real one → the loop converges in one refine round."""
    app = build_app(
        _settings(tmp_path),
        oxigraph_client=healthy_client,
        start_watcher=False,
        llm_factory=lambda key: _ScriptedSSELLM(key),
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/propose",
            params={"autocorrect": 2},
            # Non-numeric ids: this test is about the refine loop converging, and
            # all-numeric columns would (correctly) raise the untyped-number
            # advisory the scripted LLM never fixes.
            files={"files": ("samples.csv", b"SID,sample_id\nS-1,A-10\nS-2,A-11\n", "text/csv")},
        )
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        events = _parse_sse(client.get(f"/api/jobs/{job_id}/stream").text)
        # Per-round progress frames streamed as `running` events with phase/round.
        phases = [d.get("phase") for n, d in events if n == "running" and "phase" in d]
        assert "propose" in phases
        assert "refine" in phases  # a correction round actually ran
        done = next(d for n, d in events if n == "done")
        ac = done["result"]["autocorrect"]
        assert ac["converged"] is True
        assert ac["terminal_reason"] == "converged"
        assert ac["initial_issue_count"] == 1
        assert ac["final_issue_count"] == 0
        assert "sample_id" in done["result"]["proposal_md"]


# ----------------------------------------------------------------------------
# Phase 2b: staged round-0 — /api/propose/skeleton + /api/propose/continue
# ----------------------------------------------------------------------------

_STAGED_CSV = b"SID,sample_id,name\n1,10,alpha\n1,11,beta\n2,10,gamma\n"
_STAGED_SKELETON = {
    "version": 1,
    "prefixes": {"ex": "https://ns.invalid/ns#", "exr": "https://ns.invalid/r/"},
    "maps": [
        {
            "name": "sample",
            "source": "samples.csv",
            "subject": {
                "template": "exr:sample/{SID}-{sample_id}",
                "classes": ["ex:Sample"],
            },
            "note": "SID+sample_id is the unique key",
        }
    ],
}
_STAGED_PERMAP = {"properties": [{"predicate": "ex:name", "column": "name"}]}


class _StagedMock:
    """Routes each frozen staged prompt to its scripted reply (skeleton JSON /
    per-map JSON / document Markdown). Used for both jobs of the 2-job split."""

    def __init__(self, key: str | None) -> None:
        self.key = key
        self.systems: list[str] = []

    def complete(self, system_prompt: str, user_message: str) -> str:
        from asterism_step0.staged_propose import (
            DOCUMENT_SYSTEM_PROMPT,
            PERMAP_SYSTEM_PROMPT,
            SKELETON_SYSTEM_PROMPT,
        )

        self.systems.append(system_prompt)
        if system_prompt == SKELETON_SYSTEM_PROMPT:
            return json.dumps(_STAGED_SKELETON)
        if system_prompt == PERMAP_SYSTEM_PROMPT:
            return json.dumps(_STAGED_PERMAP)
        if system_prompt == DOCUMENT_SYSTEM_PROMPT:
            return "### 1. Class hierarchy\n\n(mock staged design)\n"
        return "UNEXPECTED PROMPT"


def test_propose_skeleton_streams_skeleton(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    app = build_app(
        _settings(tmp_path),
        oxigraph_client=healthy_client,
        start_watcher=False,
        llm_factory=lambda key: _StagedMock(key),
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/propose/skeleton",
            params={"fk": "SID"},
            data={"domain": "thermoelectric samples"},
            files={"files": ("samples.csv", _STAGED_CSV, "text/csv")},
        )
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        events = _parse_sse(client.get(f"/api/jobs/{job_id}/stream").text)
        names = [n for n, _ in events]
        assert "started" in names and "done" in names
        # a skeleton phase frame was streamed before the model call
        phases = [d.get("phase") for n, d in events if n == "running" and "phase" in d]
        assert "skeleton" in phases
        done = next(d for n, d in events if n == "done")["result"]
        assert done["skeleton"]["maps"][0]["name"] == "sample"
        assert done["skeleton"]["maps"][0]["subject"]["classes"] == ["ex:Sample"]
        assert "sample_id" in done["inspection_md"]
        # Deterministic gate evidence rides the same done payload: the chosen
        # composite key IS unique for this CSV, with real expanded ID previews.
        ann = done["annotations"]["maps"]["sample"]
        assert ann["checkable"] is True
        assert ann["is_unique"] is True
        # 複合キーの区切りは `/`（2026-08-27）。`{a}-{b}` のように 1 つの区間へ
        # 融合すると、値そのものが区切り文字を含むとき（`03-065-2664` など）
        # 別々の行が同じ IRI を作りうる — 一意性の検査は列の組を見ていて、
        # 出来上がる文字列は見ていない。`normalize_key_separators` が揃える。
        assert ann["id_previews"][0] == "https://ns.invalid/r/sample/1/10"


def test_propose_skeleton_rethink_repairs_the_design_on_screen(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """S4「AI にもう一度考えさせる」は作り直しではなく修理 (2026-08-27)。

    画面にある骨格が prompt に乗り、人が打った値 (ここでは種類名) はモデルが
    書き戻しても機械が戻す。人が切り出した種類も落ちない。
    """
    seen: list[str] = []

    class _Rethink(_StagedMock):
        def complete(self, system_prompt: str, user_message: str) -> str:
            seen.append(user_message)
            return super().complete(system_prompt, user_message)

    app = build_app(
        _settings(tmp_path),
        oxigraph_client=healthy_client,
        start_watcher=False,
        llm_factory=lambda key: _Rethink(key),
    )
    # 人が種類名を打ち直し、列を切り出して 2 つ目の種類を作った状態
    on_screen = json.loads(json.dumps(_STAGED_SKELETON))
    on_screen["maps"][0]["subject"]["classes"] = ["ex:Specimen"]
    on_screen["maps"].append({
        "name": "batch",
        "source": "samples.csv",
        "subject": {"template": "exr:batch/{SID}", "classes": ["ex:Batch"]},
    })
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/propose/skeleton",
            data={
                "domain": "thermoelectric samples",
                "skeleton": json.dumps(on_screen),
                "baseline_skeleton": json.dumps(_STAGED_SKELETON),
                "rethink": "測定値も別の種類にしてください",
            },
            files={"files": ("samples.csv", _STAGED_CSV, "text/csv")},
        )
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        events = _parse_sse(client.get(f"/api/jobs/{job_id}/stream").text)
        done = next(d for n, d in events if n == "done")["result"]

    # 画面の設計と注文がモデルに届いている
    assert any("exr:batch/{SID}" in m for m in seen), seen[:1]
    assert any("測定値も別の種類にしてください" in m for m in seen)
    maps = {m["name"]: m for m in done["skeleton"]["maps"]}
    # モデルは 1 map だけ返したが、人が作った種類は落ちない
    assert "batch" in maps, list(maps)
    # モデルは ex:Sample に戻したが、人が打った名前が勝つ
    assert maps["sample"]["subject"]["classes"][0].endswith(":Specimen")
    assert done["metadata"]["rethink"] is True
    assert done["metadata"]["kept_human_edits"]


def test_propose_skeleton_rejects_a_malformed_rethink_skeleton(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """壊れた JSON は読める 400。500 でも、黙って作り直しでもない。"""
    app = build_app(
        _settings(tmp_path),
        oxigraph_client=healthy_client,
        start_watcher=False,
        llm_factory=lambda key: _StagedMock(key),
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/propose/skeleton",
            data={"skeleton": "{not json"},
            files={"files": ("samples.csv", _STAGED_CSV, "text/csv")},
        )
        assert r.status_code == 400
        assert "skeleton" in r.json()["detail"]


def test_skeleton_assemble_subject_bases(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """④「ID をこのデータの IRI に合わせる」: 受理なら template が base 形、
    却下なら既定の ID のまま理由が metadata に出る。"""
    b = "https://g.example/claims/judgment/"
    csv = f"id,iri,score\na,{b}a,1.5\nb,{b}b,2.5\nc,{b}c,3.5\n"
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/propose/skeleton/assemble",
            data={"subject_bases": json.dumps({"j.csv": "iri"}), "dataset_name": "claims"},
            files={"files": ("j.csv", csv, "text/csv")},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        rec = next(m for m in body["skeleton"]["maps"] if m["name"] == "record")
        assert rec["subject"]["template"] == b + "{id}"
        assert body["metadata"]["subject_bases"]["j.csv"]["base"] == b
        assert body["metadata"]["subject_base_rejected"] == {}

        r2 = client.post(
            "/api/propose/skeleton/assemble",
            data={"subject_bases": json.dumps({"j.csv": "score"}), "dataset_name": "claims"},
            files={"files": ("j.csv", csv, "text/csv")},
        )
        assert r2.status_code == 200, r2.text
        body2 = r2.json()
        rec2 = next(m for m in body2["skeleton"]["maps"] if m["name"] == "record")
        assert ":record/" in rec2["subject"]["template"]
        assert body2["metadata"]["subject_bases"] == {}
        assert body2["metadata"]["subject_base_rejected"] == {"j.csv": "not_iri_column"}


def test_skeleton_assemble_builds_from_judgments(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """ADR skeleton-from-easy-judgments D5: ③④の答えから決定論で骨格を組み立てる
    同期エンドポイント。LLM もジョブも使わない。annotation を同梱して返す。"""
    csv = (
        "No,Name,temp,val\n"
        "C-1,Alpha,300,1.2\n"
        "C-1,Alpha,310,1.4\n"
        "C-1,Alpha,320,1.9\n"
    )
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/propose/skeleton/assemble",
            data={
                "linkable": json.dumps(
                    [
                        {"source": "cards.csv", "column": "No"},
                        {"source": "cards.csv", "column": "Name"},
                    ]
                ),
                "card_keys": json.dumps({"cards.csv": "No"}),
                "dataset_name": "assemble demo",
            },
            files={"files": ("cards.csv", csv, "text/csv")},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        names = {m["name"]: m for m in body["skeleton"]["maps"]}
        assert set(names) == {"card", "record", "name"}
        assert names["card"]["subject"]["template"].endswith(":card/{No}")
        assert names["name"]["owns"] == ["Name"]
        assert body["metadata"]["provisional_card_keys"] == {}
        # annotation は同じ計算で同梱される — カードは singleton、行は unique。
        ann = body["annotations"]["maps"]
        assert ann["card"]["collapse_kind"] == "singleton"
        assert ann["record"]["collapse_kind"] == "unique"

        # 名指しなし → 機械の仮置きが metadata で明示される（利用者裁定）。
        r2 = client.post(
            "/api/propose/skeleton/assemble",
            data={"linkable": "[]"},
            files={"files": ("cards.csv", csv, "text/csv")},
        )
        assert r2.status_code == 200
        assert r2.json()["metadata"]["provisional_card_keys"] == {"cards.csv": "No"}

        # 壊れた JSON は 400。
        r3 = client.post(
            "/api/propose/skeleton/assemble",
            data={"linkable": "{not json"},
            files={"files": ("cards.csv", csv, "text/csv")},
        )
        assert r3.status_code == 400


def test_skeleton_assemble_passes_labels_to_subject(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """契約メモ a・R3(api): `labels` は `assemble_skeleton_from_judgments` の
    `labels` 引数へそのまま渡り、☑ した列の種類の `subject.label` になる。"""
    csv = (
        "No,Name,temp,val\n"
        "C-1,Alpha,300,1.2\n"
        "C-1,Alpha,310,1.4\n"
        "C-1,Alpha,320,1.9\n"
    )
    app = build_app(_settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/propose/skeleton/assemble",
            data={
                "linkable": json.dumps(
                    [
                        {"source": "cards.csv", "column": "No"},
                        {"source": "cards.csv", "column": "Name"},
                    ]
                ),
                "card_keys": json.dumps({"cards.csv": "No"}),
                "labels": json.dumps(
                    [{"source": "cards.csv", "column": "Name", "label": "店の名前"}]
                ),
            },
            files={"files": ("cards.csv", csv, "text/csv")},
        )
        assert r.status_code == 200, r.text
        maps = {m["name"]: m for m in r.json()["skeleton"]["maps"]}
        assert maps["name"]["subject"]["label"] == "店の名前"
        # ラベルを渡さなかった種類は既定どおり（label 無し）。
        assert "label" not in maps["card"]["subject"]

        # K64: 行の種類の表示名は `row_labels` {ファイル名: 表示名} で渡す。
        r_row = client.post(
            "/api/propose/skeleton/assemble",
            data={
                "linkable": json.dumps([{"source": "cards.csv", "column": "No"}]),
                "card_keys": json.dumps({"cards.csv": "No"}),
                "row_labels": json.dumps({"cards.csv": "cards の 1 行", "other.csv": "x"}),
            },
            files={"files": ("cards.csv", csv, "text/csv")},
        )
        assert r_row.status_code == 200, r_row.text
        row_maps = {m["name"]: m for m in r_row.json()["skeleton"]["maps"]}
        assert row_maps["record"]["subject"]["label"] == "cards の 1 行"
        assert "label" not in row_maps["card"]["subject"]

        # キーは元のファイル名。英数字に直した設計上の名前へ同じ規則で突き合わせる。
        r_ja = client.post(
            "/api/propose/skeleton/assemble",
            data={
                "linkable": json.dumps([]),
                "row_labels": json.dumps({"測定結果.csv": "測定結果 の 1 行"}),
            },
            files={"files": ("測定結果.csv", csv, "text/csv")},
        )
        assert r_ja.status_code == 200, r_ja.text
        ja_rows = [
            m for m in r_ja.json()["skeleton"]["maps"] if m["subject"].get("label")
        ]
        assert [m["subject"]["label"] for m in ja_rows] == ["測定結果 の 1 行"]
        assert ja_rows[0]["source"].startswith("source-")

        # labels を省略しても今まで通り 200（新引数は任意）。
        r2 = client.post(
            "/api/propose/skeleton/assemble",
            data={"linkable": "[]"},
            files={"files": ("cards.csv", csv, "text/csv")},
        )
        assert r2.status_code == 200

        # 壊れた JSON は 400。
        r3 = client.post(
            "/api/propose/skeleton/assemble",
            data={"labels": "{not json"},
            files={"files": ("cards.csv", csv, "text/csv")},
        )
        assert r3.status_code == 400
        r4 = client.post(
            "/api/propose/skeleton/assemble",
            data={"row_labels": "[]"},
            files={"files": ("cards.csv", csv, "text/csv")},
        )
        assert r4.status_code == 400


def test_skeleton_validate_recomputes_evidence_for_edits(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """The gate re-checks an EDITED skeleton in one deterministic call (no LLM)."""
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        # Human edits the key down to {SID} — which collides (SID=1 twice).
        edited = json.loads(json.dumps(_STAGED_SKELETON))
        edited["maps"][0]["subject"]["template"] = "exr:sample/{SID}"
        r = client.post(
            "/api/propose/skeleton/validate",
            data={"skeleton": json.dumps(edited)},
            files={"files": ("samples.csv", _STAGED_CSV, "text/csv")},
        )
        assert r.status_code == 200, r.text
        ann = r.json()["annotations"]["maps"]["sample"]
        assert ann["is_unique"] is False
        assert ann["colliding_rows"] == 1
        assert ann["collision_examples"][0]["key_values"] == {"SID": "1"}
        # The inspector's proven unique combinations come back as fix candidates.
        assert any(
            set(c["columns"]) == {"SID", "sample_id"} for c in ann["key_candidates"]
        )

        # A typo'd column is caught here, not minutes later in continue.
        edited["maps"][0]["subject"]["template"] = "exr:sample/{SDI}"
        r2 = client.post(
            "/api/propose/skeleton/validate",
            data={"skeleton": json.dumps(edited)},
            files={"files": ("samples.csv", _STAGED_CSV, "text/csv")},
        )
        assert r2.status_code == 200
        ann2 = r2.json()["annotations"]["maps"]["sample"]
        assert ann2["checkable"] is False
        assert ann2["missing_columns"] == ["SDI"]

        # Malformed skeleton JSON is a 400, not a 500.
        r3 = client.post(
            "/api/propose/skeleton/validate",
            data={"skeleton": "{not json"},
            files={"files": ("samples.csv", _STAGED_CSV, "text/csv")},
        )
        assert r3.status_code == 400


# ----------------------------------------------------------------------------
# Safe key before the gate: a measurement-only AI key is swapped for the
# machine's own proven-safe candidate before the human ever sees it.
# ----------------------------------------------------------------------------

# Every row's 2θ is unique today (the K7 caution shape: unique now, built only
# from a measured value), but `scan_id` (text) is a proven-unique alternative.
_UNSAFE_KEY_CSV = b"2theta,scan_id\n10.00,S1\n10.02,S2\n10.04,S3\n"
_UNSAFE_KEY_SKELETON = {
    "version": 1,
    "prefixes": {"ex": "https://ns.invalid/ns#", "exr": "https://ns.invalid/r/"},
    "maps": [
        {
            "name": "point",
            "source": "scan.csv",
            "subject": {
                "template": "exr:point/{2theta}",
                "classes": ["ex:DataPoint"],
            },
            "note": "keyed by the measured angle",
        }
    ],
}


class _UnsafeKeyMock:
    """Scripts the skeleton reply to a measurement-only key (round-0 shape)."""

    def __init__(self, key: str | None) -> None:
        self.key = key

    def complete(self, system_prompt: str, user_message: str) -> str:
        from asterism_step0.staged_propose import SKELETON_SYSTEM_PROMPT

        if system_prompt == SKELETON_SYSTEM_PROMPT:
            return json.dumps(_UNSAFE_KEY_SKELETON)
        return "UNEXPECTED PROMPT"


def test_propose_skeleton_applies_key_safety_fix(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """The skeleton job swaps a measurement-only key for the machine's own
    proven-safe candidate BEFORE the response ever reaches the human, and
    stamps the swap onto the annotations so the gate can say so."""
    app = build_app(
        _settings(tmp_path),
        oxigraph_client=healthy_client,
        start_watcher=False,
        llm_factory=lambda key: _UnsafeKeyMock(key),
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/propose/skeleton",
            data={"domain": "xrd scans"},
            files={"files": ("scan.csv", _UNSAFE_KEY_CSV, "text/csv")},
        )
        job_id = r.json()["job_id"]
        events = _parse_sse(client.get(f"/api/jobs/{job_id}/stream").text)
        done = next(d for n, d in events if n == "done")["result"]

        # The returned skeleton carries the SWAPPED key, not the AI's original.
        template = done["skeleton"]["maps"][0]["subject"]["template"]
        assert template == "exr:point/{scan_id}"

        ann = done["annotations"]["maps"]["point"]
        # Re-annotated against the new key: no more measurement caution.
        assert ann["key_measurement_caution"] is False
        assert ann["key_columns"] == ["scan_id"]
        fix = ann["applied_key_fix"]
        assert fix["from"] == ["2theta"]
        assert fix["to"] == ["scan_id"]
        assert fix["reason"] == "measurement-id"
        assert fix["template_from"] == "exr:point/{2theta}"
        assert fix["template_to"] == "exr:point/{scan_id}"
        # NOTE (reported, not "fixed" here): the new key is unique with no
        # caution, so `_annotate_map` suppresses `key_candidates` entirely
        # (same rule as the plain-unique-text-key case) — the AI's original
        # key does NOT reappear as a one-click-revert chip. See the worker's
        # final report.
        assert ann["key_candidates"] == []


def test_skeleton_validate_never_applies_key_safety_fix(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """A human-edited skeleton is re-checked as-is — the safety swap belongs
    ONLY to the fresh-from-the-AI response; /skeleton/validate must never
    silently rewrite what a human just typed."""
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/propose/skeleton/validate",
            data={"skeleton": json.dumps(_UNSAFE_KEY_SKELETON)},
            files={"files": ("scan.csv", _UNSAFE_KEY_CSV, "text/csv")},
        )
        assert r.status_code == 200, r.text
        ann = r.json()["annotations"]["maps"]["point"]
        # The caution is shown as-is — the key is untouched.
        assert ann["key_measurement_caution"] is True
        assert ann["key_columns"] == ["2theta"]
        assert "applied_key_fix" not in ann


def test_propose_skeleton_falls_back_to_the_ai_key_when_re_annotate_fails(
    tmp_path: Path, healthy_client: OxigraphClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If pass 2 (re-annotating the SWAPPED skeleton) blows up, the response
    must never carry the swapped key without its evidence — an unexplained key
    change is worse than the caution it was trying to fix. Falls all the way
    back to the AI's original skeleton, with annotations=None (existing
    best-effort contract)."""
    from asterism_step0.skeleton_annotate import annotate_skeleton as real_annotate_skeleton

    import asterism_api.main as main_mod

    calls = {"n": 0}

    def flaky_annotate_skeleton(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise RuntimeError("boom on re-annotate")
        return real_annotate_skeleton(*args, **kwargs)

    monkeypatch.setattr(main_mod, "annotate_skeleton", flaky_annotate_skeleton)

    app = build_app(
        _settings(tmp_path),
        oxigraph_client=healthy_client,
        start_watcher=False,
        llm_factory=lambda key: _UnsafeKeyMock(key),
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/propose/skeleton",
            data={"domain": "xrd scans"},
            files={"files": ("scan.csv", _UNSAFE_KEY_CSV, "text/csv")},
        )
        job_id = r.json()["job_id"]
        events = _parse_sse(client.get(f"/api/jobs/{job_id}/stream").text)
        done = next(d for n, d in events if n == "done")["result"]

        assert calls["n"] >= 2  # pass 1 succeeded, pass 2 was the one that failed
        # The AI's ORIGINAL template ships — not the swapped-but-unexplained one.
        template = done["skeleton"]["maps"][0]["subject"]["template"]
        assert template == "exr:point/{2theta}"
        assert done["annotations"] is None


def test_propose_continue_assembles_and_converges(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    app = build_app(
        _settings(tmp_path),
        oxigraph_client=healthy_client,
        start_watcher=False,
        llm_factory=lambda key: _StagedMock(key),
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/propose/continue",
            params={"autocorrect": 0},
            data={"skeleton": json.dumps(_STAGED_SKELETON), "domain": "thermoelectric"},
            files={"files": ("samples.csv", _STAGED_CSV, "text/csv")},
        )
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        events = _parse_sse(client.get(f"/api/jobs/{job_id}/stream").text)
        # per-map + document frames streamed (additive phases)
        phases = [d.get("phase") for n, d in events if n == "running" and "phase" in d]
        assert "map:sample" in phases
        assert "document" in phases
        done = next(d for n, d in events if n == "done")["result"]
        # §9 is the deterministically assembled IR (real column, no invention),
        # so the loop converges even with autocorrect=0
        assert done["autocorrect"]["converged"] is True
        assert "### 9. Declarative mapping spec" in done["proposal_md"]
        assert "ex:name" in done["proposal_md"]
        assert "column: name" in done["proposal_md"]


def test_propose_continue_rejects_invalid_skeleton_json(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    app = build_app(
        _settings(tmp_path),
        oxigraph_client=healthy_client,
        start_watcher=False,
        llm_factory=lambda key: _StagedMock(key),
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/propose/continue",
            data={"skeleton": "not json {"},
            files={"files": ("samples.csv", _STAGED_CSV, "text/csv")},
        )
        assert r.status_code == 400


def test_propose_error_surfaces_as_error_event(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    class _BoomLLM:
        def __init__(self, key: str | None) -> None:
            pass

        def complete(self, system_prompt: str, user_message: str) -> str:
            raise RuntimeError("boom from LLM")

    app = build_app(
        _settings(tmp_path),
        oxigraph_client=healthy_client,
        start_watcher=False,
        llm_factory=lambda key: _BoomLLM(key),
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/propose",
            data={"domain": "x"},
            files={"files": ("s.csv", b"SID,sample_id\n1,10\n", "text/csv")},
        )
        job_id = r.json()["job_id"]
        events = _parse_sse(client.get(f"/api/jobs/{job_id}/stream").text)
        names = [n for n, _ in events]
        assert "error" in names
        err = next(d for n, d in events if n == "error")
        assert "boom from LLM" in err["message"]


def test_refine_starts_job_and_streams_done(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """M1c: POST /api/refine applies comments via the LLM and streams done."""
    captured: dict[str, object] = {}
    app = build_app(
        _settings(tmp_path),
        oxigraph_client=healthy_client,
        start_watcher=False,
        llm_factory=lambda key: _MockLLM(captured, key),
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/refine",
            json={
                "schema_md": "## Proposed schema\n\nSample IRI = sdr:sample/{sample_id}",
                "comments": ["use a composite (SID, sample_id) key"],
            },
            headers={"X-API-Key": "sk-user-test"},
        )
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        events = _parse_sse(client.get(f"/api/jobs/{job_id}/stream").text)
        names = [n for n, _ in events]
        assert "done" in names
        done = next(d for n, d in events if n == "done")
        assert "refined_md" in done["result"]
        # Truncation guard fields are surfaced; a prose-only schema loses no
        # artifacts, so the refine is complete with no warnings.
        assert done["result"]["complete"] is True
        assert done["result"]["warnings"] == []
        assert "effective_schema_md" in done["result"]
    # D7: key reached the client; the comment is in the user message.
    assert captured["key"] == "sk-user-test"
    assert "composite" in str(captured["user"])


def test_refine_rejects_empty_comments(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/refine",
            json={"schema_md": "## x", "comments": ["  "]},
        )
        assert r.status_code == 400


# ----------------------------------------------------------------------------
# Job cancel endpoint (POST /api/jobs/{id}/cancel)
# ----------------------------------------------------------------------------


class _BlockingLLM:
    """Blocks in complete() until released — a stand-in for a stuck LLM call."""

    def __init__(self, key: str | None) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def complete(self, system_prompt: str, user_message: str) -> str:
        self.started.set()
        self.release.wait(timeout=10)
        return "## Proposed schema\n\nLATE RESULT"


def test_cancel_endpoint_cancels_running_job_and_discards_late_result(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    blocking = _BlockingLLM(None)
    app = build_app(
        _settings(tmp_path),
        oxigraph_client=healthy_client,
        start_watcher=False,
        llm_factory=lambda key: blocking,
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/refine",
            json={"schema_md": "## Proposed schema\n\nX", "comments": ["fix it"]},
        )
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        # Wait until the worker thread is actually inside the LLM call.
        assert blocking.started.wait(timeout=10)

        r = client.post(f"/api/jobs/{job_id}/cancel")
        assert r.status_code == 200
        assert r.json() == {"status": "cancelled"}

        # The SSE stream ends on the cancelled event.
        events = _parse_sse(client.get(f"/api/jobs/{job_id}/stream").text)
        names = [n for n, _ in events]
        assert "cancelled" in names
        assert "done" not in names

        # Let the worker finish LATE: its result must be discarded silently —
        # the job stays cancelled and no done event is appended.
        job = app.state.jobs.get(job_id)
        assert job is not None
        blocking.release.set()
        for _ in range(500):
            if job.task is not None and job.task.done():
                break
            time.sleep(0.01)
        assert job.status == "cancelled"
        assert all(e["event"] != "done" for e in job.events)

        # Idempotent: cancelling a terminal job is still a 200.
        assert client.post(f"/api/jobs/{job_id}/cancel").status_code == 200


def test_cancel_endpoint_unknown_job_is_404(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post("/api/jobs/job-does-not-exist/cancel")
        assert r.status_code == 404
        assert "unknown job_id" in r.text


# ----------------------------------------------------------------------------
# X-LLM-Max-Tokens header → _resolve_llm(max_tokens=...)
# ----------------------------------------------------------------------------


def _max_tokens_app(tmp_path: Path, healthy_client: OxigraphClient, captured: dict):
    """An app whose llm_resolver records the max_tokens keyword it receives."""

    def resolver(provider, model, api_base, key, max_tokens=None):
        captured["max_tokens"] = max_tokens
        return _MockLLM(captured, key)

    return build_app(
        _settings(tmp_path),
        oxigraph_client=healthy_client,
        start_watcher=False,
        llm_resolver=resolver,
    )


def test_max_tokens_header_reaches_resolver(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    captured: dict[str, object] = {}
    app = _max_tokens_app(tmp_path, healthy_client, captured)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/propose",
            params={"autocorrect": 0},
            files={"files": ("s.csv", b"SID,x\n1,10\n", "text/csv")},
            headers={"X-API-Key": "sk-user", "X-LLM-Max-Tokens": "32000"},
        )
        assert r.status_code == 202
        # Drain the job so nothing is mid-flight at lifespan shutdown.
        client.get(f"/api/jobs/{r.json()['job_id']}/stream")
    assert captured["max_tokens"] == 32000


def test_max_tokens_header_absent_is_none(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    captured: dict[str, object] = {}
    app = _max_tokens_app(tmp_path, healthy_client, captured)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/propose",
            params={"autocorrect": 0},
            files={"files": ("s.csv", b"SID,x\n1,10\n", "text/csv")},
            headers={"X-API-Key": "sk-user"},
        )
        assert r.status_code == 202
        client.get(f"/api/jobs/{r.json()['job_id']}/stream")
    assert captured["max_tokens"] is None


@pytest.mark.parametrize("bad", ["abc", "0", "-5"])
def test_max_tokens_header_invalid_is_400(
    tmp_path: Path, healthy_client: OxigraphClient, bad: str
) -> None:
    captured: dict[str, object] = {}
    app = _max_tokens_app(tmp_path, healthy_client, captured)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/propose",
            params={"autocorrect": 0},
            files={"files": ("s.csv", b"SID,x\n1,10\n", "text/csv")},
            headers={"X-API-Key": "sk-user", "X-LLM-Max-Tokens": bad},
        )
        assert r.status_code == 400
        assert "positive integer" in r.text
    # Rejected before any LLM client was built.
    assert "max_tokens" not in captured


_MATERIALIZE_MD = """## Schema proposal

### Class diagram
```mermaid
classDiagram
    class Sample
    class Paper
    Sample --> Paper : fromPaper
```

### MIE
```yaml
schema_info:
  title: Demo
  keywords: [thermoelectric, seebeck, zt, sample, paper]
  categories: [materials]
```

### Ingester
```python
import csv
def emit(path):
    open(path, encoding="utf-8-sig")
```
"""


def test_materialize_extracts_artifacts_and_validates(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """M1d: /api/materialize splits the proposal and runs the 8-trap validator."""
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/materialize",
            json={"proposal_md": _MATERIALIZE_MD, "dataset_name": "demo"},
        )
        assert r.status_code == 200
        body = r.json()
        # diagram / mie extracted (no rdf-config model block here)
        assert body["artifacts"]["diagram.md"]
        assert body["artifacts"]["mie.yaml"]
        assert "ingester.py" not in body["artifacts"]
        trap = {t["id"]: t["status"] for t in body["traps"]}
        assert trap["T4"] == "pass"  # >=5 keywords
        # T2 reads the sources, which this call does not attach.
        assert trap["T2"] == "skip"
        # 外した検査（ADR trap-checks-tidy）は一覧に無い。名前は詰めない。
        assert list(trap) == ["T2", "T4", "T5", "T7", "T9", "T10"]
        assert "exit_code" in body


def test_materialize_rejects_empty(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post("/api/materialize", json={"proposal_md": "   "})
        assert r.status_code == 400


# A proposal whose MIE fails T4 (1 keyword / 0 categories) but whose §9 mapping
# spec carries derivable terms — the trap's fix recipe must reach the response.
_FIX_RECIPE_MD = """## Schema proposal

### Class diagram
```mermaid
classDiagram
    class Reading
```

### MIE
```yaml
schema_info:
  title: Sensor readings
  keywords: [reading]
  categories: []
```

### Ingester
```python
import csv
def emit(path):
    open(path, encoding="utf-8-sig")
```

### 9. Declarative mapping spec
```yaml
version: 1
prefixes:
  sn: "https://example.com/sn#"
  snr: "https://example.com/sn/resource/"
maps:
  - name: reading
    source: readings.csv
    subject:
      template: "snr:reading/{reading_id}"
      classes: [sn:Reading]
    properties:
      - predicate: sn:channel
        column: channel
      - predicate: sn:amplitude
        column: amplitude
```
"""


def test_materialize_traps_carry_fix_recipes(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """2026-07-14 incident regression, in its final form.

    The recipe used to be shown to a HUMAN, who pressed "let the AI fix it" to
    paste back a block the machine had already written. Materialize now stamps
    that same repair itself (WEAK-MODEL-09 / BACKEND-TEXT-11), so T4 passes with
    zero LLM calls — and the §9-only terms landing in the stamped §7 are still
    the proof that the extracted spec reaches the validator bundle.
    """
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/materialize",
            json={"proposal_md": _FIX_RECIPE_MD, "dataset_name": "sensor"},
        )
        assert r.status_code == 200
        body = r.json()
        traps = body["traps"]
        assert all("fix" in t for t in traps)  # additive key on every trap
        t4 = next(t for t in traps if t["id"] == "T4")
        assert t4["status"] == "pass" and t4["fix"] == ""
        mie = body["artifacts"]["mie.yaml"]
        assert "reading" in mie  # the author's single keyword survives verbatim
        # §9-only terms in the stamped block = the mapping spec reached it.
        assert "channel" in mie and "amplitude" in mie
        # A trap that never ran carries no recipe either. T2 reads the source
        # bytes against the §9 dialect, and /api/materialize attaches no sources.
        t2 = next(t for t in traps if t["id"] == "T2")
        assert t2["status"] == "skip" and t2["fix"] == ""


def test_materialize_persists_the_whole_diagram_document(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """The api must persist the diagram DOCUMENT, not just its Mermaid payload.

    The IR-compiled diagram ships a property ↔ column table below the fence (the
    "where did my column go" companion), but only the materialize *file* carried
    it: the api stored ``mat.mermaid`` and the table never reached the registry
    (observed live on the ZEM dataset — its CLI-regenerated twin had the table,
    its registry copy did not). The fenced block still comes first, so
    ``registry.mermaid_of`` / the UI's ``extractMermaid`` see the same diagram.
    """
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/materialize",
            json={"proposal_md": _FIX_RECIPE_MD, "dataset_name": "sensor"},
        )
        assert r.status_code == 200
        body = r.json()
        doc = body["artifacts"]["diagram.md"]
        assert doc.startswith("# sensor ontology — class diagram\n")
        assert "```mermaid" in doc
        # The provenance table — this is what used to be dropped on the api path.
        assert "## Properties" in doc
        assert "column `channel`" in doc
        # Fence closes before the table (extract-the-fence consumers unaffected).
        assert doc.index("```\n") < doc.index("## Properties")
        # ...including the registry's own class extraction, which reads through it.
        assert body["dataset"]["classes"] == ["Reading"]
        detail = client.get(f"/api/datasets/{body['dataset']['id']}").json()
        assert detail["artifacts"]["diagram.md"] == doc


def test_materialize_persists_and_lists_dataset(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """V1: materialize persists the bundle so it shows in the Gallery listing."""
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        # Registry starts empty.
        assert client.get("/api/datasets").json() == {"count": 0, "datasets": []}

        r = client.post(
            "/api/materialize",
            json={"proposal_md": _MATERIALIZE_MD, "dataset_name": "thermo"},
        )
        assert r.status_code == 200
        meta = r.json()["dataset"]
        assert meta["name"] == "thermo"
        assert meta["id"].startswith("thermo-")
        # class list extracted from the mermaid diagram
        assert set(meta["classes"]) == {"Sample", "Paper"}
        assert meta["class_count"] == 2

        listing = client.get("/api/datasets").json()
        assert listing["count"] == 1
        assert listing["datasets"][0]["id"] == meta["id"]

        # Detail returns the saved artifacts.
        detail = client.get(f"/api/datasets/{meta['id']}").json()
        assert detail["meta"]["id"] == meta["id"]
        assert detail["artifacts"]["mie.yaml"]
        assert "classDiagram" in detail["artifacts"]["diagram.md"]


def test_materialize_persist_false_skips_registry(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/materialize",
            json={"proposal_md": _MATERIALIZE_MD, "persist": False},
        )
        assert r.status_code == 200
        assert "dataset" not in r.json()
        assert client.get("/api/datasets").json()["count"] == 0


def test_materialize_persists_proposal_for_redesign(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """Redesign: materialize stores the design markdown so it can be reopened."""
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/materialize",
            json={"proposal_md": _MATERIALIZE_MD, "dataset_name": "thermo"},
        )
        meta = r.json()["dataset"]
        assert meta["has_proposal"] is True

        # The stored design round-trips via the read-only proposal endpoint.
        prop = client.get(f"/api/datasets/{meta['id']}/proposal").json()
        assert prop["dataset_id"] == meta["id"]
        assert prop["dataset_name"] == "thermo"
        assert prop["has_proposal"] is True
        assert prop["proposal_md"] == _MATERIALIZE_MD


def test_proposal_unknown_returns_404(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        assert client.get("/api/datasets/nope-12345678/proposal").status_code == 404


def test_redesign_re_materialize_updates_in_place(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """Re-materializing with dataset_id overwrites the SAME dataset (no duplicate)."""
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        first = client.post(
            "/api/materialize",
            json={"proposal_md": _MATERIALIZE_MD, "dataset_name": "thermo"},
        ).json()["dataset"]
        ds_id = first["id"]
        assert client.get("/api/datasets").json()["count"] == 1

        # Re-design: a tweaked proposal (drop the Paper class) re-materialized in place.
        redesigned_md = _MATERIALIZE_MD.replace("class Paper\n", "")
        again = client.post(
            "/api/materialize",
            json={
                "proposal_md": redesigned_md,
                "dataset_name": "thermo",
                "dataset_id": ds_id,
            },
        ).json()["dataset"]

        # SAME id, NOT a duplicate; the design-derived meta reflects the new design.
        assert again["id"] == ds_id
        assert client.get("/api/datasets").json()["count"] == 1
        assert set(again["classes"]) == {"Sample"}

        # The reopened design now returns the redesigned markdown.
        prop = client.get(f"/api/datasets/{ds_id}/proposal").json()
        assert prop["proposal_md"] == redesigned_md


def test_redesign_unknown_dataset_id_404(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/materialize",
            json={
                "proposal_md": _MATERIALIZE_MD,
                "dataset_name": "thermo",
                "dataset_id": "nope-12345678",
            },
        )
        assert r.status_code == 404


def test_get_dataset_unknown_returns_404(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        assert client.get("/api/datasets/nope-12345678").status_code == 404
        # Path-traversal-ish id is rejected as not-found, never escapes root.
        assert client.get("/api/datasets/..%2f..%2fetc").status_code == 404


def test_sparql_select_relays_results(tmp_path: Path) -> None:
    """M3: /api/sparql forwards a read-only query and returns the JSON."""
    rows = {
        "head": {"vars": ["s"]},
        "results": {"bindings": [{"s": {"type": "uri", "value": "urn:x"}}]},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=json.dumps(rows),
            headers={"content-type": "application/sparql-results+json"},
        )

    from asterism.substrate import canonical_graph_iri

    from tests.outer_stub import scripted_door

    # 外側の口は、外側のストアを戸口越しに読む（内側のクライアントは読まない）
    app = build_app(
        _settings(tmp_path),
        oxigraph_client=_mock_client(handler),
        start_watcher=False,
        outer_door=scripted_door(handler, live=[canonical_graph_iri("a")]),
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post("/api/sparql", json={"query": "SELECT ?s WHERE { ?s ?p ?o } LIMIT 1"})
        assert r.status_code == 200
        assert r.json()["results"]["bindings"][0]["s"]["value"] == "urn:x"


def test_sparql_disabled_returns_403_when_exposure_off(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """Exposure profile = typed-only: the raw SPARQL relay is withheld (ADR)."""
    s = _settings(tmp_path)
    s.expose_raw_sparql = False  # topology B / sensitive deployment
    app = build_app(s, oxigraph_client=healthy_client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/sparql", json={"query": "SELECT ?s WHERE { ?s ?p ?o } LIMIT 1"}
        )
        assert r.status_code == 403


def test_write_routes_fail_closed_without_token(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """No ASTERISM_API_TOKEN -> mutating routes are DISABLED (503), reads stay open."""
    s = _settings(tmp_path)
    s.api_token = None  # operator did not configure a token
    app = build_app(s, oxigraph_client=healthy_client, start_watcher=False)
    with TestClient(app) as client:  # deliberately no auth header
        # A mutating route is fail-closed, not anonymously open.
        r = client.delete("/api/datasets/whatever-00000000")
        assert r.status_code == 503
        # The catalog shows this detail verbatim, so it speaks to the person who
        # pressed the button — the env var name and the fail-closed rationale
        # are a log line for the operator, not a sentence for a scientist.
        detail = r.json()["detail"]
        assert "利用許可コード" in detail
        for jargon in ("ASTERISM_API_TOKEN", "機微ストア", "fail-closed", "SPARQL"):
            assert jargon not in detail
        assert (
            client.post("/api/sparql", json={"query": "ASK {}"}).status_code == 503
        )
        # Read-only catalog + health stay open.
        assert client.get("/api/datasets").status_code == 200
        assert client.get("/health").status_code in (200, 503)  # 503 only if oxigraph down


def test_write_routes_require_valid_token_when_configured(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """With a token set, mutating routes require it (Bearer or X-Asterism-Token)."""
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app) as client:  # _settings configures _TEST_TOKEN
        # Absent / wrong token -> 401 (not 503: the route IS configured).
        r = client.delete("/api/datasets/whatever-00000000")
        assert r.status_code == 401
        assert r.json()["detail"] == "利用許可コードが違います"
        assert (
            client.delete(
                "/api/datasets/whatever-00000000",
                headers={"X-Asterism-Token": "wrong"},
            ).status_code
            == 401
        )
        # Correct token passes auth and reaches the handler (404 not-found).
        assert (
            client.delete("/api/datasets/whatever-00000000", headers=_AUTH).status_code
            == 404
        )
        # Bearer form is accepted too.
        assert (
            client.delete(
                "/api/datasets/whatever-00000000",
                headers={"Authorization": f"Bearer {_TEST_TOKEN}"},
            ).status_code
            == 404
        )


def test_sparql_rejects_update_and_empty(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        assert client.post("/api/sparql", json={"query": "   "}).status_code == 400
        # Update forms are rejected even though /query is read-only anyway.
        assert (
            client.post(
                "/api/sparql",
                json={"query": "INSERT DATA { <urn:a> <urn:b> <urn:c> }"},
            ).status_code
            == 400
        )


def test_sparql_injects_from_merge_when_canonical_graphs_exist(tmp_path: Path) -> None:
    """#20・Step 4b: a plain /api/sparql query is scoped by the door to the published
    graphs (FROM = published versions, FROM NAMED = the readable scope)."""
    from asterism.substrate import canonical_graph_iri

    from tests.outer_stub import scripted_door

    g = canonical_graph_iri("a")
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["relay"] = request.content.decode()  # the rewritten relay query
        return httpx.Response(
            200,
            text=json.dumps({"head": {"vars": ["s"]}, "results": {"bindings": []}}),
            headers={"content-type": "application/sparql-results+json"},
        )

    app = build_app(
        _settings(tmp_path),
        oxigraph_client=_mock_client(lambda r: httpx.Response(204)),
        start_watcher=False,
        outer_door=scripted_door(handler, live=[g]),
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post("/api/sparql", json={"query": "SELECT ?s WHERE { ?s ?p ?o }"})
        assert r.status_code == 200
    assert f"FROM <{g}>" in seen["relay"]  # cross-dataset scope injected
    assert f"FROM NAMED <{g}>" in seen["relay"]


def test_sparql_answers_503_while_the_outer_store_is_not_ready(tmp_path: Path) -> None:
    """外側の口は、外側が出来るまで 503「準備中」（内側のクライアントへは読みに行かない）。"""
    from tests.outer_stub import scripted_door

    inner_calls: list[str] = []

    def inner(request: httpx.Request) -> httpx.Response:
        inner_calls.append(request.content.decode()[:40])
        return httpx.Response(
            200,
            text=json.dumps({"head": {}, "boolean": True}),
            headers={"content-type": "application/sparql-results+json"},
        )

    app = build_app(
        _settings(tmp_path),
        oxigraph_client=_mock_client(inner),
        start_watcher=False,
        outer_door=scripted_door(lambda r: httpx.Response(500), built=False),
    )
    with TestClient(app, headers=_AUTH) as client:
        calls_before = len(inner_calls)
        r = client.post("/api/sparql", json={"query": "SELECT ?s WHERE { ?s ?p ?o }"})
        assert r.status_code == 503
        assert r.json()["detail"]["code"] == "outer_store.not_ready"
        assert client.get("/describe", params={"iri": "https://x.example/a"}).status_code == 503
        assert len(inner_calls) == calls_before  # 内側へ読みに行かない
        assert client.get("/health").json()["outer_store"] == "building"


def test_startup_migrates_default_into_canonical_legacy(tmp_path: Path) -> None:
    """#20: pre-existing default-graph data is moved into canonical/legacy on boot."""
    from asterism.substrate import canonical_graph_iri

    updates: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/update":
            updates.append(request.content.decode())
            return httpx.Response(204)
        q = request.content.decode()
        # migration default-count -> non-empty so it triggers ADD + CLEAR
        rows = [{"c": {"value": "76"}}] if ("COUNT" in q and "GRAPH" not in q) else []
        return httpx.Response(
            200,
            text=json.dumps({"head": {"vars": ["c"]}, "results": {"bindings": rows}}),
            headers={"content-type": "application/sparql-results+json"},
        )

    app = build_app(
        _settings(tmp_path), oxigraph_client=_mock_client(handler), start_watcher=False
    )
    with TestClient(app, headers=_AUTH):
        pass  # lifespan startup runs the migration
    legacy = canonical_graph_iri("legacy")
    # 記録のグラフへの書き込み（最初の写しの印など）は、この移行の検査の対象外
    updates = [u for u in updates if "graph/records" not in u]
    # 外側へ写すグラフの「変わった印」（書く前と後）の更新も、この移行の検査の対象外
    updates = [u for u in updates if "graph/outer-marks" not in u]
    # Migrate default -> canonical/legacy, then flag legacy promoted (citability is
    # now flag-gated, so migrated legacy data must carry the promoted flag).
    assert updates[:2] == [f"ADD DEFAULT TO GRAPH <{legacy}>", "CLEAR DEFAULT"]
    assert any(
        "INSERT DATA" in u and '"promoted"' in u and legacy in u for u in updates[2:]
    )


def test_job_stream_unknown_id(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        events = _parse_sse(client.get("/api/jobs/job-999/stream").text)
        assert events and events[0][0] == "error"


# A proposal whose §RML block references a column the source CSV does NOT have
# (`comp` vs the real `composition`). Materialize succeeds (the design is saved);
# the advisory design validation reports the bad column so the user can fix it at
# review time — before ingest — via the one-click "ask AI to fix".
_MATERIALIZE_MD_BAD_COLUMN = """## Schema proposal

### Class diagram
```mermaid
classDiagram
    class Sample
```

### MIE
```yaml
schema_info:
  title: Demo
  keywords: [thermoelectric, seebeck, zt, sample, composition]
  categories: [materials]
```

### Ingester
```python
import csv
def emit(path):
    open(path, encoding="utf-8-sig")
```

### RML
```turtle
@prefix rr:  <http://www.w3.org/ns/r2rml#> .
@prefix rml: <http://semweb.mmlab.be/ns/rml#> .
@prefix ql:  <http://semweb.mmlab.be/ns/ql#> .
<#M> a rr:TriplesMap ;
  rml:logicalSource [ rml:source "data.csv" ; rml:referenceFormulation ql:CSV ] ;
  rr:subjectMap [ rr:template "https://ex/sample/{SID}" ] ;
  rr:predicateObjectMap [ rr:predicate <https://ex/hasComposition> ;
    rr:objectMap [ rml:reference "comp" ] ] .
```
"""


_MATERIALIZE_MD_DISCONNECTED = """## Schema proposal

### Class diagram
```mermaid
classDiagram
    class Sample
    class Measurement
```

### MIE
```yaml
schema_info:
  title: Demo
  keywords: [thermoelectric, seebeck, zt, sample, composition]
  categories: [materials]
```

### Ingester
```python
import csv
def emit(path):
    open(path, encoding="utf-8-sig")
```

### RML
```turtle
@prefix rr:  <http://www.w3.org/ns/r2rml#> .
@prefix rml: <http://semweb.mmlab.be/ns/rml#> .
@prefix ql:  <http://semweb.mmlab.be/ns/ql#> .
<#S> a rr:TriplesMap ;
  rml:logicalSource [ rml:source "data.csv" ; rml:referenceFormulation ql:CSV ] ;
  rr:subjectMap [ rr:template "https://ex/sample/{SID}" ; rr:class <https://ex/Sample> ] ;
  rr:predicateObjectMap [ rr:predicate <https://ex/hasComposition> ;
    rr:objectMap [ rml:reference "composition" ] ] .
<#M> a rr:TriplesMap ;
  rml:logicalSource [ rml:source "data.csv" ; rml:referenceFormulation ql:CSV ] ;
  rr:subjectMap [ rr:template "https://ex/meas/{SID}" ; rr:class <https://ex/Measurement> ] ;
  rr:predicateObjectMap [ rr:predicate <https://ex/hasZt> ;
    rr:objectMap [ rml:reference "zt" ] ] .
```
"""


def test_materialize_flags_disconnected_entities_on_a_brand_new_design(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """Connectivity advice reaches the FIRST materialize — no source, no dataset_id.

    The regression this pins: the connectivity check needs only the mapping, but
    it used to sit behind the source/``dataset_id`` guard of the column check.
    The wizard mints its dataset INSIDE the first materialize call, so that call
    carried no ``dataset_id``, the whole function returned early, and a design
    whose two entities never link reached publication silently (live ZEM,
    2026-07-24). ``advisories`` is also a SEPARATE field from
    ``validation_issues`` — a weakness must not be mistaken for a defect — and
    is persisted onto the dataset record so the catalog can still say it later.
    """
    app = build_app(_settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        res = client.post(
            "/api/materialize",
            json={"proposal_md": _MATERIALIZE_MD_DISCONNECTED, "dataset_name": "thermo"},
        )
        assert res.status_code == 200, res.text
        body = res.json()
        # Defects need the source; there is none yet — the weakness does not.
        assert body["validation_issues"] == []
        advisories = body["advisories"]
        assert any("DISCONNECTED" in a for a in advisories), advisories
        assert any("Sample" in a and "Measurement" in a for a in advisories), advisories
        # Persisted onto the record, so the catalog can surface it after publish.
        stored = client.get(f"/api/datasets/{body['dataset']['id']}").json()
        assert stored["meta"]["advisories"] == advisories


def test_validate_design_endpoint_returns_advisories_separately(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """The post-attach re-check splits defects from weaknesses too.

    With the source attached the connectivity advisory gains its join-key
    candidates — the difference between "link them" and a work order.
    """
    app = build_app(_settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        ds_id = client.post(
            "/api/materialize",
            json={"proposal_md": _MATERIALIZE_MD_DISCONNECTED, "dataset_name": "thermo"},
        ).json()["dataset"]["id"]
        assert (
            client.post(
                f"/api/datasets/{ds_id}/source",
                files={"files": ("data.csv", b"SID,composition,zt\n1,Bi2Te3,0.9\n", "text/csv")},
            ).status_code
            == 200
        )
        got = client.get(f"/api/datasets/{ds_id}/validate-design").json()
        assert got["validation_issues"] == []
        advisories = got["advisories"]
        assert any("DISCONNECTED" in a for a in advisories), advisories
        # The join-key candidates only appear once the real header is readable.
        assert any("SID" in a for a in advisories), advisories


def test_materialize_reports_advisory_validation_issues_when_source_present(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """Advisory design validation runs AT MATERIALIZE against the persisted source.

    A brand-new design has no source yet (it is attached after materialize), so the
    first materialize reports no advisory issues. After the source is attached, a
    re-materialize in place (the redesign path, `dataset_id` set) validates the RML
    against the REAL CSV header — a bad column reference surfaces in
    ``validation_issues`` — and materialize STILL succeeds (200): the issues are
    advisory, the design is saved regardless.
    """
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        # 1) First materialize (brand-new): no source persisted yet → no advisory
        #    issues even though the RML references a column the CSV will lack.
        first = client.post(
            "/api/materialize",
            json={"proposal_md": _MATERIALIZE_MD_BAD_COLUMN, "dataset_name": "thermo"},
        )
        assert first.status_code == 200
        body = first.json()
        assert body["validation_issues"] == []
        ds_id = body["dataset"]["id"]

        # 2) Attach a source whose header has `composition` (not `comp`).
        assert (
            client.post(
                f"/api/datasets/{ds_id}/source",
                files={"files": ("data.csv", b"SID,composition\n1,Bi2Te3\n", "text/csv")},
            ).status_code
            == 200
        )

        # 3) Re-materialize in place (redesign path) — now the source is available, so
        #    the advisory validation flags the bad `comp` column; materialize SUCCEEDS.
        again = client.post(
            "/api/materialize",
            json={
                "proposal_md": _MATERIALIZE_MD_BAD_COLUMN,
                "dataset_name": "thermo",
                "dataset_id": ds_id,
            },
        )
        assert again.status_code == 200, again.text
        issues = again.json()["validation_issues"]
        assert isinstance(issues, list)
        assert any("comp" in m for m in issues), issues
        # The "did you mean" suggestion surfaces the real, similar column.
        assert any("composition" in m for m in issues), issues
        # Materialize still persisted the design (advisory, not a gate).
        assert client.get(f"/api/datasets/{ds_id}").status_code == 200


def test_validate_design_endpoint_flags_after_attach_without_rematerialize(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """GET /validate-design surfaces advisory issues once the source is attached.

    This closes the brand-new-design gap without a re-materialize: the workbench
    materializes (no source yet → empty advisory), attaches the source, then calls
    this read-only endpoint to get the SAME advice a redesign gets inline. A clean
    design returns []; a missing dataset is 404.
    """
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        first = client.post(
            "/api/materialize",
            json={"proposal_md": _MATERIALIZE_MD_BAD_COLUMN, "dataset_name": "thermo"},
        )
        assert first.status_code == 200
        ds_id = first.json()["dataset"]["id"]
        # Before attach: no source → nothing to check → [] (not a false issue).
        pre = client.get(f"/api/datasets/{ds_id}/validate-design")
        assert pre.status_code == 200
        assert pre.json()["validation_issues"] == []

        assert (
            client.post(
                f"/api/datasets/{ds_id}/source",
                files={"files": ("data.csv", b"SID,composition\n1,Bi2Te3\n", "text/csv")},
            ).status_code
            == 200
        )
        # After attach: the same read-only endpoint flags the bad `comp` column with
        # a "did you mean" — no re-materialize needed.
        post = client.get(f"/api/datasets/{ds_id}/validate-design")
        assert post.status_code == 200
        issues = post.json()["validation_issues"]
        assert any("comp" in m for m in issues), issues
        assert any("composition" in m for m in issues), issues

    # A missing dataset is a 404 (not an empty advisory).
    with TestClient(app, headers=_AUTH) as client:
        assert client.get("/api/datasets/nope/validate-design").status_code == 404


def test_validate_design_endpoint_clean_design_returns_empty(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """A design whose every column IS present returns [] after attach.

    Reuses the same RML (which references `comp` + `SID`) but attaches a header that
    actually HAS `comp`, so the column check passes — proving the endpoint returns []
    for a correct design, not only when there is no RML.
    """
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        first = client.post(
            "/api/materialize",
            json={"proposal_md": _MATERIALIZE_MD_BAD_COLUMN, "dataset_name": "thermo"},
        )
        assert first.status_code == 200
        ds_id = first.json()["dataset"]["id"]
        assert (
            client.post(
                f"/api/datasets/{ds_id}/source",
                files={"files": ("data.csv", b"SID,comp\n1,Bi2Te3\n", "text/csv")},
            ).status_code
            == 200
        )
        got = client.get(f"/api/datasets/{ds_id}/validate-design")
        assert got.status_code == 200
        assert got.json()["validation_issues"] == []


def test_settings_iri_base(tmp_path: Path) -> None:
    """ADR instance-iri-base.md: unset -> the RFC 2606 .invalid fallback (never
    someone else's namespace); set -> normalized (trailing slash stripped)."""
    assert _settings(tmp_path).iri_base == "https://asterism.invalid"
    s = _settings(tmp_path)
    env = {"ASTERISM_IRI_BASE": "https://data.lab.jp/asterism/"}
    from asterism_api.main import Settings

    configured = Settings({**env, "CSV2RDF_DROP_ROOT": str(tmp_path / "csv")})
    assert configured.iri_base == "https://data.lab.jp/asterism"
    assert s.iri_base != configured.iri_base


def test_instance_info_is_public(
    tmp_path: Path, healthy_client: OxigraphClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/api/instance (ADR instance-iri-base.md): readable WITHOUT the write
    token (the base is embedded in every minted IRI anyway), and flags the
    unconfigured .invalid default so the settings UI can warn."""
    # Pin the pandoc probe: the exact body below must not depend on whether the
    # machine running the tests happens to have pandoc installed.
    monkeypatch.setattr("asterism.documents.pandoc_available", lambda: False)
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app) as client:  # deliberately no _AUTH header
        r = client.get("/api/instance")
        assert r.status_code == 200
        assert r.json() == {
            "iri_base": "https://asterism.invalid",
            "iri_base_configured": False,
            # No desktop shell started this backend: no version to report, and
            # the About surface hides the update check rather than guessing.
            "app_version": None,
            "desktop": False,
            # Protected deployment, and this caller sent no token: this is the
            # one case where the settings write-token field is worth showing.
            "write_gate": "token_required",
            # Neither converter is here (pandoc pinned absent above, no Docling
            # URL in the test settings): the UI must not offer Word or PDF.
            "can_convert_docx": False,
            "can_convert_pdf": False,
        }


def test_instance_info_reports_what_documents_it_can_convert(
    tmp_path: Path, healthy_client: OxigraphClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The UI offers Word / PDF only where a drop would actually convert, so
    the answer follows what this install HAS — pandoc for .docx, a configured
    Docling sidecar for .pdf — each on its own, and never `desktop`: a dev
    compose has pandoc and no Docling, the desktop bundle ships neither."""
    cfg = _settings(tmp_path)
    cfg.app_version = "0.13.1"  # a desktop build is not "cannot convert" by itself
    cfg.docling_url = None
    monkeypatch.setattr("asterism.documents.pandoc_available", lambda: True)
    app = build_app(cfg, oxigraph_client=healthy_client, start_watcher=False)
    with TestClient(app) as client:
        body = client.get("/api/instance").json()
    assert body["desktop"] is True
    assert (body["can_convert_docx"], body["can_convert_pdf"]) == (True, False)

    cfg = _settings(tmp_path)
    cfg.docling_url = "http://docling:8090"
    monkeypatch.setattr("asterism.documents.pandoc_available", lambda: False)
    app = build_app(cfg, oxigraph_client=healthy_client, start_watcher=False)
    with TestClient(app) as client:
        body = client.get("/api/instance").json()
    assert body["desktop"] is False
    assert (body["can_convert_docx"], body["can_convert_pdf"]) == (False, True)


def test_instance_write_gate_reflects_the_caller(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """The settings UI asks for a write token ONLY when pasting one would change
    something. A caller that already carries it (desktop injects on loopback,
    production caddy injects after its session gate) is 'authorized'; with no
    server-side token the gate is 'closed' for everyone."""
    protected = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(protected, headers=_AUTH) as client:
        assert client.get("/api/instance").json()["write_gate"] == "authorized"
    with TestClient(protected, headers={"Authorization": f"Bearer {_TEST_TOKEN}"}) as client:
        assert client.get("/api/instance").json()["write_gate"] == "authorized"
    with TestClient(protected, headers={"X-Asterism-Token": "wrong"}) as client:
        assert client.get("/api/instance").json()["write_gate"] == "token_required"

    unprotected = _settings(tmp_path)
    unprotected.api_token = None
    app = build_app(unprotected, oxigraph_client=healthy_client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        assert client.get("/api/instance").json()["write_gate"] == "closed"


def test_instance_info_reports_desktop_version(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """The Tauri shell passes its bundle version as ASTERISM_APP_VERSION when it
    spawns this backend — that is how the SPA (a remote 127.0.0.1 origin with no
    Tauri IPC) learns which build it is running."""
    cfg = _settings(tmp_path)
    cfg.app_version = "0.13.1"
    app = build_app(cfg, oxigraph_client=healthy_client, start_watcher=False)
    with TestClient(app) as client:
        body = client.get("/api/instance").json()
    assert body["app_version"] == "0.13.1"
    assert body["desktop"] is True


def test_update_check_is_desktop_only(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """A server/web install has no bundle to update: the endpoint is absent
    rather than reporting on a release feed that does not apply to it."""
    app = build_app(
        _settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False
    )
    with TestClient(app) as client:
        assert client.get("/api/desktop/update-check").status_code == 404


@pytest.mark.parametrize(
    ("current", "latest", "expected"),
    [
        ("0.13.1", "0.13.2", True),
        ("0.13.2", "0.13.2", False),
        # A build ahead of the feed (local dev) must not claim an update.
        ("0.14.0", "0.13.2", False),
        # Feeds may prefix the tag; ordering is by number, not string.
        ("0.9.0", "v0.10.0", True),
    ],
)
def test_update_check_compares_versions(
    tmp_path: Path,
    healthy_client: OxigraphClient,
    monkeypatch: pytest.MonkeyPatch,
    current: str,
    latest: str,
    expected: bool,
) -> None:
    """Reads the same updater manifest the native updater installs from, and
    only reports — downloading/installing stays with the signed native path."""
    cfg = _settings(tmp_path)
    cfg.app_version = current

    def fake_get(self: httpx.AsyncClient, url: str) -> httpx.Response:
        assert url == cfg.updater_feed
        return httpx.Response(200, json={"version": latest}, request=httpx.Request("GET", url))

    async def get(self: httpx.AsyncClient, url: str) -> httpx.Response:
        return fake_get(self, url)

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    app = build_app(cfg, oxigraph_client=healthy_client, start_watcher=False)
    with TestClient(app) as client:
        body = client.get("/api/desktop/update-check").json()
    assert body == {"current": current, "latest": latest.lstrip("v"), "update_available": expected}


def test_update_check_reports_unreachable_feed(
    tmp_path: Path, healthy_client: OxigraphClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Offline / rate-limited: fail loudly (502) — never a wrong 'up to date'."""
    cfg = _settings(tmp_path)
    cfg.app_version = "0.13.1"

    async def boom(self: httpx.AsyncClient, url: str) -> httpx.Response:
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx.AsyncClient, "get", boom)
    app = build_app(cfg, oxigraph_client=healthy_client, start_watcher=False)
    with TestClient(app) as client:
        assert client.get("/api/desktop/update-check").status_code == 502


# ---------------------------------------------------------------------------
# object-cards-ui.md（契約 contract_pr_c.md §0.1）— 統合段の配線そのものを検証する。
# class_schema_routes / cards_routes / place_routes 自身のテストは並列段が用意した
# 専用テストファイルにあり（各ファイルが自分で register_<name>(app, settings) を
# 呼ぶ）、ここで確かめるのはそれとは別のこと: 素の build_app() だけで — 誰も
# register_ を手で呼ばなくても — 3 モジュールが配線され、既存ルートと 1 つも
# 衝突していないこと。
# ---------------------------------------------------------------------------


def test_build_app_wires_object_cards_routes_without_any_manual_register_call(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    app = build_app(_settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False)

    seen: dict[tuple[str, str], int] = {}
    for route in app.routes:
        path = getattr(route, "path", None)
        if path is None:
            continue
        for method in getattr(route, "methods", None) or ():
            seen[(method, path)] = seen.get((method, path), 0) + 1

    # 1 つの (method, path) につき登録は必ず 1 回だけ — 既存ルートとの衝突が
    # あれば、ここが真っ先に 2 になる。
    duplicates = {key: count for key, count in seen.items() if count > 1}
    assert duplicates == {}

    expected = {
        ("GET", "/api/classes/schema"),
        ("POST", "/api/cards/run"),
        ("GET", "/api/subjects/resolve"),
        ("GET", "/api/subjects/search"),
        ("GET", "/api/subjects/default-cards"),
        ("GET", "/api/sets/default-cards"),
        ("POST", "/api/sets/resolve"),
        ("GET", "/api/appdata/subjects"),
        ("PUT", "/api/appdata/subjects/{subject_id}"),
        ("DELETE", "/api/appdata/subjects/{subject_id}"),
        ("POST", "/api/place/inspect"),
        ("POST", "/api/place/subjects"),
        ("POST", "/api/place/commit"),
    }
    assert expected <= set(seen)


def test_build_app_object_cards_routes_answer_over_http(
    tmp_path: Path, healthy_client: OxigraphClient
) -> None:
    """1 本だけ実際に叩いて確認する — 配線が「ルートは載っているが実は 2 度
    register されて後勝ちの空実装に化けている」ような事故ではないこと。未知の
    class_iri は §2 の契約どおり 404 になる。"""
    app = build_app(_settings(tmp_path), oxigraph_client=healthy_client, start_watcher=False)
    with TestClient(app, headers={"X-Asterism-Token": _TEST_TOKEN}) as client:
        resp = client.get(
            "/api/classes/schema", params={"class_iri": "https://example.org/does-not-exist"}
        )
    assert resp.status_code == 404
