"""Tests for the human-gated substrate ingest (Phase 5 #15).

``POST /api/datasets/{id}/ingest`` runs the dataset's persisted RML through
Morph-KGC and streams the result straight into the dataset's canonical named graph
(staged, not yet citable) as a background job (202 + job_id; progress + done over
SSE). Promotion then flips a control-graph flag — no MOVE (memory-bounded promote).
We monkeypatch the Morph-KGC file-output step (``substrate.materialize_to_nt_file``)
so the tests need neither the optional ``morph-kgc`` extra nor real CSVs, and use
the MockTransport Oxigraph client so the chunked ``/store`` POSTs (and the graph
``DROP`` / control writes) are observable.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path

import httpx
import pytest
from asterism import substrate
from asterism.documents import pandoc_version
from asterism.metadata import build_metadata_graph, metadata_turtle, project_mie_yaml
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from fastapi.testclient import TestClient
from watchfiles import Change

from asterism_api import registry, togomcp_sync
from asterism_api.main import Settings, _append_watch_loop, _sanitize_document_name, build_app

_NO_PANDOC = pandoc_version() is None

# Mutating routes are token-gated (fail-closed); tests send _AUTH by default.
_TEST_TOKEN = "test-token"
_AUTH = {"X-Asterism-Token": _TEST_TOKEN}


def _settings(tmp: Path) -> Settings:
    s = Settings(
        {
            "CSV2RDF_DROP_ROOT": str(tmp / "csv"),
            "CSV2RDF_RDF_ROOT": str(tmp / "rdf"),
            "CSV2RDF_ERROR_ROOT": str(tmp / "errors"),
            "CSV2RDF_JOBS_LOG": str(tmp / "jobs.jsonl"),
            "CSV2RDF_REGISTRY_ROOT": str(tmp / "registry"),
            "CSV2RDF_OXIGRAPH_URL": "http://test",
            "CSV2RDF_SETTLE_S": "0.0",
        }
    )
    s.api_token = _TEST_TOKEN
    return s


class _RecordingOxi:
    """OxigraphClient backed by a transport that records /store + /update calls."""

    def __init__(self) -> None:
        self.store_calls: list[str | None] = []
        self.updates: list[str] = []
        self.store_bodies: dict[str | None, bytes] = {}  # graph -> 最後に POST された中身

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/store":
                self.store_calls.append(request.url.params.get("graph"))
                self.store_bodies[request.url.params.get("graph")] = request.content
                return httpx.Response(204)
            if request.url.path == "/update":
                self.updates.append(request.content.decode())
                return httpx.Response(204)
            return httpx.Response(
                200,
                text=json.dumps({"head": {}, "boolean": True}),
                headers={"content-type": "application/sparql-results+json"},
            )

        inner = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://test"
        )
        self.client = OxigraphClient(OxigraphConfig(base_url="http://test"), client=inner)


# ---- background-job ingest helpers (the endpoint returns 202 + job_id, then
# materialize + chunked upload run as a job whose SSE stream carries progress +
# the done result; see ADR scalable-declarative-ingestion.md / jobs.py) --------


def _parse_sse(text: str) -> list[tuple[str, dict]]:
    """Parse an SSE response body into ``[(event_name, data_dict), ...]``."""
    out: list[tuple[str, dict]] = []
    name = ""
    for line in text.splitlines():
        if line.startswith("event:"):
            name = line[len("event:") :].strip()
        elif line.startswith("data:"):
            out.append((name, json.loads(line[len("data:") :].strip())))
    return out


def _fake_nt_materializer(*, triples: int = 1):
    """A stand-in for ``substrate.materialize_to_nt_file`` that writes N triples.

    Avoids needing morph-kgc / real CSVs; the streaming load then runs for real
    against the recording client.
    """

    def _materialize(
        rml_ttl, csv_dir, *, udfs_path=None, work_dir=None, run_id=None, should_cancel=None
    ) -> Path:
        out = Path(work_dir) / "out.nt"
        out.write_bytes(
            b"".join(
                f"<https://ex/paper/{i}> <https://schema.org/name> \"p{i}\" .\n".encode()
                for i in range(triples)
            )
        )
        return out

    return _materialize


def _drive_ingest(client, dataset_id: str, files=None) -> tuple[int, list[tuple[str, dict]]]:
    """POST the ingest, then (if 202) drain its SSE stream. Returns (status, events)."""
    r = client.post(f"/api/datasets/{dataset_id}/ingest", files=files or None)
    if r.status_code != 202:
        return r.status_code, []
    job_id = r.json()["job_id"]
    events = _parse_sse(client.get(f"/api/jobs/{job_id}/stream").text)
    return 202, events


_RML = (
    "@prefix rr:  <http://www.w3.org/ns/r2rml#> .\n"
    "@prefix rml: <http://semweb.mmlab.be/ns/rml#> .\n"
    "@prefix ql:  <http://semweb.mmlab.be/ns/ql#> .\n"
    '<#M> a rr:TriplesMap ;\n'
    '  rml:logicalSource [ rml:source "papers.csv" ; rml:referenceFormulation ql:CSV ] ;\n'
    '  rr:subjectMap [ rr:template "https://ex/paper/{SID}" ] .\n'
)


def _save_dataset_with_rml(tmp: Path, rml: str = _RML) -> str:
    """Persist a dataset carrying an RML mapping; return its id."""
    return registry.save_dataset(
        tmp / "registry",
        "demo",
        {
            "diagram.md": "classDiagram\n  class Paper",
            "model.yaml": "- Paper:",
            "mie.yaml": "schema_info:\n  title: x",
            "mapping.rml.ttl": rml,
        },
        complete=True,
        warnings=[],
        traps=[],
        exit_code=0,
        created_at="2026-06-03T00:00:00+00:00",
    )["id"]


def test_save_dataset_persists_rml_and_flags_has_rml(tmp_path: Path) -> None:
    dataset_id = _save_dataset_with_rml(tmp_path)
    loaded = registry.load_dataset(tmp_path / "registry", dataset_id)
    assert loaded is not None
    assert "rr:TriplesMap" in loaded["artifacts"]["mapping.rml.ttl"]
    assert loaded["meta"]["has_rml"] is True
    assert loaded["meta"]["ingested"] is False


def test_ingest_happy_path_streams_canonical_with_progress(tmp_path: Path, monkeypatch) -> None:
    dataset_id = _save_dataset_with_rml(tmp_path)
    monkeypatch.setattr(substrate, "materialize_to_nt_file", _fake_nt_materializer(triples=1))
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    # part5: the first ingest streams into a fresh version graph v1 (staged, not yet
    # citable — the live graph, if any, is untouched, so there is no DROP).
    graph_iri = substrate.versioned_graph_iri(dataset_id, 1)
    with TestClient(app, headers=_AUTH) as client:
        status, events = _drive_ingest(
            client, dataset_id, {"files": ("papers.csv", b"SID\n1\n", "text/csv")}
        )
        assert status == 202
        assert "done" in [n for n, _ in events], events
        result = next(d for n, d in events if n == "done")["result"]
        assert result["graph_kind"] == "staged"
        assert result["graph_iri"] == graph_iri
        assert result["triple_count"] == 1
        assert result["dataset"]["ingested"] is True
        assert result["dataset"]["promoted"] is False  # staged, awaits a promote gate
        # progress frames: a materialize phase then an upload phase reaching total
        running = [d for n, d in events if n == "running"]
        assert any(d.get("phase") == "materialize" for d in running)
        assert any(
            d.get("phase") == "upload" and d.get("done") == d.get("total") for d in running
        )
    # chunk(s) POSTed to the canonical named graph, then the description graph
    # (ADR dataset-description-in-the-store.md §4: an unpublished dataset's
    # ingest projects metadata.ttl too); meta on disk updated.
    assert oxi.store_calls == [graph_iri, substrate.meta_graph_iri(dataset_id)]
    meta = json.loads((tmp_path / "registry" / dataset_id / "meta.json").read_text())
    assert meta["ingested"] is True
    assert meta["triple_count"] == 1


def test_ingest_missing_column_returns_422_with_issues(tmp_path: Path) -> None:
    # Design validation runs SYNCHRONOUSLY (no background job): an RML that
    # references a column the persisted CSV lacks gets a clear 422 whose body
    # carries a structured `issues` list — never an opaque Morph-KGC crash.
    rml = (
        "@prefix rr:  <http://www.w3.org/ns/r2rml#> .\n"
        "@prefix rml: <http://semweb.mmlab.be/ns/rml#> .\n"
        "@prefix ql:  <http://semweb.mmlab.be/ns/ql#> .\n"
        '<#M> a rr:TriplesMap ;\n'
        '  rml:logicalSource [ rml:source "papers.csv" ; rml:referenceFormulation ql:CSV ] ;\n'
        '  rr:subjectMap [ rr:template "https://ex/paper/{SID}" ] ;\n'
        '  rr:predicateObjectMap [ rr:predicate <https://ex/p> ;\n'
        '    rr:objectMap [ rml:reference "project_slug" ] ] .\n'
    )
    dataset_id = _save_dataset_with_rml(tmp_path, rml=rml)
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        # Persist a CSV whose header is SID,project_names (no project_slug).
        assert (
            client.post(
                f"/api/datasets/{dataset_id}/source",
                files={"files": ("papers.csv", b"SID,project_names\n1,p\n", "text/csv")},
            ).status_code
            == 200
        )
        r = client.post(f"/api/datasets/{dataset_id}/ingest")
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert isinstance(detail["issues"], list)
        assert any("project_slug" in m for m in detail["issues"])
        # The "did you mean" suggestion surfaces the real, similar column.
        assert any("project_names" in m for m in detail["issues"])
    # No streaming POST happened — the request was rejected before the job started.
    assert oxi.store_calls == []


_JATS_DOC = (
    '<?xml version="1.0"?><article><front><article-meta>'
    '<article-id pub-id-type="pmcid">PMC-DEMO</article-id>'
    "<title-group><article-title>Demo</article-title></title-group>"
    "</article-meta></front><body>"
    '<sec id="s1"><title>1. Introduction</title><p>One sentence here. And another.</p></sec>'
    '<sec id="s2"><title>2. Methods</title><p>Measured under argon. Cited verbatim.</p></sec>'
    "</body></article>"
)


def _save_document_dataset(tmp: Path, name: str = "docdemo") -> str:
    """Persist a DOCUMENT (JATS) dataset: source_kind=xml, an .xml source, no RML."""
    dataset_id = registry.save_dataset(
        tmp / "registry",
        name,
        {"diagram.md": "classDiagram\n  class Document"},
        complete=True,
        warnings=[],
        traps=[],
        exit_code=0,
        created_at="2026-06-12T00:00:00+00:00",
    )["id"]
    sdir = registry.source_dir(tmp / "registry", dataset_id)
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "paper.xml").write_text(_JATS_DOC, encoding="utf-8")
    registry.mark_source_saved(tmp / "registry", dataset_id, ["paper.xml"])
    return dataset_id


def test_ingest_document_path_structures_to_sentences(tmp_path: Path) -> None:
    # A JATS document dataset (source_kind=xml) ingests via the deterministic
    # structurer (asterism.documents) — NO RML, NO morph-kgc — and streams a
    # sentence-level doco/nif graph into the staged version graph.
    dataset_id = _save_document_dataset(tmp_path)
    assert registry.load_dataset(tmp_path / "registry", dataset_id)["meta"]["source_kind"] == "xml"
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    graph_iri = substrate.versioned_graph_iri(dataset_id, 1)
    with TestClient(app, headers=_AUTH) as client:
        status, events = _drive_ingest(client, dataset_id)  # no upload — reuse persisted source
        assert status == 202, events
        result = next(d for n, d in events if n == "done")["result"]
        assert result["graph_iri"] == graph_iri
        # paper + 2 sections + 2 paragraphs + 4 sentences + context + parse activity …
        assert result["triple_count"] > 10
    assert oxi.store_calls == [graph_iri]


def test_ingest_document_without_rml_is_ok(tmp_path: Path) -> None:
    # The "no RML mapping" 400 must NOT fire for a document dataset (the RML
    # requirement is CSV/JSON-only; documents take the structurer path).
    dataset_id = _save_document_dataset(tmp_path, "docnoml")
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        status, _ = _drive_ingest(client, dataset_id)
        assert status == 202


def test_create_document_dataset_attaches_tools_and_ingests(tmp_path: Path) -> None:
    # POST /api/documents creates a document dataset from an uploaded JATS (no
    # schema design), auto-attaches the recall tools, and is then ingestable.
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/documents",
            data={"name": "My Paper"},
            files={"files": ("paper.xml", _JATS_DOC.encode(), "application/xml")},
        )
        assert r.status_code == 201, r.text
        dataset_id = r.json()["dataset_id"]
        assert r.json()["dataset"]["source_kind"] == "xml"
        # the recall tools were auto-attached (queryable from the catalog tools tab)
        tools = client.get(f"/api/datasets/{dataset_id}/tools").json()["tools"]
        assert {t["name"] for t in tools} >= {"search_text", "quote_with_citation"}
        # and the document ingests through the structurer (no RML)
        status, events = _drive_ingest(client, dataset_id)
        assert status == 202, events
        assert next(d for n, d in events if n == "done")["result"]["triple_count"] > 10


def test_create_document_rolls_back_on_non_http_error(tmp_path: Path, monkeypatch) -> None:
    # A failure DURING source persistence must leave NO orphan dataset — even when it
    # is NOT an HTTPException (a client disconnect mid-upload, an OSError on a full
    # disk). The old narrow `except HTTPException` let those escape, orphaning the
    # just-created (source-less) record for a re-upload to duplicate.
    import asterism_api.main as main_mod

    async def _boom(*_a, **_k):
        raise OSError("disk full")  # a non-HTTPException raised mid-upload

    monkeypatch.setattr(main_mod, "_persist_source_uploads", _boom)
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client, pytest.raises(OSError):
        client.post(
            "/api/documents",
            data={"name": "Doomed"},
            files={"files": ("paper.xml", _JATS_DOC.encode(), "application/xml")},
        )
    # The just-created record was rolled back — no source-less orphan remains.
    assert registry.list_datasets(tmp_path / "registry") == []


def test_create_document_rolls_back_on_http_error(tmp_path: Path, monkeypatch) -> None:
    # The existing HTTPException rollback still fires (now via the finally guard): a
    # persistence failure surfaced as an HTTPException also leaves no orphan.
    from fastapi import HTTPException

    import asterism_api.main as main_mod

    async def _boom(*_a, **_k):
        raise HTTPException(400, "bad source")

    monkeypatch.setattr(main_mod, "_persist_source_uploads", _boom)
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/documents",
            data={"name": "Doomed"},
            files={"files": ("paper.xml", _JATS_DOC.encode(), "application/xml")},
        )
        assert r.status_code == 400
    assert registry.list_datasets(tmp_path / "registry") == []


# ---- PDF (Docling sidecar) path -------------------------------------------------
# A .pdf is persisted RAW and converted by the Docling sidecar at INGEST (the slow ML
# step lives in the async job). The sidecar is mocked here so the tests need no torch.
_PDF_BYTES = b"%PDF-1.7\n%minimal test pdf\n"


def _settings_with_docling(tmp: Path, url: str | None) -> Settings:
    s = _settings(tmp)
    s.docling_url = url
    return s


def _save_document_dataset_pdf(tmp: Path, name: str = "pdfdemo") -> str:
    """Persist a DOCUMENT dataset whose source is a RAW .pdf (source_kind=xml)."""
    dataset_id = registry.save_dataset(
        tmp / "registry",
        name,
        {"diagram.md": "classDiagram\n  class Document"},
        complete=True,
        warnings=[],
        traps=[],
        exit_code=0,
        created_at="2026-06-15T00:00:00+00:00",
    )["id"]
    sdir = registry.source_dir(tmp / "registry", dataset_id)
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "paper.pdf").write_bytes(_PDF_BYTES)
    registry.mark_source_saved(tmp / "registry", dataset_id, ["paper.pdf"])
    return dataset_id


def test_create_document_dataset_from_pdf_persists_raw(tmp_path: Path) -> None:
    # POST /api/documents with a .pdf: the RAW PDF is persisted (NOT converted at create
    # — the slow Docling step happens in the async ingest job), source_kind=xml.
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/documents",
            data={"name": "My PDF"},
            files={"files": ("paper.pdf", _PDF_BYTES, "application/pdf")},
        )
        assert r.status_code == 201, r.text
        dataset_id = r.json()["dataset_id"]
        assert r.json()["dataset"]["source_kind"] == "xml"
    sdir = registry.source_dir(tmp_path / "registry", dataset_id)
    assert (sdir / "paper.pdf").read_bytes() == _PDF_BYTES  # raw, not converted at create


def test_ingest_pdf_without_sidecar_is_422(tmp_path: Path) -> None:
    # A .pdf source with no ASTERISM_DOCLING_URL fails fast with a clear 422 (graceful
    # degrade, like absent pandoc) — synchronously, before any background job starts.
    dataset_id = _save_document_dataset_pdf(tmp_path, "pdfnosc")
    oxi = _RecordingOxi()
    app = build_app(
        _settings_with_docling(tmp_path, None), oxigraph_client=oxi.client, start_watcher=False
    )
    with TestClient(app, headers=_AUTH) as client:
        status, _ = _drive_ingest(client, dataset_id)
        assert status == 422


def test_ingest_pdf_converts_via_sidecar(tmp_path: Path, monkeypatch) -> None:
    # With the sidecar configured, the ingest job converts the PDF (sidecar mocked),
    # emits a "converting" progress phase, structures to sentences, and discloses the
    # conversion (a .conversion sidecar so a snapshot re-ingest reproduces provenance, A7).
    def _fake_convert(pdf_bytes, *, sidecar_url, timeout=600.0):
        assert pdf_bytes == _PDF_BYTES and sidecar_url == "http://docling-test"
        return _JATS_DOC, "docling/2.x (test; ocr=off)"

    monkeypatch.setattr("asterism.documents.convert_pdf_to_jats", _fake_convert)
    dataset_id = _save_document_dataset_pdf(tmp_path, "pdfok")
    oxi = _RecordingOxi()
    app = build_app(
        _settings_with_docling(tmp_path, "http://docling-test"),
        oxigraph_client=oxi.client,
        start_watcher=False,
    )
    with TestClient(app, headers=_AUTH) as client:
        status, events = _drive_ingest(client, dataset_id)
        assert status == 202, events
        running = [d for n, d in events if n == "running"]
        assert any(d.get("phase") == "converting" for d in running), running
        assert next(d for n, d in events if n == "done")["result"]["triple_count"] > 10
    sdir = registry.source_dir(tmp_path / "registry", dataset_id)
    conv = json.loads((sdir / "paper.pdf.conversion").read_text(encoding="utf-8"))
    assert conv["sourceFormat"] == "pdf" and conv["converter"].startswith("docling/")
    # the conversion is kept beside the PDF — "この論文から問いを提案" (10b) reads it afterwards
    assert (sdir / "paper.pdf.jats").read_text(encoding="utf-8") == _JATS_DOC


def test_sanitize_document_name_accepts_any_filename() -> None:
    san = _sanitize_document_name
    assert san("ma11040649.pdf") == "ma11040649.pdf"  # already safe — unchanged
    assert san("10+3390__ma11040649.pdf") == "10-3390__ma11040649.pdf"  # '+' → '-'
    assert san("Report (final v2).docx") == "Report-final-v2.docx"  # spaces / parens
    assert san("paper.PDF").endswith(".pdf")  # extension lowercased
    # An all-non-ASCII stem is disambiguated by a deterministic hash of the original
    # name: distinct uploads stay distinct, the same upload stays idempotent.
    a, b = san("会議メモ.pdf"), san("議事録.pdf")
    assert a != b and a == san("会議メモ.pdf")
    # Path traversal / separators never survive — always one safe component.
    for n in ["a/b/c.pdf", "../../etc/passwd.pdf", "   .pdf", "日本語.docx"]:
        assert re.fullmatch(r"[A-Za-z0-9._-]+\.(pdf|docx|xml)", san(n)), n


def test_create_document_accepts_messy_filename(tmp_path: Path) -> None:
    # The friend uploads a document with a human filename (spaces / parens / '+') — it is
    # slugified, not rejected (documents are not RML-referenced). CSV/JSON stay strict.
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/documents",
            data={"name": "Messy name"},
            files={"files": ("10+3390 (v2).xml", _JATS_DOC.encode(), "application/xml")},
        )
        assert r.status_code == 201, r.text
        dataset_id = r.json()["dataset_id"]
        assert r.json()["dataset"]["source_kind"] == "xml"
    sdir = registry.source_dir(tmp_path / "registry", dataset_id)
    names = [p.name for p in sdir.iterdir() if p.is_file()]
    assert names and all(
        re.fullmatch(r"[A-Za-z0-9._-]+\.(xml|docx|pdf)(\.conversion)?", n) for n in names
    ), names


def test_create_document_still_rejects_unknown_extension(tmp_path: Path) -> None:
    # Sanitization relaxes the NAME, not the KIND — a non-document extension is still 400.
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/documents",
            data={"name": "x"},
            files={"files": ("notes.txt", b"hello", "text/plain")},
        )
        assert r.status_code == 400


def test_create_document_dataset_multiple_files(tmp_path: Path) -> None:
    # Select MORE than one document at once → ONE dataset holding both; ingest structures
    # every source (the accumulating "定例ミーティング" model).
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/documents",
            data={"name": "Two docs"},
            files=[
                ("files", ("a.xml", _JATS_DOC.encode(), "application/xml")),
                ("files", ("b.xml", _JATS_DOC2.encode(), "application/xml")),
            ],
        )
        assert r.status_code == 201, r.text
        dataset_id = r.json()["dataset_id"]
        assert len(r.json()["source_files"]) == 2
        status, events = _drive_ingest(client, dataset_id)
        assert status == 202, events
        result = next(d for n, d in events if n == "done")["result"]
        assert result["triple_count"] > 20  # both documents structured into one graph


def test_rename_dataset_changes_display_name_only(tmp_path: Path) -> None:
    # Rename touches only the human label; the id (IRI seed / data identity) is immutable.
    dataset_id = _save_document_dataset(tmp_path, "old name")
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(f"/api/datasets/{dataset_id}/rename", json={"name": "Brand New Name"})
        assert r.status_code == 200, r.text
        assert r.json()["dataset"]["name"] == "Brand New Name"
        assert r.json()["dataset"]["id"] == dataset_id  # id unchanged
        blank = client.post(f"/api/datasets/{dataset_id}/rename", json={"name": "  "})
        assert blank.status_code == 400  # empty name rejected
        missing = client.post("/api/datasets/does-not-exist/rename", json={"name": "x"})
        assert missing.status_code == 404  # unknown dataset
    meta = json.loads((tmp_path / "registry" / dataset_id / "meta.json").read_text())
    assert meta["name"] == "Brand New Name"


_JATS_DOC2 = (
    '<?xml version="1.0"?><article><front><article-meta>'
    '<article-id pub-id-type="pmcid">PMC-DEMO2</article-id>'
    "<title-group><article-title>Demo Two</article-title></title-group>"
    "</article-meta></front><body>"
    '<sec id="s1"><title>1. Notes</title><p>Second document sentence. Another one here.</p></sec>'
    "</body></article>"
)


def _add_xml_source(tmp: Path, dataset_id: str, filename: str, xml: str) -> None:
    sdir = registry.source_dir(tmp / "registry", dataset_id)
    (sdir / filename).write_text(xml, encoding="utf-8")
    files = sorted(p.name for p in registry.list_source_files(tmp / "registry", dataset_id))
    registry.mark_source_saved(tmp / "registry", dataset_id, files)


def test_ingest_document_multi_source_structures_every_doc(tmp_path: Path) -> None:
    # A document dataset can hold MORE THAN ONE document (a "定例ミーティング" of
    # accumulated minutes); ingest must structure EVERY .xml source so a snapshot
    # re-ingest reproduces the whole feed (consistent with incremental append).
    two_doc = _save_document_dataset(tmp_path, "twodoc")
    _add_xml_source(tmp_path, two_doc, "paper2.xml", _JATS_DOC2)
    solo = _save_document_dataset(tmp_path, "solo")  # single-document baseline
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        _, e1 = _drive_ingest(client, solo)
        solo_triples = next(d for n, d in e1 if n == "done")["result"]["triple_count"]
        status, events = _drive_ingest(client, two_doc)
        assert status == 202, events
        two_triples = next(d for n, d in events if n == "done")["result"]["triple_count"]
    # both documents were structured into the one staged graph → strictly more triples
    assert two_triples > solo_triples


def test_append_document_requires_promoted(tmp_path: Path) -> None:
    # Append grows an already-citable feed: a not-yet-promoted document dataset is 409.
    dataset_id = _save_document_dataset(tmp_path, "notpromoted")
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            f"/api/datasets/{dataset_id}/documents",
            files={"file": ("paper2.xml", _JATS_DOC2.encode(), "application/xml")},
        )
        assert r.status_code == 409, r.text
    assert oxi.store_calls == []  # nothing merged before the gate


def test_append_pdf_keeps_the_conversion_beside_the_pdf(tmp_path: Path, monkeypatch) -> None:
    # Appending a PDF to a promoted document dataset keeps the sidecar's JATS as
    # ``<name>.pdf.jats`` (the question suggestion reads a PDF's abstract/conclusion from it).
    monkeypatch.setattr(
        "asterism.documents.convert_pdf_to_jats",
        lambda pdf_bytes, *, sidecar_url, timeout=600.0: (_JATS_DOC2, "docling/2.x (test)"),
    )
    dataset_id = _save_document_dataset(tmp_path, "appendpdf")
    registry.mark_promoted(
        tmp_path / "registry", dataset_id, triples_promoted=1,
        alignment={"predicates": {"reuse": [], "new": []}, "classes": {"reuse": [], "new": []}},
        promoted_at="2026-01-01T00:00:00",
    )  # fmt: skip
    oxi = _RecordingOxi()
    app = build_app(
        _settings_with_docling(tmp_path, "http://docling-test"),
        oxigraph_client=oxi.client,
        start_watcher=False,
    )
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            f"/api/datasets/{dataset_id}/documents",
            files={"file": ("added.pdf", _PDF_BYTES, "application/pdf")},
        )
        assert r.status_code == 200, r.text
    sdir = registry.source_dir(tmp_path / "registry", dataset_id)
    assert (sdir / "added.pdf.jats").read_text(encoding="utf-8") == _JATS_DOC2


def test_append_document_rejects_non_document_dataset(tmp_path: Path) -> None:
    # A CSV/RML dataset is not a document dataset — appending a document is 400.
    dataset_id = _save_dataset_with_rml(tmp_path)
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            f"/api/datasets/{dataset_id}/documents",
            files={"file": ("paper.xml", _JATS_DOC.encode(), "application/xml")},
        )
        assert r.status_code == 400, r.text


def test_append_document_404_for_missing_dataset(tmp_path: Path) -> None:
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/datasets/does-not-exist/documents",
            files={"file": ("paper.xml", _JATS_DOC.encode(), "application/xml")},
        )
        assert r.status_code == 404, r.text


def test_create_document_rejects_csv(tmp_path: Path) -> None:
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/documents",
            data={"name": "nope"},
            files={"files": ("data.csv", b"a,b\n1,2\n", "text/csv")},
        )
        assert r.status_code == 400


@pytest.mark.skipif(_NO_PANDOC, reason="pandoc not installed")
def test_create_document_dataset_from_word(tmp_path: Path) -> None:
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    docx = (Path(__file__).resolve().parent / "fixtures" / "sample.docx").read_bytes()
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/documents",
            data={"name": "Sample Agreement"},
            files={"files": ("sample.docx", docx, "application/octet-stream")},
        )
        assert r.status_code == 201, r.text
        meta = r.json()["dataset"]
        assert meta["source_kind"] == "xml"  # converted to JATS
        assert meta["conversion"]["sourceFormat"] == "docx"


@pytest.mark.skipif(_NO_PANDOC, reason="pandoc not installed")
def test_attach_word_docx_converts_to_jats_source(tmp_path: Path) -> None:
    # Attaching a Word .docx converts it to JATS (pandoc), and the resulting .xml
    # becomes the persisted source (source_kind=xml) with the conversion disclosed.
    dataset_id = registry.save_dataset(
        tmp_path / "registry", "worddoc",
        {"diagram.md": "classDiagram\n  class Document"},
        complete=True, warnings=[], traps=[], exit_code=0, created_at="2026-06-12T00:00:00+00:00",
    )["id"]
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    docx = (Path(__file__).resolve().parent / "fixtures" / "sample.docx").read_bytes()
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            f"/api/datasets/{dataset_id}/source",
            files={"files": ("sample.docx", docx, "application/octet-stream")},
        )
        assert r.status_code == 200, r.text
        # the converted document then ingests via the structurer (no RML)
        status, events = _drive_ingest(client, dataset_id)
        assert status == 202, events
        result = next(d for n, d in events if n == "done")["result"]
        assert result["triple_count"] > 5
    meta = json.loads((tmp_path / "registry" / dataset_id / "meta.json").read_text())
    assert meta["source_kind"] == "xml"
    assert meta["conversion"]["sourceFormat"] == "docx"
    assert any(f.endswith(".jats.xml") for f in meta["source_files"])


def test_ingest_unknown_dataset_404(tmp_path: Path) -> None:
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/datasets/does-not-exist/ingest",
            files={"files": ("papers.csv", b"SID\n1\n", "text/csv")},
        )
        assert r.status_code == 404


def test_ingest_dataset_without_rml_422_structured(tmp_path: Path) -> None:
    # An empty RML (the §9 spec did not compile at materialize) must return the
    # SAME structured 422 shape as design validation — `detail.issues` renders
    # as a readable bullet list with a fix path in every ingest surface, and
    # the dataset's persisted compile warnings ride along (the ZEM x gpt-oss
    # live dead-end: an opaque "no declarative RML mapping" 400 string).
    dataset_id = _save_dataset_with_rml(tmp_path, rml="   ")  # blank RML
    meta_path = tmp_path / "registry" / dataset_id / "meta.json"
    meta = json.loads(meta_path.read_text())
    meta["warnings"] = ["The mapping spec could not be compiled to RML (1 issue(s))."]
    meta_path.write_text(json.dumps(meta))
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            f"/api/datasets/{dataset_id}/ingest",
            files={"files": ("papers.csv", b"SID\n1\n", "text/csv")},
        )
        assert r.status_code == 422
        detail = r.json()["detail"]
        assert detail["error"] == "no declarative RML mapping"
        assert any("no compiled RML mapping" in i for i in detail["issues"])
        # The persisted materialize warnings ride along for context.
        assert any("could not be compiled" in i for i in detail["issues"])
    assert oxi.store_calls == []  # nothing loaded


def test_ingest_without_morph_kgc_errors_in_job(tmp_path: Path, monkeypatch) -> None:
    dataset_id = _save_dataset_with_rml(tmp_path)

    def _raise(*_a, **_k):
        raise RuntimeError("morph-kgc is required for substrate ingestion; install ...")

    monkeypatch.setattr(substrate, "materialize_to_nt_file", _raise)
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        status, events = _drive_ingest(
            client, dataset_id, {"files": ("papers.csv", b"SID\n1\n", "text/csv")}
        )
        assert status == 202
        err = next((d for n, d in events if n == "error"), None)
        assert err is not None and "morph-kgc" in err["message"]
    assert oxi.store_calls == []  # nothing loaded


# ---- design-time source persistence (Task E) --------------------------------


def test_attach_source_persists_csv_and_flags_meta(tmp_path: Path) -> None:
    dataset_id = _save_dataset_with_rml(tmp_path)
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            f"/api/datasets/{dataset_id}/source",
            files={"files": ("papers.csv", b"SID\n1\n", "text/csv")},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["source_files"] == ["papers.csv"]
        assert body["dataset"]["has_source"] is True
        assert body["dataset"]["source_files"] == ["papers.csv"]
    # Persisted under <id>/source/ with the exact bytes.
    src = tmp_path / "registry" / dataset_id / "source" / "papers.csv"
    assert src.is_file()
    assert src.read_bytes() == b"SID\n1\n"


def test_source_kind_of_classifies_by_extension() -> None:
    assert registry.source_kind_of(["papers.csv", "samples.csv"]) == "csv"
    assert registry.source_kind_of(["mp.json"]) == "json"
    assert registry.source_kind_of(["a.csv", "b.json"]) == "json"  # any JSON ⇒ json
    assert registry.source_kind_of(["PMC5951533.xml"]) == "xml"  # JATS document source
    assert registry.source_kind_of(["a.csv", "p.xml"]) == "xml"  # any XML ⇒ xml
    assert registry.source_kind_of(["paper.pdf"]) == "xml"  # a PDF is a document source
    assert registry.source_kind_of([]) == "csv"


def test_attach_source_persists_json_and_sets_source_kind(tmp_path: Path) -> None:
    """#19: a JSON source persists and the meta records source_kind="json"."""
    dataset_id = _save_dataset_with_rml(tmp_path)
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            f"/api/datasets/{dataset_id}/source",
            files={"files": ("mp.json", b'[{"mp_id":"mp-1"}]', "application/json")},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["source_files"] == ["mp.json"]
        assert body["dataset"]["has_source"] is True
        assert body["dataset"]["source_kind"] == "json"
    src = tmp_path / "registry" / dataset_id / "source" / "mp.json"
    assert src.is_file()
    assert src.read_bytes() == b'[{"mp_id":"mp-1"}]'


