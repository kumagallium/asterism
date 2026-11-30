"""End-to-end validate against the committed starrydata-min fixture (CI gate).

This is the regression net for `asterism-validate`: the fixture under
``tests/fixtures/starrydata_min/`` is a tiny, correct, starrydata-shaped bundle
that must pass every live trap that has its input here (T2, T4, T5, T7; T9 has no
RML in the fixture). Running it in CI means any change that breaks a trap checker
fails the build, without needing the full starrydata export or an API key.

検査の名前は詰めない（ADR trap-checks-tidy）: T1・T3・T6・T8 は外したので欠番。
"""
from __future__ import annotations

from pathlib import Path

from asterism_step0.validate import SchemaBundle, spec_source_files, validate_schema

FIXTURE = Path(__file__).parent / "fixtures" / "starrydata_min"


def _bundle(**overrides: object) -> SchemaBundle:
    base: dict[str, object] = {
        "diagram_md": FIXTURE / "diagram.md",
        "mie_yaml": FIXTURE / "mie.yaml",
        "mapping_ir_yaml": FIXTURE / "mapping.yaml",
        "source_csvs": [
            FIXTURE / "papers.csv",
            FIXTURE / "samples.csv",
            FIXTURE / "curves.csv",
        ],
    }
    base.update(overrides)
    return SchemaBundle(**base)  # type: ignore[arg-type]


def test_fixture_files_exist() -> None:
    for name in ("diagram.md", "mie.yaml", "mapping.yaml",
                 "papers.csv", "samples.csv", "curves.csv"):
        assert (FIXTURE / name).is_file(), f"missing fixture file: {name}"


def test_fixture_bundle_passes_all_traps() -> None:
    report = validate_schema(_bundle())
    status = {r.trap_id: r.status for r in report.results}
    assert list(status) == ["T2", "T4", "T5", "T7", "T9", "T10"]
    for trap in ("T2", "T4", "T5", "T7"):
        assert status[trap] == "pass", f"{trap} not pass: {status[trap]} - {report.results}"
    assert status["T9"] == "skip"  # fixture bundle carries no RML mapping
    # T10 parses the fixture's §7 examples when pyoxigraph is available (CI
    # installs the ingest package, which carries it) and skips without it.
    assert status["T10"] in {"pass", "skip"}, f"T10: {status['T10']} - {report.results}"
    assert report.exit_code() == 0


def test_fixture_sources_are_the_ones_the_spec_names() -> None:
    """保存の道と自動修正が渡すのと同じ選び方で、見本の 3 つの表が全部選ばれる
    （T2 が 3 つとも読んでいる＝skip で素通りしていない）。"""
    sources = spec_source_files(FIXTURE / "mapping.yaml", FIXTURE)
    assert sorted(p.name for p in sources) == ["curves.csv", "papers.csv", "samples.csv"]
    report = validate_schema(_bundle(source_csvs=sources))
    t2 = next(r for r in report.results if r.trap_id == "T2")
    assert t2.status == "pass", t2.detail
    assert len(t2.evidence) == 3


def test_fixture_t2_catches_a_bom_file_read_with_another_codec(tmp_path: Path) -> None:
    """わざと落とす: 見本の表を UTF-8 の BOM つきにし、§9 が latin-1 で読むと言うと
    T2 が落ちて終了コードが 1 になる。"""
    for name in ("papers.csv", "samples.csv", "curves.csv"):
        (tmp_path / name).write_bytes((FIXTURE / name).read_bytes())
    (tmp_path / "papers.csv").write_bytes(b"\xef\xbb\xbf" + (FIXTURE / "papers.csv").read_bytes())
    spec = tmp_path / "mapping.yaml"
    spec.write_text(
        (FIXTURE / "mapping.yaml").read_text(encoding="utf-8")
        + "\ndialects:\n  papers.csv:\n    encoding: latin-1\n",
        encoding="utf-8",
    )
    report = validate_schema(
        _bundle(mapping_ir_yaml=spec, source_csvs=spec_source_files(spec, tmp_path))
    )
    t2 = next(r for r in report.results if r.trap_id == "T2")
    assert t2.status == "fail", t2.detail
    assert any("papers.csv" in e and "latin-1" in e for e in t2.evidence)
    assert report.exit_code() == 1