def test_attach_source_rejects_unsupported_extension(tmp_path: Path) -> None:
    # .txt is a tabular source now (ADR source-dialect.md); .md is still rejected.
    dataset_id = _save_dataset_with_rml(tmp_path)
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            f"/api/datasets/{dataset_id}/source",
            files={"files": ("data.md", b"x\n", "text/plain")},
        )
        assert r.status_code == 400


def test_ingest_uses_persisted_json_source(tmp_path: Path, monkeypatch) -> None:
    """#19: a JSON-source dataset ingests from its persisted source (list_source_files
    must pick up .json, not only .csv)."""
    rml = (
        "@prefix rr:  <http://www.w3.org/ns/r2rml#> .\n"
        "@prefix rml: <http://semweb.mmlab.be/ns/rml#> .\n"
        "@prefix ql:  <http://semweb.mmlab.be/ns/ql#> .\n"
        "<#M> a rr:TriplesMap ;\n"
        '  rml:logicalSource [ rml:source "mp.json" ;'
        ' rml:referenceFormulation ql:JSONPath ; rml:iterator "$[*]" ] ;\n'
        '  rr:subjectMap [ rr:template "https://ex/mat/{mp_id}" ] .\n'
    )
    dataset_id = _save_dataset_with_rml(tmp_path, rml=rml)
    captured: dict[str, Path] = {}

    def _materialize(
        rml_ttl, source_dir, *, udfs_path=None, work_dir=None, should_cancel=None
    ) -> Path:
        captured["source_dir"] = Path(source_dir)
        out = Path(work_dir) / "out.nt"
        out.write_bytes(b'<https://ex/mat/mp-1> <https://ex/p> "x" .\n')
        return out

    monkeypatch.setattr(substrate, "materialize_to_nt_file", _materialize)
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        assert (
            client.post(
                f"/api/datasets/{dataset_id}/source",
                files={"files": ("mp.json", b'[{"mp_id":"mp-1"}]', "application/json")},
            ).status_code
            == 200
        )
        status, events = _drive_ingest(client, dataset_id)
        assert status == 202
        result = next(d for n, d in events if n == "done")["result"]
        assert result["triple_count"] == 1
        assert result["graph_kind"] == "staged"
    # the persisted JSON resolved as the source dir handed to morph-kgc
    assert (captured["source_dir"] / "mp.json").is_file()


def test_attach_source_unknown_dataset_404(tmp_path: Path) -> None:
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/datasets/nope-00000000/source",
            files={"files": ("papers.csv", b"SID\n1\n", "text/csv")},
        )
        assert r.status_code == 404


def test_ingest_uses_persisted_source_when_no_upload(tmp_path: Path, monkeypatch) -> None:
    """Task E: a design-stage dataset with persisted source ingests with no re-attach."""
    dataset_id = _save_dataset_with_rml(tmp_path)
    monkeypatch.setattr(substrate, "materialize_to_nt_file", _fake_nt_materializer(triples=1))
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        assert (
            client.post(
                f"/api/datasets/{dataset_id}/source",
                files={"files": ("papers.csv", b"SID\n1\n", "text/csv")},
            ).status_code
            == 200
        )
        # Ingest with NO files uploaded — the persisted source is used.
        status, events = _drive_ingest(client, dataset_id)
        assert status == 202
        result = next(d for n, d in events if n == "done")["result"]
        assert result["triple_count"] == 1
        assert result["graph_kind"] == "staged"
    # ADR dataset-description-in-the-store.md §4: same trailing meta-graph
    # write as the happy-path test above.
    assert oxi.store_calls == [
        substrate.versioned_graph_iri(dataset_id, 1),
        substrate.meta_graph_iri(dataset_id),
    ]


def test_ingest_upload_persists_source_for_reuse(tmp_path: Path, monkeypatch) -> None:
    """An ingest WITH an upload also persists that CSV as the dataset's source."""
    dataset_id = _save_dataset_with_rml(tmp_path)
    monkeypatch.setattr(substrate, "materialize_to_nt_file", _fake_nt_materializer(triples=1))
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        status, events = _drive_ingest(
            client, dataset_id, {"files": ("papers.csv", b"SID\n1\n", "text/csv")}
        )
        assert status == 202
        assert "done" in [n for n, _ in events], events
    meta = json.loads((tmp_path / "registry" / dataset_id / "meta.json").read_text())
    assert meta["has_source"] is True
    assert meta["source_files"] == ["papers.csv"]
    assert (tmp_path / "registry" / dataset_id / "source" / "papers.csv").is_file()


def test_ingest_without_upload_or_source_400(tmp_path: Path) -> None:
    """No upload and no persisted source -> 400 (nothing to ingest from)."""
    dataset_id = _save_dataset_with_rml(tmp_path)  # RML present, no source attached
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(f"/api/datasets/{dataset_id}/ingest")
        assert r.status_code == 400
        assert "CSV" in r.json()["detail"]
    assert oxi.store_calls == []


def test_ingest_stream_failure_errors_and_drops_staged(tmp_path: Path, monkeypatch) -> None:
    """A streaming-load failure surfaces as a job error and drops the partial graph (D6)."""
    dataset_id = _save_dataset_with_rml(tmp_path)
    monkeypatch.setattr(substrate, "materialize_to_nt_file", _fake_nt_materializer(triples=3))

    async def _boom(*_a, **_k):
        raise httpx.ConnectError("oxigraph down")

    monkeypatch.setattr(substrate, "stream_nt_file_to_oxigraph", _boom)
    # D6 reclaims the partial via a memory-safe chunked delete; spy on it (the
    # recording client can't model the ASK-until-empty loop).
    reclaimed: list[str] = []

    async def _spy_chunked(_client, graph_iri, **_k):
        reclaimed.append(graph_iri)
        return 0

    monkeypatch.setattr(substrate, "chunked_drop_graph", _spy_chunked)
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    graph_iri = substrate.versioned_graph_iri(dataset_id, 1)
    with TestClient(app, headers=_AUTH) as client:
        status, events = _drive_ingest(
            client, dataset_id, {"files": ("papers.csv", b"SID\n1\n", "text/csv")}
        )
        assert status == 202
        err = next((d for n, d in events if n == "error"), None)
        assert err is not None
        assert "ConnectError" in err["message"] or "oxigraph down" in err["message"]
    # D6: the partial staged version graph was reclaimed (it was never live).
    assert reclaimed == [graph_iri]


# ---- ingest cancel (cooperative) + activity ledger (kind:"ingest") ----------


def _read_jobs_log(tmp: Path) -> list[dict]:
    p = tmp / "jobs.jsonl"
    if not p.is_file():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


def _wait_until(pred, timeout: float = 5.0) -> bool:
    """Poll ``pred`` from the test thread while the TestClient portal's loop keeps
    running the job coroutine — the terminal ``cancelled`` SSE frame is emitted
    BEFORE the coroutine's rollback/ledger cleanup, so those effects are awaited."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def _cancel_the_running_job(app) -> None:
    """User cancel, from inside the job's own coroutine (deterministic timing)."""
    jm = app.state.jobs
    job = next(j for j in jm._jobs.values() if j.status == "running")
    jm.cancel(job.job_id)


def test_ingest_cancel_mid_upload_drops_staged_and_logs_cancelled(
    tmp_path: Path, monkeypatch
) -> None:
    """A cancel between upload chunks stops the pipeline at the next checkpoint,
    reclaims the partial version graph (same rollback as a failure), never
    reaches mark_ingested, and records status:"cancelled" in the activity ledger."""
    dataset_id = _save_dataset_with_rml(tmp_path)
    monkeypatch.setattr(substrate, "materialize_to_nt_file", _fake_nt_materializer(triples=3))
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)

    async def _cancel_mid_stream(nt, client_, graph_iri, *, should_cancel=None, **_k):
        # One chunk "landed"; the user cancels; the cooperative checkpoint must
        # see it before the next POST (the real implementation checks per chunk).
        _cancel_the_running_job(app)
        assert should_cancel is not None and should_cancel()
        raise substrate.IngestCancelledError("upload cancelled")

    monkeypatch.setattr(substrate, "stream_nt_file_to_oxigraph", _cancel_mid_stream)
    reclaimed: list[str] = []

    async def _spy_chunked(_client, graph_iri, **_k):
        reclaimed.append(graph_iri)
        return 0

    monkeypatch.setattr(substrate, "chunked_drop_graph", _spy_chunked)
    graph_iri = substrate.versioned_graph_iri(dataset_id, 1)
    with TestClient(app, headers=_AUTH) as client:
        status, events = _drive_ingest(
            client, dataset_id, {"files": ("papers.csv", b"SID\n1\n", "text/csv")}
        )
        assert status == 202
        names = [n for n, _ in events]
        assert "cancelled" in names and "done" not in names
        # The rollback + ledger write happen after the terminal frame — wait.
        assert _wait_until(
            lambda: bool(reclaimed)
            and any(r["kind"] == "ingest" for r in _read_jobs_log(tmp_path))
        )
    assert reclaimed == [graph_iri]
    meta = json.loads((tmp_path / "registry" / dataset_id / "meta.json").read_text())
    assert not meta.get("ingested")  # the commit (mark_ingested) was never reached
    rec = next(r for r in _read_jobs_log(tmp_path) if r["kind"] == "ingest")
    assert rec["status"] == "cancelled"
    assert rec["dataset_id"] == dataset_id
    assert rec["file"] == "papers.csv"


def test_ingest_cancel_after_upload_still_drops_before_commit(
    tmp_path: Path, monkeypatch
) -> None:
    """A cancel landing after the LAST chunk (upload complete, commit pending)
    still drops the version graph and skips the staged-pointer/mark_ingested
    commit — the final gate inside the rollback-protected block."""
    dataset_id = _save_dataset_with_rml(tmp_path)
    monkeypatch.setattr(substrate, "materialize_to_nt_file", _fake_nt_materializer(triples=2))
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)

    async def _complete_then_cancel(nt, client_, graph_iri, *, should_cancel=None, **_k):
        _cancel_the_running_job(app)  # cancel arrives as the upload finishes
        return 2  # full upload succeeded; the final gate must still bail

    monkeypatch.setattr(substrate, "stream_nt_file_to_oxigraph", _complete_then_cancel)
    reclaimed: list[str] = []

    async def _spy_chunked(_client, graph_iri, **_k):
        reclaimed.append(graph_iri)
        return 0

    monkeypatch.setattr(substrate, "chunked_drop_graph", _spy_chunked)
    graph_iri = substrate.versioned_graph_iri(dataset_id, 1)
    with TestClient(app, headers=_AUTH) as client:
        status, events = _drive_ingest(
            client, dataset_id, {"files": ("papers.csv", b"SID\n1\n", "text/csv")}
        )
        assert status == 202
        assert "done" not in [n for n, _ in events]
        assert _wait_until(lambda: bool(reclaimed))
    assert reclaimed == [graph_iri]
    meta = json.loads((tmp_path / "registry" / dataset_id / "meta.json").read_text())
    assert not meta.get("ingested")


def test_ingest_logs_activity_ok(tmp_path: Path, monkeypatch) -> None:
    """A completed ingest writes one kind:"ingest" ok line to the activity ledger
    (jobs.jsonl) — the Workbench ingest is no longer invisible to アクティビティ."""
    dataset_id = _save_dataset_with_rml(tmp_path)
    monkeypatch.setattr(substrate, "materialize_to_nt_file", _fake_nt_materializer(triples=2))
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        status, events = _drive_ingest(
            client, dataset_id, {"files": ("papers.csv", b"SID\n1\n", "text/csv")}
        )
        assert status == 202
        assert "done" in [n for n, _ in events]
        # GET /jobs (the activity endpoint) surfaces the new record.
        jobs = client.get("/jobs").json()["jobs"]
    rec = next(r for r in _read_jobs_log(tmp_path) if r["kind"] == "ingest")
    assert rec["status"] == "ok"
    assert rec["dataset_id"] == dataset_id
    assert rec["dataset_name"] == "demo"
    assert rec["file"] == "papers.csv"
    assert rec["triples"] == 2
    assert rec["started_at"] and rec["ended_at"]
    assert any(j.get("kind") == "ingest" for j in jobs)


def test_ingest_failure_logs_activity_error(tmp_path: Path, monkeypatch) -> None:
    """A failed ingest records status:"error" (with the message) in the ledger."""
    dataset_id = _save_dataset_with_rml(tmp_path)
    monkeypatch.setattr(substrate, "materialize_to_nt_file", _fake_nt_materializer(triples=1))

    async def _boom(*_a, **_k):
        raise httpx.ConnectError("oxigraph down")

    monkeypatch.setattr(substrate, "stream_nt_file_to_oxigraph", _boom)

    async def _noop_chunked(_client, _graph_iri, **_k):
        return 0

    monkeypatch.setattr(substrate, "chunked_drop_graph", _noop_chunked)
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        status, events = _drive_ingest(
            client, dataset_id, {"files": ("papers.csv", b"SID\n1\n", "text/csv")}
        )
        assert status == 202
        assert "error" in [n for n, _ in events]
    rec = next(r for r in _read_jobs_log(tmp_path) if r["kind"] == "ingest")
    assert rec["status"] == "error"
    assert "oxigraph down" in rec["error"] or "ConnectError" in rec["error"]


# ---- promotion: draft -> canonical (#15 S4) ---------------------------------


class _PromoteOxi:
    """Oxigraph fake for promote/alignment: canned SELECTs + records /update."""

    def __init__(self) -> None:
        self.updates: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/update":
                body = request.content.decode()
                self.updates.append(body)
                return httpx.Response(204)
            # /query: alignment SELECTs and the promote COUNT
            q = request.content.decode()
            if "COUNT" in q and "GRAPH" not in q:
                # The #20 FROM-merge startup migration's default-graph count.
                # Default graph is empty in these tests -> migration is a no-op.
                rows = [{"c": {"value": "0"}}]
            elif "COUNT" in q:
                rows = [{"c": {"value": "1640"}}]
            elif "?__cg" in q:  # canonical-scope side (default + canonical/*) — empty
                rows = []
            elif "GRAPH <" in q:  # draft side names a graph literally
                rows = [{"x": {"type": "uri", "value": "https://ex#draftProp"}}]
            else:
                rows = []
            return httpx.Response(
                200,
                text=json.dumps({"results": {"bindings": rows}}),
                headers={"content-type": "application/sparql-results+json"},
            )

        inner = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://test"
        )
        self.client = OxigraphClient(OxigraphConfig(base_url="http://test"), client=inner)


def _ingested_dataset(tmp: Path) -> str:
    dataset_id = _save_dataset_with_rml(tmp)
    # part5: ingest stages into a fresh version graph (v1 for the first ingest).
    registry.mark_ingested(
        tmp / "registry",
        dataset_id,
        graph_iri=substrate.versioned_graph_iri(dataset_id, 1),
        triple_count=1640,
        ingested_at="2026-06-03T00:10:00+00:00",
        data_seq=1,
    )
    return dataset_id


_TBOX_RML = (
    "@prefix sd: <https://kumagallium.github.io/asterism/starrydata/ontology#> .\n"
    "@prefix sdr: <https://kumagallium.github.io/asterism/starrydata/resource/> .\n"
    "@prefix schema: <https://schema.org/> .\n"
)
_TBOX_MODEL = (
    "- Paper <https://ex/paper/1>:\n"
    "    - a: sd:Paper\n"
    "    - schema:name?:\n"
    "        - title: \"t\"\n"
    "- Sample <https://ex/sample/1>:\n"
    "    - a: sd:Sample\n"
    "    - sd:fromPaper:\n"
    "        - sp: Paper\n"
)


class _ProjectOxi:
    """Promote fake that also records /store POSTs (for ontology projection)."""

    def __init__(self) -> None:
        self.updates: list[str] = []
        self.stores: list[str | None] = []
        self.store_bodies: dict[str | None, bytes] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/update":
                self.updates.append(request.content.decode())
                return httpx.Response(204)
            if request.url.path == "/store":
                self.stores.append(request.url.params.get("graph"))
                self.store_bodies[request.url.params.get("graph")] = request.content
                return httpx.Response(204)
            q = request.content.decode()
            if "COUNT" in q and "GRAPH" not in q:
                rows = [{"c": {"value": "0"}}]  # migration default-count
            elif "COUNT" in q:
                rows = [{"c": {"value": "1640"}}]
            else:
                rows = []
            return httpx.Response(
                200,
                text=json.dumps({"results": {"bindings": rows}}),
                headers={"content-type": "application/sparql-results+json"},
            )

        inner = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")
        self.client = OxigraphClient(OxigraphConfig(base_url="http://test"), client=inner)


def test_promote_projects_tbox_into_ontology_graph(tmp_path: Path) -> None:
    # A dataset with a real model.yaml -> promote projects RDFS into ontology/{id}.
    dataset_id = registry.save_dataset(
        tmp_path / "registry",
        "tbox",
        {
            "diagram.md": "classDiagram\n  class Paper",
            "model.yaml": _TBOX_MODEL,
            "mie.yaml": "schema_info:\n  title: x",
            "mapping.rml.ttl": _TBOX_RML,
        },
        complete=True,
        warnings=[],
        traps=[],
        exit_code=0,
        created_at="2026-06-05T00:00:00+00:00",
    )["id"]
    registry.mark_ingested(
        tmp_path / "registry",
        dataset_id,
        graph_iri=substrate.versioned_graph_iri(dataset_id, 1),
        triple_count=1640,
        ingested_at="2026-06-05T00:10:00+00:00",
        data_seq=1,
    )
    oxi = _ProjectOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        body = client.post(f"/api/datasets/{dataset_id}/promote").json()
    ontology_iri = f"https://kumagallium.github.io/asterism/graph/ontology/{dataset_id}"
    assert body["ontology_graph"] == ontology_iri
    assert body["ontology_triples"] > 0  # TBox projected
    # The ontology graph was replaced (DROP) then loaded (POST /store?graph=...).
    assert any("DROP" in u and ontology_iri in u for u in oxi.updates)
    assert ontology_iri in oxi.stores


# ----------------------------------------------------------------------------
# Description graph (ADR dataset-description-in-the-store.md §4)
# ----------------------------------------------------------------------------


def test_ingest_of_unpublished_dataset_writes_meta_graph(tmp_path: Path, monkeypatch) -> None:
    # _save_dataset_with_rml's mie.yaml ("schema_info: title: x") is non-blank,
    # so metadata.ttl is non-empty and an ingest of a never-promoted dataset
    # must project it into the store's description graph.
    dataset_id = _save_dataset_with_rml(tmp_path)
    monkeypatch.setattr(substrate, "materialize_to_nt_file", _fake_nt_materializer(triples=1))
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    meta_iri = substrate.meta_graph_iri(dataset_id)
    with TestClient(app, headers=_AUTH) as client:
        status, events = _drive_ingest(
            client, dataset_id, {"files": ("papers.csv", b"SID\n1\n", "text/csv")}
        )
        assert status == 202
        assert "done" in [n for n, _ in events], events
    # POSTed to the meta IRI, replaced (not merged) — a DROP precedes the load.
    assert meta_iri in oxi.store_calls
    assert any(f"DROP SILENT GRAPH <{meta_iri}>" in u for u in oxi.updates)


def test_meta_graph_carries_source_paper_only_when_the_table_came_from_a_paper(
    tmp_path: Path, monkeypatch
) -> None:
    # 13e: ingest の経路でも、論文の表から取り込んだデータセットの説明の graph に
    # dcterms:source が入る（論文が registry に無ければ prov:wasDerivedFrom は付かない）。
    # 出所の無いデータセットは変わらない。
    monkeypatch.setattr(substrate, "materialize_to_nt_file", _fake_nt_materializer(triples=1))
    bodies: dict[str, str] = {}
    for tag, source in (("paper", True), ("plain", False)):
        sub = tmp_path / tag
        dataset_id = _save_dataset_with_rml(sub)
        if source:
            registry.update_meta_atomic(
                sub / "registry",
                dataset_id,
                {
                    "source_paper": {
                        "dataset_id": "paper-22222222",
                        "table_id": "tbl2",
                        "label": "Table 2",
                        "caption": "c",
                        "name": "論文X",
                    }
                },
            )
        oxi = _RecordingOxi()
        app = build_app(_settings(sub), oxigraph_client=oxi.client, start_watcher=False)
        with TestClient(app, headers=_AUTH) as client:
            status, events = _drive_ingest(
                client, dataset_id, {"files": ("papers.csv", b"SID\n1\n", "text/csv")}
            )
            assert status == 202 and "done" in [n for n, _ in events], events
        bodies[tag] = oxi.store_bodies[substrate.meta_graph_iri(dataset_id)].decode()
    # 論文のデータセットは registry に無い（消えた）ので、出所の文字列だけが残る
    assert "論文「論文X」" in bodies["paper"] and "wasDerivedFrom" not in bodies["paper"]
    assert "wasDerivedFrom" not in bodies["plain"] and "dcterms:source" not in bodies["plain"]


def test_ingest_of_already_promoted_dataset_does_not_rewrite_meta(
    tmp_path: Path, monkeypatch
) -> None:
    # ADR §4: a re-ingest layered on an ALREADY-PUBLISHED dataset must leave the
    # street's description alone — only the next promote may swap it (§1's
    # "見直し中に公開中の説明が化ける" failure this ADR closes).
    dataset_id = _save_dataset_with_rml(tmp_path)
    root = tmp_path / "registry"
    align = {"predicates": {"reuse": [], "new": []}, "classes": {"reuse": [], "new": []}}
    registry.mark_promoted(
        root, dataset_id, triples_promoted=1, alignment=align, promoted_at="2026-01-01T00:00:00"
    )
    monkeypatch.setattr(substrate, "materialize_to_nt_file", _fake_nt_materializer(triples=1))
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    meta_iri = substrate.meta_graph_iri(dataset_id)
    with TestClient(app, headers=_AUTH) as client:
        status, events = _drive_ingest(
            client, dataset_id, {"files": ("papers.csv", b"SID\n1\n", "text/csv")}
        )
        assert status == 202
        assert "done" in [n for n, _ in events], events
    assert meta_iri not in oxi.store_calls
    # 変わった印の更新（外側へ写すグラフの書き込みに伴う）は、DROP でなくてよい
    assert all("DROP" in u for u in oxi.updates if meta_iri in u and "outer-marks" not in u)


def test_ingest_racing_a_concurrent_promote_does_not_rewrite_meta(
    tmp_path: Path, monkeypatch
) -> None:
    """The `promoted` check ingest_job makes before writing the meta graph
    must be re-read FRESH right before the write, not taken from the request-
    start ``data`` snapshot: a background ingest job can run for minutes, and
    a POST /promote landing WHILE it runs must still win (its ontology/meta
    projection is the one that should stand) — the same "見直し中に公開中の
    説明が化ける" failure §1 names, reached via a race instead of a stale
    snapshot at request start.

    Simulated by flipping ``promoted`` on disk (``registry.mark_promoted``,
    bypassing the store entirely) from inside the fake materializer — i.e.
    mid-``run_pipeline``, well after ``data`` was already read at the top of
    the ``/ingest`` request.
    """
    dataset_id = _save_dataset_with_rml(tmp_path)
    root = tmp_path / "registry"

    def _materialize(
        rml_ttl, csv_dir, *, udfs_path=None, work_dir=None, run_id=None, should_cancel=None
    ) -> Path:
        align = {"predicates": {"reuse": [], "new": []}, "classes": {"reuse": [], "new": []}}
        registry.mark_promoted(
            root, dataset_id, triples_promoted=1, alignment=align,
            promoted_at="2026-01-01T00:00:00",
        )
        out = Path(work_dir) / "out.nt"
        out.write_bytes(b'<https://ex/paper/1> <https://schema.org/name> "p1" .\n')
        return out

    monkeypatch.setattr(substrate, "materialize_to_nt_file", _materialize)
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    meta_iri = substrate.meta_graph_iri(dataset_id)
    with TestClient(app, headers=_AUTH) as client:
        status, events = _drive_ingest(
            client, dataset_id, {"files": ("papers.csv", b"SID\n1\n", "text/csv")}
        )
        assert status == 202
        assert "done" in [n for n, _ in events], events
    # `data["meta"]["promoted"]` was False when the request started, but the
    # dataset was promoted (by the fake materializer, standing in for a
    # concurrent request) before this job reached the meta-graph write — a
    # fresh re-read must see that and skip it, exactly as the already-
    # promoted-at-request-start case above does.
    assert meta_iri not in oxi.store_calls
    # 変わった印の更新（外側へ写すグラフの書き込みに伴う）は、DROP でなくてよい
    assert all("DROP" in u for u in oxi.updates if meta_iri in u and "outer-marks" not in u)


def test_promote_projects_meta_graph_and_reports_it_in_payload(tmp_path: Path) -> None:
    dataset_id = _save_dataset_with_rml(tmp_path)
    registry.mark_ingested(
        tmp_path / "registry",
        dataset_id,
        graph_iri=substrate.versioned_graph_iri(dataset_id, 1),
        triple_count=1,
        ingested_at="2026-06-05T00:10:00+00:00",
        data_seq=1,
    )
    oxi = _ProjectOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    meta_iri = substrate.meta_graph_iri(dataset_id)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(f"/api/datasets/{dataset_id}/promote")
        assert r.status_code == 200, r.text
        body = r.json()
    assert body["meta_graph"] == meta_iri
    assert body["meta_triples"] > 0
    assert meta_iri in oxi.stores
    assert any("DROP" in u and meta_iri in u for u in oxi.updates)


def test_promote_projects_source_paper_into_the_meta_graph(tmp_path: Path) -> None:
    # 13e: 公開（/promote）の経路でも、論文が registry にあれば説明の graph に出所
    # （prov:wasDerivedFrom と dcterms:source）が入る。
    root = tmp_path / "registry"
    dataset_id = _save_dataset_with_rml(tmp_path)
    paper_id = _save_dataset_with_rml(tmp_path)  # 論文のデータセット（同じ registry にある側）
    registry.update_meta_atomic(
        root,
        dataset_id,
        {
            "source_paper": {
                "dataset_id": paper_id,
                "table_id": "tbl2",
                "label": "Table 2",
                "caption": "c",
                "name": "論文X",
            }
        },
    )
    registry.mark_ingested(
        root,
        dataset_id,
        graph_iri=substrate.versioned_graph_iri(dataset_id, 1),
        triple_count=1,
        ingested_at="2026-06-05T00:10:00+00:00",
        data_seq=1,
    )
    oxi = _ProjectOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        assert client.post(f"/api/datasets/{dataset_id}/promote").status_code == 200
    body = oxi.store_bodies[substrate.meta_graph_iri(dataset_id)].decode()
    assert "wasDerivedFrom" in body and paper_id in body and "論文「論文X」" in body
    # ディスクの metadata.ttl は変わらない
    assert "wasDerivedFrom" not in (root / dataset_id / "metadata.ttl").read_text(encoding="utf-8")


def test_delete_promoted_with_force_drops_meta_and_ontology_graphs(tmp_path: Path) -> None:
    dataset_id = _ingested_dataset(tmp_path)
    oxi = _PromoteOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    meta_iri = substrate.meta_graph_iri(dataset_id)
    ontology_iri = substrate.ontology_graph_iri(dataset_id)
    with TestClient(app, headers=_AUTH) as client:
        assert client.post(f"/api/datasets/{dataset_id}/promote").status_code == 200
        r = client.delete(f"/api/datasets/{dataset_id}?force=true")
        assert r.status_code == 200, r.text
    assert any(f"DROP SILENT GRAPH <{meta_iri}>" in u for u in oxi.updates)
    assert any(f"DROP SILENT GRAPH <{ontology_iri}>" in u for u in oxi.updates)


def test_document_dataset_without_metadata_ttl_never_writes_meta_graph(tmp_path: Path) -> None:
    # A document dataset (no mie.yaml at all -> metadata.ttl is empty) must
    # LOAD the meta graph on NO path, and none of them may fail. A DROP SILENT
    # is allowed (and expected): "always re-write" (ADR §4) means an absent
    # description clears whatever the store held, so nothing stale is served.
    dataset_id = _save_document_dataset(tmp_path, "docmeta")
    root = tmp_path / "registry"
    loaded = registry.load_dataset(root, dataset_id)
    assert loaded is not None
    assert (loaded["artifacts"].get("metadata.ttl") or "") == ""
    meta_iri = substrate.meta_graph_iri(dataset_id)

    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        status, events = _drive_ingest(client, dataset_id)  # reuses persisted .xml source
        assert status == 202, events
        assert "done" in [n for n, _ in events], events
    assert meta_iri not in oxi.store_calls
    # 変わった印の更新（外側へ写すグラフの書き込みに伴う）は、DROP でなくてよい
    assert all("DROP" in u for u in oxi.updates if meta_iri in u and "outer-marks" not in u)

    oxi2 = _ProjectOxi()
    app2 = build_app(_settings(tmp_path), oxigraph_client=oxi2.client, start_watcher=False)
    with TestClient(app2, headers=_AUTH) as client2:
        r = client2.post(f"/api/datasets/{dataset_id}/promote")
        assert r.status_code == 200, r.text
        body = r.json()
    assert body["meta_triples"] == 0
    assert meta_iri not in oxi2.stores

    # delete ?force still succeeds — DROP SILENT is a no-op on a graph that was
    # never written, not a failure.
    oxi3 = _PromoteOxi()
    app3 = build_app(_settings(tmp_path), oxigraph_client=oxi3.client, start_watcher=False)
    with TestClient(app3, headers=_AUTH) as client3:
        r3 = client3.delete(f"/api/datasets/{dataset_id}?force=true")
        assert r3.status_code == 200, r3.text


def test_alignment_preview_classifies_draft(tmp_path: Path) -> None:
    dataset_id = _ingested_dataset(tmp_path)
    oxi = _PromoteOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.get(f"/api/datasets/{dataset_id}/alignment")
        assert r.status_code == 200, r.text
        al = r.json()["alignment"]
        # draft uses a predicate not in (empty) canonical -> New
        assert al["predicates"]["new"] == ["https://ex#draftProp"]
        assert al["predicates"]["reuse"] == []


def test_promote_flags_canonical_and_marks_meta(tmp_path: Path) -> None:
    dataset_id = _ingested_dataset(tmp_path)
    oxi = _PromoteOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    expected_canon = f"https://kumagallium.github.io/asterism/graph/canonical/{dataset_id}"
    expected_live = f"{expected_canon}/v1"
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(f"/api/datasets/{dataset_id}/promote")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["promoted"] is True
        assert body["canonical_graph"] == expected_canon
        # part5: the live version graph holding the data.
        assert body["live_graph"] == expected_live
        # Triple count is read from the ingest meta (not a COUNT of the graph).
        assert body["triples_promoted"] == 1640
        assert body["dataset"]["promoted"] is True
        assert body["dataset"]["ingested"] is False
    # Memory-bounded + part5: control-graph writes only — NEVER a MOVE/DROP of data.
    assert not any("MOVE GRAPH" in u for u in oxi.updates)
    assert any(
        "INSERT DATA" in u and '"promoted"' in u and expected_canon in u for u in oxi.updates
    )
    # The live pointer is set to the version graph.
    assert any(
        "INSERT DATA" in u and "liveGraph" in u and expected_live in u for u in oxi.updates
    )
    # Meta on disk reflects promotion.
    meta = json.loads((tmp_path / "registry" / dataset_id / "meta.json").read_text())
    assert meta["promoted"] is True
    assert meta["triples_promoted"] == 1640
    assert meta["canonical_graph"] == expected_canon
    assert meta["live_graph"] == expected_live
    # #20 P3: first promotion is version 1 with one entry in the version log.
    assert meta["version"] == 1
    assert len(meta["versions"]) == 1
    assert meta["versions"][0]["version"] == 1
    assert meta["versions"][0]["triples_promoted"] == 1640


def test_mark_promoted_bumps_version_on_repromote(tmp_path: Path) -> None:
    """#20 P3: re-promoting the same dataset bumps a monotonic version + logs it."""
    dataset_id = _save_dataset_with_rml(tmp_path)
    root = tmp_path / "registry"
    align = {"predicates": {"reuse": [], "new": []}, "classes": {"reuse": [], "new": []}}

    m1 = registry.mark_promoted(
        root, dataset_id, triples_promoted=100, alignment=align, promoted_at="2026-01-01T00:00:00"
    )
    assert m1 is not None and m1["version"] == 1 and len(m1["versions"]) == 1

    m2 = registry.mark_promoted(
        root, dataset_id, triples_promoted=120, alignment=align, promoted_at="2026-01-02T00:00:00"
    )
    assert m2 is not None and m2["version"] == 2
    # Append-only log keeps both promotions, in order.
    assert [v["version"] for v in m2["versions"]] == [1, 2]
    assert m2["versions"][1]["triples_promoted"] == 120


def test_promote_requires_ingested_draft(tmp_path: Path) -> None:
    dataset_id = _save_dataset_with_rml(tmp_path)  # has RML but never ingested
    oxi = _PromoteOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(f"/api/datasets/{dataset_id}/promote")
        assert r.status_code == 400
        # Pressing publish again can never succeed, so the client has to be able
        # to say "go back to 確かめる" — it picks that off the CODE, not off
        # English prose that may be reworded or translated.
        assert r.json()["detail"]["code"] == "dataset.not_ingested"
        # The alignment preview behind the same button answers in plain words.
        a = client.get(f"/api/datasets/{dataset_id}/alignment")
        assert a.status_code == 400
        assert a.json()["detail"] == "まだ公開前の下書きに取り込まれていません。"
    assert oxi.updates == []  # nothing moved


def test_ingest_morph_kgc_error_surfaces_in_job(tmp_path: Path, monkeypatch) -> None:
    # A Morph-KGC failure on malformed/unsupported RML must surface as a job error
    # event with the cause — not an opaque crash.
    dataset_id = _save_dataset_with_rml(tmp_path)

    def _boom(*_a, **_k):
        raise RuntimeError("Morph-KGC materialization failed (exit 1): KeyError")

    monkeypatch.setattr(substrate, "materialize_to_nt_file", _boom)
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        status, events = _drive_ingest(
            client, dataset_id, {"files": ("papers.csv", b"SID\n1\n", "text/csv")}
        )
        assert status == 202
        err = next((d for n, d in events if n == "error"), None)
        assert err is not None and "Morph-KGC materialization failed" in err["message"]
    assert oxi.store_calls == []  # nothing loaded


def test_retract_then_reinstate_roundtrip(tmp_path: Path) -> None:
    """#20 P3 step3: retract tombstones the canonical graph; reinstate clears it."""
    dataset_id = _ingested_dataset(tmp_path)
    oxi = _PromoteOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    canon = f"https://kumagallium.github.io/asterism/graph/canonical/{dataset_id}"
    with TestClient(app, headers=_AUTH) as client:
        assert client.post(f"/api/datasets/{dataset_id}/promote").status_code == 200
        r = client.post(f"/api/datasets/{dataset_id}/retract")
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "retracted"
        assert r.json()["dataset"]["status"] == "retracted"
        r2 = client.post(f"/api/datasets/{dataset_id}/reinstate")
        assert r2.status_code == 200
        assert r2.json()["status"] == "active"
    # retract wrote a control-graph tombstone for the canonical graph...
    assert any("INSERT DATA" in u and '"retracted"' in u and canon in u for u in oxi.updates)
    # ...and meta ends active again after reinstate.
    meta = json.loads((tmp_path / "registry" / dataset_id / "meta.json").read_text())
    assert meta["status"] == "active"


def test_retract_requires_promoted(tmp_path: Path) -> None:
    dataset_id = _save_dataset_with_rml(tmp_path)  # designed but never promoted
    oxi = _PromoteOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(f"/api/datasets/{dataset_id}/retract")
        assert r.status_code == 400
        # S8 promises "いつでも引用対象から外せます"; when that is not yet possible
        # the reason is said in the reader's words, not the store's.
        detail = r.json()["detail"]
        assert "引用対象から外す" in detail
        assert "canonical" not in detail and "promoted" not in detail
    assert oxi.updates == []  # nothing tombstoned


def test_delete_staged_only_dataset_no_force(tmp_path: Path) -> None:
    """A never-promoted (design/staged) dataset deletes freely; registry dir removed."""
    dataset_id = _ingested_dataset(tmp_path)  # ingested (staged), not promoted
    oxi = _PromoteOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    staged = f"https://kumagallium.github.io/asterism/graph/canonical/{dataset_id}/v1"
    with TestClient(app, headers=_AUTH) as client:
        r = client.delete(f"/api/datasets/{dataset_id}")
        assert r.status_code == 200, r.text
        assert r.json()["deleted"] is True
        assert r.json()["was_promoted"] is False
    # part5: the staged version graph is ENQUEUED for a background drop (off the
    # request path), not dropped synchronously; the registry dir is gone now.
    assert any(
        "INSERT DATA" in u and "pendingDrop" in u and staged in u for u in oxi.updates
    )
    assert not (tmp_path / "registry" / dataset_id).exists()


def test_delete_staged_only_dataset_drops_meta_graph(tmp_path: Path, monkeypatch) -> None:
    """ADR dataset-description-in-the-store.md §4: ingest writes the meta graph
    even for a never-promoted (staged-only) dataset — so its delete must clean
    that graph up too, same as the promoted+force case already covers for
    both meta and ontology. Drives the REAL ingest endpoint (not the
    ``registry.mark_ingested`` shortcut ``_ingested_dataset`` uses) so the meta
    graph is actually written to the (fake) store before delete runs.
    """
    dataset_id = _save_dataset_with_rml(tmp_path)  # mie.yaml non-blank -> metadata.ttl non-empty
    monkeypatch.setattr(substrate, "materialize_to_nt_file", _fake_nt_materializer(triples=1))
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    meta_iri = substrate.meta_graph_iri(dataset_id)
    with TestClient(app, headers=_AUTH) as client:
        status, events = _drive_ingest(
            client, dataset_id, {"files": ("papers.csv", b"SID\n1\n", "text/csv")}
        )
        assert status == 202
        assert "done" in [n for n, _ in events], events
        # never promoted: the ingest above wrote the meta graph once already.
        assert meta_iri in oxi.store_calls
        r = client.delete(f"/api/datasets/{dataset_id}")  # no force needed (never promoted)
        assert r.status_code == 200, r.text
        assert r.json()["was_promoted"] is False
    assert any(f"DROP SILENT GRAPH <{meta_iri}>" in u for u in oxi.updates)
    assert not (tmp_path / "registry" / dataset_id).exists()


def test_delete_promoted_requires_force(tmp_path: Path) -> None:
    dataset_id = _ingested_dataset(tmp_path)
    oxi = _PromoteOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        assert client.post(f"/api/datasets/{dataset_id}/promote").status_code == 200
        # promote itself legitimately (re-)writes the meta graph (DROP + load —
        # ADR dataset-description-in-the-store.md §4), so the "delete drops
        # nothing" check below must be scoped to what DELETE adds, not the
        # whole session's updates.
        before = list(oxi.updates)
        r = client.delete(f"/api/datasets/{dataset_id}")  # no force
        assert r.status_code == 409
    # the rejected delete appended nothing — registry dir still present
    assert oxi.updates == before
    assert (tmp_path / "registry" / dataset_id).exists()


def test_delete_promoted_with_force_enqueues_drop_and_tombstones(tmp_path: Path) -> None:
    dataset_id = _ingested_dataset(tmp_path)
    oxi = _PromoteOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    canon = f"https://kumagallium.github.io/asterism/graph/canonical/{dataset_id}"
    with TestClient(app, headers=_AUTH) as client:
        assert client.post(f"/api/datasets/{dataset_id}/promote").status_code == 200
        r = client.delete(f"/api/datasets/{dataset_id}?force=true")
        assert r.status_code == 200, r.text
        assert r.json()["deleted"] is True and r.json()["was_promoted"] is True
    # part5: the data graph is ENQUEUED for a background drop (no synchronous DROP on
    # the request path); a deleted tombstone is left for dangling citations.
    assert any("INSERT DATA" in u and "pendingDrop" in u for u in oxi.updates)
    assert any("INSERT DATA" in u and '"deleted"' in u and canon in u for u in oxi.updates)
    assert not (tmp_path / "registry" / dataset_id).exists()


def test_delete_unknown_dataset_404(tmp_path: Path) -> None:
    oxi = _PromoteOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        assert client.delete("/api/datasets/nope-00000000").status_code == 404


# ---- incremental append: grow a live feed (ADR incremental-ingest.md) --------


class _FeedOxi:
    """Oxigraph fake for append: records /store POSTs and answers the liveGraph
    SELECT with a fixed pointer, so the append resolves and targets the live graph."""

    def __init__(self, live_graph: str) -> None:
        self.stores: list[str | None] = []
        self._live = live_graph

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/store":
                self.stores.append(request.url.params.get("graph"))
                return httpx.Response(204)
            if request.url.path == "/update":
                return httpx.Response(204)
            q = request.content.decode()
            rows = (
                [{"o": {"type": "uri", "value": self._live}}] if "liveGraph" in q else []
            )
            return httpx.Response(
                200,
                text=json.dumps({"results": {"bindings": rows}}),
                headers={"content-type": "application/sparql-results+json"},
            )

        inner = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://test"
        )
        self.client = OxigraphClient(OxigraphConfig(base_url="http://test"), client=inner)


def _promoted_feed_dataset(tmp: Path) -> tuple[str, str]:
    """A dataset ingested + promoted (a live feed to append to). Returns (id, live_graph).

    Its design-time source (papers.csv) is persisted so the append can accumulate the
    batch into it (the snapshot-reproducibility path, A7).
    """
    dataset_id = _save_dataset_with_rml(tmp)
    live = substrate.versioned_graph_iri(dataset_id, 1)
    sdir = tmp / "registry" / dataset_id / "source"
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "papers.csv").write_bytes(b"SID\n1\n")
    registry.mark_source_saved(tmp / "registry", dataset_id, ["papers.csv"])
    registry.mark_ingested(
        tmp / "registry",
        dataset_id,
        graph_iri=live,
        triple_count=1,
        ingested_at="2026-06-10T00:00:00+00:00",
        data_seq=1,
    )
    registry.mark_promoted(
        tmp / "registry",
        dataset_id,
        triples_promoted=1,
        alignment={},
        promoted_at="2026-06-10T00:01:00+00:00",
        canonical_graph=substrate.canonical_graph_iri(dataset_id),
        live_graph=live,
    )
    return dataset_id, live


def test_append_grows_live_feed_and_records_meta(tmp_path: Path, monkeypatch) -> None:
    dataset_id, live = _promoted_feed_dataset(tmp_path)
    monkeypatch.setattr(substrate, "materialize_to_nt_file", _fake_nt_materializer(triples=2))
    oxi = _FeedOxi(live)
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            f"/api/datasets/{dataset_id}/append",
            files={"files": ("papers.csv", b"SID\n2\n3\n", "text/csv")},
        )
    assert r.status_code == 200, r.text
    body = r.json()
    # The batch was POST-merged into the LIVE graph — not a new version graph.
    assert body["live_graph"] == live
    assert live in oxi.stores
    assert substrate.versioned_graph_iri(dataset_id, 2) not in oxi.stores
    assert body["triples_in_batch"] == 2
    assert body["append_seq"] == 1
    # This dataset is not a crosswalk participant, so the hub is NOT stale (the flag is
    # participation-accurate now, not hardcoded). A participant case is covered in
    # test_crosswalk_api.py (append -> crosswalk_stale True + a debounced rebuild).
    assert body["crosswalk_stale"] is False
    meta = body["dataset"]
    assert meta["feed"] is True
    assert meta["append_seq"] == 1
    assert meta["appends"][0]["seq"] == 1
    assert meta["appends"][0]["triples_in_batch"] == 2
    assert meta["appends"][0]["batch_files"] == ["papers.csv"]
    # triple_count advances by the batch (1 promoted + 2 appended); promoted untouched.
    assert meta["triple_count"] == 3
    assert meta["promoted"] is True
    # The batch was accumulated into the persisted source (header deduped) so a later
    # snapshot re-ingest reproduces the whole feed.
    src = (tmp_path / "registry" / dataset_id / "source" / "papers.csv").read_text()
    assert src.splitlines() == ["SID", "1", "2", "3"]
    # The manual append is recorded in the activity ledger (same shape as the
    # watcher's record), so the catalog append is visible in アクティビティ too.
    rec = next(r for r in _read_jobs_log(tmp_path) if r["kind"] == "append")
    assert rec["status"] == "ok"
    assert rec["dataset_id"] == dataset_id
    assert rec["file"] == "papers.csv"
    assert rec["triples_in_batch"] == 2


def test_append_second_batch_bumps_seq(tmp_path: Path, monkeypatch) -> None:
    dataset_id, live = _promoted_feed_dataset(tmp_path)
    monkeypatch.setattr(substrate, "materialize_to_nt_file", _fake_nt_materializer(triples=1))
    oxi = _FeedOxi(live)
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        b1 = client.post(
            f"/api/datasets/{dataset_id}/append",
            files={"files": ("papers.csv", b"SID\n2\n", "text/csv")},
        ).json()
        b2 = client.post(
            f"/api/datasets/{dataset_id}/append",
            files={"files": ("papers.csv", b"SID\n3\n", "text/csv")},
        ).json()
    assert b1["append_seq"] == 1
    assert b2["append_seq"] == 2
    assert [a["seq"] for a in b2["dataset"]["appends"]] == [1, 2]
    assert b2["dataset"]["triple_count"] == 3  # 1 promoted + 1 + 1


def test_append_same_batch_twice_is_idempotent_replay(tmp_path: Path, monkeypatch) -> None:
    """Server success → client timeout → retry with the SAME batch is a no-op: the
    persisted source is not double-accumulated (else a later snapshot re-ingest would
    re-materialize duplicate rows), the seq/counters do not bump, and no second
    appends-log entry is recorded (incremental-ingest §3 / A3). The response flags the
    replay so the caller can tell it apart from a fresh append."""
    dataset_id, live = _promoted_feed_dataset(tmp_path)
    monkeypatch.setattr(substrate, "materialize_to_nt_file", _fake_nt_materializer(triples=2))
    oxi = _FeedOxi(live)
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    payload = {"files": ("papers.csv", b"SID\n2\n3\n", "text/csv")}
    with TestClient(app, headers=_AUTH) as client:
        first = client.post(f"/api/datasets/{dataset_id}/append", files=payload).json()
        second = client.post(f"/api/datasets/{dataset_id}/append", files=payload).json()

    assert first["idempotent_replay"] is False
    assert first["append_seq"] == 1
    # The retry is recognised as the same batch and short-circuited.
    assert second["idempotent_replay"] is True
    assert second["append_seq"] == 1  # NOT 2 — seq did not advance
    assert second["triples_in_batch"] == 2  # the original outcome is echoed back
    meta = second["dataset"]
    assert meta["append_seq"] == 1
    assert len(meta["appends"]) == 1  # exactly one recorded append, not two
    assert meta["triple_count"] == 3  # 1 promoted + 2 appended, not double-counted
    # The persisted source has the batch's rows exactly once (header deduped).
    src = (tmp_path / "registry" / dataset_id / "source" / "papers.csv").read_text()
    assert src.splitlines() == ["SID", "1", "2", "3"]


def test_accumulate_batch_sources_is_idempotent_via_marker(tmp_path: Path) -> None:
    """The source-accumulation guard (``_accumulate_batch_sources``): folding the SAME
    batch twice appends its rows once. Covers a FAILED attempt that accumulated the
    source before erroring — not short-circuited by the append log — where the retry
    must not double the rows a later snapshot re-ingest would read."""
    from asterism_api.main import _accumulate_batch_sources

    sdir = tmp_path / "source"
    sdir.mkdir()
    (sdir / "papers.csv").write_bytes(b"SID\n1\n")
    batch = [("papers.csv", b"SID\n2\n3\n")]
    batch_id = substrate.batch_fingerprint(batch)

    _accumulate_batch_sources(sdir, batch, batch_id)
    _accumulate_batch_sources(sdir, batch, batch_id)  # retry — must be a no-op
    assert (sdir / "papers.csv").read_text().splitlines() == ["SID", "1", "2", "3"]

    # The marker is recorded, and it lives in a hidden dir — not a *.csv/*.json source
    # file — so the source listing (suffix-filtered, non-recursive) never sees it.
    assert (sdir / ".applied_batches" / batch_id).exists()
    assert [p.name for p in sdir.iterdir() if p.is_file() and p.suffix == ".csv"] == [
        "papers.csv"
    ]

    # A genuinely different batch still accumulates.
    batch2 = [("papers.csv", b"SID\n4\n")]
    _accumulate_batch_sources(sdir, batch2, substrate.batch_fingerprint(batch2))
    assert (sdir / "papers.csv").read_text().splitlines() == ["SID", "1", "2", "3", "4"]


def test_append_requires_promoted_409(tmp_path: Path) -> None:
    dataset_id = _save_dataset_with_rml(tmp_path)  # designed, never promoted
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            f"/api/datasets/{dataset_id}/append",
            files={"files": ("papers.csv", b"SID\n2\n", "text/csv")},
        )
    assert r.status_code == 409
    assert "live canonical graph" in r.json()["detail"]


def test_append_rejects_mismatched_batch_name_400(tmp_path: Path) -> None:
    dataset_id, live = _promoted_feed_dataset(tmp_path)
    oxi = _FeedOxi(live)
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            f"/api/datasets/{dataset_id}/append",
            files={"files": ("other.csv", b"X\n1\n", "text/csv")},
        )
    assert r.status_code == 400
    assert "does not match any rml:source" in r.json()["detail"]


_IR_FOR_RML = (
    "version: 1\n"
    "prefixes:\n"
    '  ex: "https://ex/"\n'
    "maps:\n"
    "  - name: paper\n"
    "    source: papers.csv\n"
    "    subject:\n"
    '      template: "ex:paper/{SID}"\n'
    "    properties:\n"
    "      - predicate: ex:name\n"
    "        column: SID\n"
)


def _promoted_feed_dataset_with_ir(tmp: Path) -> tuple[str, str]:
    """Like :func:`_promoted_feed_dataset` but also carries a Mapping IR
    (``mapping.yaml``) referencing ``SID`` on its single source (``papers.csv``) —
    the GAL-A-40 content-check path reads this to prove a differently-named batch
    is safe to rename."""
    dataset_id = registry.save_dataset(
        tmp / "registry",
        "demo",
        {
            "diagram.md": "classDiagram\n  class Paper",
            "model.yaml": "- Paper:",
            "mie.yaml": "schema_info:\n  title: x",
            "mapping.rml.ttl": _RML,
            "mapping.yaml": _IR_FOR_RML,
        },
        complete=True,
        warnings=[],
        traps=[],
        exit_code=0,
        created_at="2026-06-03T00:00:00+00:00",
    )["id"]
    live = substrate.versioned_graph_iri(dataset_id, 1)
    sdir = tmp / "registry" / dataset_id / "source"
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "papers.csv").write_bytes(b"SID\n1\n")
    registry.mark_source_saved(tmp / "registry", dataset_id, ["papers.csv"])
    registry.mark_ingested(
        tmp / "registry",
        dataset_id,
        graph_iri=live,
        triple_count=1,
        ingested_at="2026-06-10T00:00:00+00:00",
        data_seq=1,
    )
    registry.mark_promoted(
        tmp / "registry",
        dataset_id,
        triples_promoted=1,
        alignment={},
        promoted_at="2026-06-10T00:01:00+00:00",
        canonical_graph=substrate.canonical_graph_iri(dataset_id),
        live_graph=live,
    )
    return dataset_id, live


def test_append_single_source_renames_by_content_when_columns_match(
    tmp_path: Path, monkeypatch
) -> None:
    """GAL-A-40: an instrument-named batch (not ``papers.csv``) is machine-resolved
    to the design's one ``rml:source`` when its header carries every column the
    Mapping IR references — the safety check moves from the NAME to the CONTENT."""
    dataset_id, live = _promoted_feed_dataset_with_ir(tmp_path)
    monkeypatch.setattr(substrate, "materialize_to_nt_file", _fake_nt_materializer(triples=1))
    oxi = _FeedOxi(live)
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            f"/api/datasets/{dataset_id}/append",
            files={"files": ("papers_20260817.csv", b"SID\n2\n", "text/csv")},
        )
    assert r.status_code == 200, r.text
    body = r.json()
    # Provenance keeps the instrument's own filename in the append log...
    assert body["dataset"]["appends"][0]["batch_files"] == ["papers_20260817.csv"]
    # ...while the persisted source (used for a later snapshot re-ingest) grew
    # under the design's pinned source name, not the instrument's.
    src = (tmp_path / "registry" / dataset_id / "source" / "papers.csv").read_text()
    assert src.splitlines() == ["SID", "1", "2"]
    assert not (tmp_path / "registry" / dataset_id / "source" / "papers_20260817.csv").exists()


def test_append_single_source_column_mismatch_400(tmp_path: Path) -> None:
    """A batch whose header does NOT carry the design's referenced column(s) is
    refused with a plain-language, content-specific reason — never silently
    renamed (that would append rows Morph-KGC cannot actually read)."""
    dataset_id, live = _promoted_feed_dataset_with_ir(tmp_path)
    oxi = _FeedOxi(live)
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            f"/api/datasets/{dataset_id}/append",
            files={"files": ("other_20260817.csv", b"NOT_SID\n2\n", "text/csv")},
        )
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert "見つからない列" in detail
    assert "SID" in detail


def test_append_unknown_dataset_404(tmp_path: Path) -> None:
    oxi = _RecordingOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        r = client.post(
            "/api/datasets/nope-00000000/append",
            files={"files": ("papers.csv", b"SID\n2\n", "text/csv")},
        )
    assert r.status_code == 404


# ---- per-dataset append watcher (drop a CSV -> grow the live feed, ADR §6) ----


async def _events_once(pairs):
    """Yield one watchfiles change set, then end (the loop returns when exhausted)."""
    yield set(pairs)


def test_append_watch_loop_consumes_drop_and_appends(tmp_path: Path, monkeypatch) -> None:
    dataset_id, live = _promoted_feed_dataset(tmp_path)
    monkeypatch.setattr(substrate, "materialize_to_nt_file", _fake_nt_materializer(triples=2))
    oxi = _FeedOxi(live)
    settings = _settings(tmp_path)
    drop = settings.append_drop_root / dataset_id
    drop.mkdir(parents=True)
    f = drop / "papers.csv"
    f.write_bytes(b"SID\n2\n3\n")

    asyncio.run(
        _append_watch_loop(
            settings,
            oxi.client,
            asyncio.Event(),
            events_source=_events_once([(Change.added, str(f))]),
        )
    )

    # The drop file was consumed (deleted), the batch POST-merged into the live graph,
    # and the append recorded on the dataset meta.
    assert not f.exists()
    assert live in oxi.stores
    meta = registry.load_dataset(settings.registry_root, dataset_id)["meta"]
    assert meta["feed"] is True
    assert meta["append_seq"] == 1
    # An "append" ok entry was logged to the jobs log.
    rec = json.loads((tmp_path / "jobs.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert rec["kind"] == "append"
    assert rec["status"] == "ok"
    assert rec["triples_in_batch"] == 2


def test_append_watch_loop_quarantines_failed_drop(tmp_path: Path) -> None:
    # A designed-but-never-promoted dataset -> AppendError(409) -> the drop is moved
    # aside under .error/ (not deleted) and logged as an error.
    dataset_id = _save_dataset_with_rml(tmp_path)
    oxi = _RecordingOxi()
    settings = _settings(tmp_path)
    drop = settings.append_drop_root / dataset_id
    drop.mkdir(parents=True)
    f = drop / "papers.csv"
    f.write_bytes(b"SID\n2\n")

    asyncio.run(
        _append_watch_loop(
            settings,
            oxi.client,
            asyncio.Event(),
            events_source=_events_once([(Change.added, str(f))]),
        )
    )

    assert not f.exists()  # moved, not left in place
    assert (settings.append_drop_root / dataset_id / ".error" / "papers.csv").exists()
    rec = json.loads((tmp_path / "jobs.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert rec["kind"] == "append"
    assert rec["status"] == "error"


# ----------------------------------------------------------------------------
# togomcp auto-publish hooks (ADR togomcp-auto-publish.md)
# ----------------------------------------------------------------------------


def _togomcp_settings(tmp: Path):
    s = _settings(tmp)
    s.togomcp_dir = tmp / "togomcp"
    return s


def test_promote_publishes_projected_mie_to_togomcp(tmp_path: Path) -> None:
    dataset_id = _ingested_dataset(tmp_path)
    oxi = _PromoteOxi()
    app = build_app(_togomcp_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    live = f"https://kumagallium.github.io/asterism/graph/canonical/{dataset_id}/v1"
    with TestClient(app, headers=_AUTH) as client:
        body = client.post(f"/api/datasets/{dataset_id}/promote").json()
    # The side-effect is disclosed in the response, under togomcp's CANONICAL
    # database name (hyphens stripped — see togomcp_sync.togomcp_database).
    database = togomcp_sync.togomcp_database(dataset_id)
    assert body["togomcp"] == {"published": True, "database": database}
    # ...the MIE landed in the TOGOMCP_DIR layout, pinned to the live graph...
    import yaml as _yaml

    published = _yaml.safe_load(
        (tmp_path / "togomcp" / "mie" / f"{database}.yaml").read_text(encoding="utf-8")
    )
    assert published["schema_info"]["graphs"] == [live]
    assert published["schema_info"]["endpoint"] == "http://oxigraph:7878/query"
    # ...and the endpoints.csv row routes the database to the raw store endpoint.
    rows = (tmp_path / "togomcp" / "resources" / "endpoints.csv").read_text(encoding="utf-8")
    assert f"{database},http://oxigraph:7878/query,oxigraph,sparql" in rows


class _PromoteWithMetaOxi:
    """Like ``_PromoteOxi``, but a CONSTRUCT issued with ``Accept: text/turtle``
    (:func:`asterism.metadata.fetch_metadata_graph`) returns a real description
    graph instead of falling through to the alignment-SELECT fallback rows —
    exercises the store-read branch of ``_mie_text_for_publish`` (ADR
    dataset-description-in-the-store.md §7.3), not just its fallback.
    """

    def __init__(self, meta_turtle: str) -> None:
        self.updates: list[str] = []
        self.stores: list[str | None] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/update":
                self.updates.append(request.content.decode())
                return httpx.Response(204)
            if request.url.path == "/store":
                self.stores.append(request.url.params.get("graph"))
                return httpx.Response(204)
            if request.headers.get("accept") == "text/turtle":
                return httpx.Response(
                    200, text=meta_turtle, headers={"content-type": "text/turtle"}
                )
            q = request.content.decode()
            if "COUNT" in q and "GRAPH" not in q:
                rows = [{"c": {"value": "0"}}]
            elif "COUNT" in q:
                rows = [{"c": {"value": "1640"}}]
            elif "?__cg" in q:
                rows = []
            elif "GRAPH <" in q:
                rows = [{"x": {"type": "uri", "value": "https://ex#draftProp"}}]
            else:
                rows = []
            return httpx.Response(
                200,
                text=json.dumps({"results": {"bindings": rows}}),
                headers={"content-type": "application/sparql-results+json"},
            )

        inner = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://test"
        )
        self.client = OxigraphClient(OxigraphConfig(base_url="http://test"), client=inner)


def test_promote_publishes_meta_graph_projection_byte_for_byte(tmp_path: Path) -> None:
    """ADR §7.3: when the store already holds a (non-empty) description graph,
    promote publishes THAT to togomcp — not the registry ``mie.yaml`` — and the
    published document is byte-identical to projecting the fetched graph
    directly (``project_mie_yaml`` then ``togomcp_sync.project_mie``)."""
    dataset_id = _ingested_dataset(tmp_path)
    graph = build_metadata_graph(
        {
            "schema_info": {
                "title": "Store Title",
                "description": "from the store, not mie.yaml",
            }
        },
        dataset_id,
    )
    meta_turtle = metadata_turtle(graph)
    oxi = _PromoteWithMetaOxi(meta_turtle)
    app = build_app(_togomcp_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    live = f"https://kumagallium.github.io/asterism/graph/canonical/{dataset_id}/v1"
    with TestClient(app, headers=_AUTH) as client:
        body = client.post(f"/api/datasets/{dataset_id}/promote").json()
    database = togomcp_sync.togomcp_database(dataset_id)
    assert body["togomcp"] == {"published": True, "database": database}
    published_text = (tmp_path / "togomcp" / "mie" / f"{database}.yaml").read_text(
        encoding="utf-8"
    )
    expected = togomcp_sync.project_mie(
        project_mie_yaml(graph, dataset_id),
        endpoint_url="http://oxigraph:7878/query",
        live_graph=live,
    )
    assert published_text == expected
    # ...and it is NOT the registry mie.yaml's title (proof the store won, not
    # the file the ADR demotes to a projection).
    assert "Store Title" in published_text
    assert "schema_info:\n  title: x" not in published_text


def test_promote_falls_back_to_registry_mie_when_meta_graph_fails_to_project(
    tmp_path: Path,
) -> None:
    """``_mie_text_for_publish``'s docstring promises that a store read/parse
    failure degrades to the registry's ``mie.yaml`` rather than failing the
    promote. A non-empty but malformed meta graph (a ``ast:index`` literal
    that is not an int, so ``project_mie_yaml`` raises ``ValueError`` inside
    ``_extra_sections``) must hit that same fallback — not bubble a 500 out
    of an already-committed promote."""
    dataset_id = _ingested_dataset(tmp_path)
    subject = f"{substrate.DATASET_IRI_BASE}{dataset_id}"
    meta_turtle = (
        "@prefix ast: <https://kumagallium.github.io/asterism/vocab#> .\n"
        f"<{subject}> ast:hasExtraSection <{subject}#extra1> .\n"
        f"<{subject}#extra1> ast:sectionName \"x\" ;\n"
        '    ast:index "not-an-int" ;\n'
        '    ast:yaml "not valid" .\n'
    )
    oxi = _PromoteWithMetaOxi(meta_turtle)
    app = build_app(_togomcp_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        response = client.post(f"/api/datasets/{dataset_id}/promote")
    # The malformed graph must not turn an already-committed promote into a 500.
    assert response.status_code == 200
    body = response.json()
    assert body["promoted"] is True
    database = togomcp_sync.togomcp_database(dataset_id)
    assert body["togomcp"] == {"published": True, "database": database}
    # ...and it published the registry's mie.yaml, not a half-formed projection.
    published_text = (tmp_path / "togomcp" / "mie" / f"{database}.yaml").read_text(
        encoding="utf-8"
    )
    assert "schema_info:\n  title: x" in published_text


def test_promote_without_togomcp_config_stays_silent(tmp_path: Path) -> None:
    dataset_id = _ingested_dataset(tmp_path)
    oxi = _PromoteOxi()
    app = build_app(_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    with TestClient(app, headers=_AUTH) as client:
        body = client.post(f"/api/datasets/{dataset_id}/promote").json()
    assert "togomcp" not in body  # feature off -> response shape unchanged
    assert not (tmp_path / "togomcp").exists()


def test_retract_unlists_and_reinstate_republishes_togomcp(tmp_path: Path) -> None:
    dataset_id = _ingested_dataset(tmp_path)
    oxi = _PromoteOxi()
    app = build_app(_togomcp_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    mie_file = tmp_path / "togomcp" / "mie" / f"{togomcp_sync.togomcp_database(dataset_id)}.yaml"
    with TestClient(app, headers=_AUTH) as client:
        assert client.post(f"/api/datasets/{dataset_id}/promote").status_code == 200
        assert mie_file.exists()
        assert client.post(f"/api/datasets/{dataset_id}/retract").status_code == 200
        # Retract unlists: MIE file and endpoints.csv row are gone.
        assert not mie_file.exists()
        rows = (tmp_path / "togomcp" / "resources" / "endpoints.csv").read_text(
            encoding="utf-8"
        )
        assert togomcp_sync.togomcp_database(dataset_id) not in rows
        # Reinstate republishes (live pointer falls back to the canonical key
        # graph when the fake store has no liveGraph binding).
        assert client.post(f"/api/datasets/{dataset_id}/reinstate").status_code == 200
        assert mie_file.exists()


def test_delete_unlists_togomcp(tmp_path: Path) -> None:
    dataset_id = _ingested_dataset(tmp_path)
    oxi = _PromoteOxi()
    app = build_app(_togomcp_settings(tmp_path), oxigraph_client=oxi.client, start_watcher=False)
    mie_file = tmp_path / "togomcp" / "mie" / f"{togomcp_sync.togomcp_database(dataset_id)}.yaml"
    with TestClient(app, headers=_AUTH) as client:
        assert client.post(f"/api/datasets/{dataset_id}/promote").status_code == 200
        assert mie_file.exists()
        r = client.delete(f"/api/datasets/{dataset_id}?force=true")
        assert r.status_code == 200, r.text
    assert not mie_file.exists()
