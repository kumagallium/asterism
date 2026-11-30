"""Tests for asterism_step0.validate (the live traps: T2, T4, T5, T7, T9, T10)."""
from __future__ import annotations

from pathlib import Path
from textwrap import dedent

from asterism_step0.validate import (
    SchemaBundle,
    _check_t2_bom,
    _check_t4_keywords,
    _check_t5_mermaid_escape,
    _check_t7_rationale,
    _check_t9_rml_closed_set,
    _lint_classdiagram,
    render_report,
    spec_source_files,
    validate_schema,
)

FIXTURES = Path(__file__).parent / "fixtures"

# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------


def _write(path: Path, content: str) -> Path:
    path.write_text(dedent(content).lstrip("\n"), encoding="utf-8")
    return path


def _write_bytes(path: Path, content: bytes) -> Path:
    path.write_bytes(content)
    return path


# A minimal MIE template — tests Edit specific sections.
_BASE_MIE = """
schema_info:
  title: Test
  description: Test dataset.
  base_uri: https://example.com/test/
  keywords:
    - one
    - two
    - three
    - four
    - five
  categories:
    - test
shape_expressions: |
  PREFIX sdr: <https://example.com/test/resource/>
  <SampleShape> {
    dcterms:identifier xsd:string ;
  }
sample_rdf_entries: []
architectural_notes: |
  Decision: use composite keys.
  Why: SID alone has 28 collisions in papers.csv.
  Alternatives: UUIDs (loses upstream link).
  Trade-offs: longer IRIs.
"""


# ----------------------------------------------------------------------------
# T2: BOM handling
# ----------------------------------------------------------------------------


def _bom_spec(encoding: str | None) -> str:
    """A §9 spec over ``bom.csv``, optionally pinning a ``dialects:`` encoding.

    Omitting it exercises the IR parser's own default (utf-8-sig) — "the spec
    says nothing" means "the ingest reads BOM-safely", not "unknown".
    """
    dialects = f'dialects:\n  bom.csv:\n    encoding: {encoding}\n' if encoding else ""
    return (
        "version: 1\n"
        'prefixes:\n  sdr: "https://example.com/r/"\n'
        + dialects
        + "maps:\n"
        "  - name: row\n"
        "    source: bom.csv\n"
        "    subject:\n"
        '      template: "sdr:row/{SID}"\n'
        "      classes: [ex:Row]\n"
        "    properties: []\n"
    )


def test_t2_passes_when_spec_reads_utf8_sig(tmp_path: Path) -> None:
    csv = _write_bytes(tmp_path / "bom.csv", b"\xef\xbb\xbfSID,a\n1,x\n")
    spec = _write(tmp_path / "mapping.yaml", _bom_spec("utf-8-sig"))
    res = _check_t2_bom(SchemaBundle(mapping_ir_yaml=spec, source_csvs=[csv]))
    assert res.status == "pass", res.detail
    assert any("BOM" in e for e in res.evidence)


def test_t2_passes_when_spec_declares_no_encoding(tmp_path: Path) -> None:
    """No ``dialects:`` entry — the IR default (utf-8-sig) is what runs."""
    csv = _write_bytes(tmp_path / "bom.csv", b"\xef\xbb\xbfSID,a\n1,x\n")
    spec = _write(tmp_path / "mapping.yaml", _bom_spec(None))
    res = _check_t2_bom(SchemaBundle(mapping_ir_yaml=spec, source_csvs=[csv]))
    assert res.status == "pass", res.detail


def test_t2_passes_on_a_bom_file_pinned_to_plain_utf8(tmp_path: Path) -> None:
    """読む段が BOM を落とすので、設計が ``utf-8`` と書いても列名には残らない。
    T2 は「書き方が危なそうか」でなく「読んだ見出しに残っているか」で決める。"""
    csv = _write_bytes(tmp_path / "bom.csv", b"\xef\xbb\xbfSID,a\n1,x\n")
    spec = _write(tmp_path / "mapping.yaml", _bom_spec("utf-8"))
    res = _check_t2_bom(SchemaBundle(mapping_ir_yaml=spec, source_csvs=[csv]))
    assert res.status == "pass", res.detail
    assert res.fix == ""


def test_t2_fails_when_a_bom_reaches_a_column_name(tmp_path: Path, monkeypatch) -> None:
    """わざと落とす: 読む段の BOM 落としを止めると、T2 が最後の砦として落ちる。"""
    from asterism_step0 import dialect

    monkeypatch.setattr(dialect, "_skip_bom", lambda fh: None)
    csv = _write_bytes(tmp_path / "bom.csv", b"\xef\xbb\xbfSID,a\n1,x\n")
    spec = _write(tmp_path / "mapping.yaml", _bom_spec("utf-8"))
    res = _check_t2_bom(SchemaBundle(mapping_ir_yaml=spec, source_csvs=[csv]))
    assert res.status == "fail", res.detail
    assert "SID" in " ".join(res.evidence)
    assert "utf-8-sig" in res.fix
    assert "§9" in res.fix


def test_t2_fails_when_a_utf8_bom_file_is_read_with_another_codec(tmp_path: Path) -> None:
    """読む段が救えない形: UTF-8 の BOM つきファイルを latin-1 で読むと、BOM の 3 バイトが
    ふつうの文字になって最初の列名に付く（U+FEFF にならないので読む段は落とせない）。"""
    csv = _write_bytes(tmp_path / "bom.csv", b"\xef\xbb\xbfSID,a\n1,x\n")
    spec = _write(tmp_path / "mapping.yaml", _bom_spec("latin-1"))
    res = _check_t2_bom(SchemaBundle(mapping_ir_yaml=spec, source_csvs=[csv]))
    assert res.status == "fail", res.detail
    assert "latin-1" in " ".join(res.evidence)
    assert "SID" in " ".join(res.evidence)  # 壊れた列名を見せる


def test_t2_does_not_fail_a_codec_that_cannot_decode_the_bom(tmp_path: Path) -> None:
    """cp932 は BOM の 3 バイトを読めない。取り込みは読める文字コードで読み直すので、
    列名は壊れない。T2 は「見ていない」と言い、止めない。"""
    csv = _write_bytes(tmp_path / "bom.csv", b"\xef\xbb\xbfSID,a\n1,x\n")
    spec = _write(tmp_path / "mapping.yaml", _bom_spec("cp932"))
    res = _check_t2_bom(SchemaBundle(mapping_ir_yaml=spec, source_csvs=[csv]))
    assert res.status == "skip", res.detail
    assert "not checked" in " ".join(res.evidence)


def test_t2_fix_says_when_no_encoding_can_help(tmp_path: Path) -> None:
    """見出しの途中に BOM がある（2 つのファイルをつないだ形）。文字コードでは直らない
    ことを、直し方の文が言う。"""
    csv = _write_bytes(tmp_path / "bom.csv", "SID,\ufeffa\n1,x\n".encode())
    spec = _write(tmp_path / "mapping.yaml", _bom_spec(None))
    res = _check_t2_bom(SchemaBundle(mapping_ir_yaml=spec, source_csvs=[csv]))
    assert res.status == "fail", res.detail
    assert "INSIDE the header" in res.fix


def test_t2_plain_utf8_on_a_bom_free_file_is_not_a_failure(tmp_path: Path) -> None:
    """T2 is about a BOM leaking into a column name. No BOM, no trap."""
    csv = _write(tmp_path / "bom.csv", "SID,a\n1,x\n")
    spec = _write(tmp_path / "mapping.yaml", _bom_spec("utf-8"))
    res = _check_t2_bom(SchemaBundle(mapping_ir_yaml=spec, source_csvs=[csv]))
    assert res.status == "pass", res.detail


def test_t2_reads_through_the_pinned_dialect(tmp_path: Path) -> None:
    """前置きが 2 行ある cp932 のファイルも、§9 の読み設定のとおりに読んで確かめる
    （読めないファイルで検査ごと落ちない）。"""
    csv = _write_bytes(tmp_path / "bom.csv", "# 装置\n# 日付\nSID,名前\n1,あ\n".encode("cp932"))
    spec = _write(
        tmp_path / "mapping.yaml",
        _bom_spec("cp932").replace("encoding: cp932\n", "encoding: cp932\n    skip_rows: 2\n"),
    )
    res = _check_t2_bom(SchemaBundle(mapping_ir_yaml=spec, source_csvs=[csv]))
    assert res.status == "pass", res.detail


def test_t2_skips_a_file_the_pinned_encoding_cannot_read(tmp_path: Path) -> None:
    """文字コードが合わないのは別の欠陥。T2 は例外で落ちず、見ていないと言う。"""
    csv = _write_bytes(tmp_path / "bom.csv", "SID,名前\n1,あ\n".encode("cp932"))
    spec = _write(tmp_path / "mapping.yaml", _bom_spec("utf-8"))
    res = _check_t2_bom(SchemaBundle(mapping_ir_yaml=spec, source_csvs=[csv]))
    assert res.status == "skip", res.detail
    assert "not checked" in " ".join(res.evidence)


def test_t2_skips_without_a_spec(tmp_path: Path) -> None:
    csv = _write(tmp_path / "bom.csv", "SID,a\n1,x\n")
    res = _check_t2_bom(SchemaBundle(source_csvs=[csv]))
    assert res.status == "skip"


def test_spec_source_files_returns_only_what_the_spec_names(tmp_path: Path) -> None:
    """元データの置き場には、設計が表として読まない物（JSON の原本など）もある。"""
    _write(tmp_path / "bom.csv", "SID,a\n1,x\n")
    _write(tmp_path / "other.json", "{}\n")
    spec = _write(tmp_path / "mapping.yaml", _bom_spec(None))
    assert spec_source_files(spec, tmp_path) == [tmp_path / "bom.csv"]
    assert spec_source_files(spec, None) == []
    assert spec_source_files(None, tmp_path) == []
    assert spec_source_files(spec, tmp_path / "missing") == []


def test_spec_source_files_leaves_out_a_non_tabular_source(tmp_path: Path) -> None:
    """§9 が JSON を名指ししても、表として読む検査には渡さない（T4 の候補に JSON の
    断片が混ざり、T2 が JSON を「BOM なし」と言ってしまう）。"""
    _write(tmp_path / "a.json", '[{"SID": 1, "name": "x"}]\n')
    spec = _write(
        tmp_path / "mapping.yaml", _bom_spec(None).replace("source: bom.csv", "source: a.json")
    )
    assert spec_source_files(spec, tmp_path) == []


def test_spec_source_files_refuses_a_path_outside_the_directory(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    _write(tmp_path / "secret.csv", "a\n1\n")
    spec = _write(
        tmp_path / "mapping.yaml",
        _bom_spec(None).replace("source: bom.csv", "source: ../secret.csv"),
    )
    assert spec_source_files(spec, tmp_path / "src") == []


# ----------------------------------------------------------------------------
# T4: MIE keywords / categories
# ----------------------------------------------------------------------------


def test_t4_passes_with_enough_keywords(tmp_path: Path) -> None:
    mie = _write(tmp_path / "mie.yaml", _BASE_MIE)
    res = _check_t4_keywords(SchemaBundle(mie_yaml=mie))
    assert res.status == "pass"


def test_t4_fails_with_too_few_keywords(tmp_path: Path) -> None:
    mie = _write(
        tmp_path / "mie.yaml",
        """
        schema_info:
          title: Tiny
          keywords:
            - one
            - two
          categories:
            - x
        """,
    )
    res = _check_t4_keywords(SchemaBundle(mie_yaml=mie))
    assert res.status == "fail"
    assert "keywords" in res.detail


# ----------------------------------------------------------------------------
# T5: Mermaid colon escape
# ----------------------------------------------------------------------------


def test_t5_passes_with_clean_labels(tmp_path: Path) -> None:
    md = _write(
        tmp_path / "diagram.md",
        """
        ```mermaid
        classDiagram
            Paper "1" --> "*" Sample : has
            Sample --> Curve : measured
        ```
        """,
    )
    res = _check_t5_mermaid_escape(SchemaBundle(diagram_md=md))
    assert res.status == "pass"


def test_t5_fails_when_label_contains_colon(tmp_path: Path) -> None:
    md = _write(
        tmp_path / "diagram.md",
        """
        ```mermaid
        classDiagram
            Paper --> Sample : schema:author
        ```
        """,
    )
    res = _check_t5_mermaid_escape(SchemaBundle(diagram_md=md))
    assert res.status == "fail"
    assert "schema:author" in str(res.evidence)


def test_t5_passes_on_rich_classdiagram_with_members_and_notes(tmp_path: Path) -> None:
    """The full ttl2mermaid shape (member blocks + note-for) must stay clean —
    guards against the new lint false-flagging valid output."""
    md = _write(
        tmp_path / "diagram.md",
        """
        ```mermaid
        classDiagram
            direction LR
            class Curve {
                +hasXUnit xsd_string
                +hasYUnit xsd_string
            }
            class Sample {
                +composition xsd_string
            }
            Sample --> Curve : measured
            note for Curve "subClassOf prov_Entity"
        ```
        """,
    )
    res = _check_t5_mermaid_escape(SchemaBundle(diagram_md=md))
    assert res.status == "pass", res.detail


# ---- classDiagram lint (warn-level, best-effort) --------------------------


def test_lint_clean_classdiagram_has_no_issues() -> None:
    block = (
        "classDiagram\n"
        "    direction LR\n"
        "    class Paper\n"
        "    class Sample\n"
        "    Sample --> Paper : fromPaper\n"
    )
    assert _lint_classdiagram(block) == []


def test_lint_flags_illegal_class_name_char() -> None:
    issues = _lint_classdiagram("classDiagram\n    class Thermal-Conductivity\n")
    assert any("Thermal-Conductivity" in i and "reject" in i for i in issues)


def test_lint_flags_invalid_relation_arrow() -> None:
    issues = _lint_classdiagram("classDiagram\n    A -> B\n")
    assert any("'->'" in i and "arrow" in i for i in issues)
    issues2 = _lint_classdiagram("classDiagram\n    A ==> B\n")
    assert any("'==>'" in i for i in issues2)


def test_lint_flags_member_colon() -> None:
    block = "classDiagram\n    class Sample {\n        +value: Float\n    }\n"
    issues = _lint_classdiagram(block)
    assert any("member" in i and "':'" in i for i in issues)


def test_lint_flags_unquoted_paren_label() -> None:
    issues = _lint_classdiagram("classDiagram\n    A --> B : has (mW/mK)\n")
    assert any("paren" in i or "bracket" in i for i in issues)


def test_lint_flags_missing_diagram_header() -> None:
    issues = _lint_classdiagram("    A --> B\n    C --> D\n")
    assert any("diagram header" in i for i in issues)


def test_lint_ignores_foreign_diagram_type() -> None:
    # A flowchart is a different grammar — the classDiagram lint stays quiet.
    assert _lint_classdiagram("flowchart TD\n    A --> B\n") == []


def test_lint_allows_cardinality_and_generics() -> None:
    block = (
        'classDiagram\n'
        '    Paper "1" --> "*" Sample : has\n'
        "    class Box~T~\n"
    )
    assert _lint_classdiagram(block) == []


def test_t5_warns_on_broken_fixture_diagram() -> None:
    """★ 2026-07-08 dogfood regression: an AI-generated diagram.md that Mermaid 11
    rejects (bomb icons in the UI) must surface as a non-blocking WARN, listing
    the specific breakage, without failing CI (ingest/promote are unaffected)."""
    md = FIXTURES / "mermaid_invalid" / "diagram.md"
    res = _check_t5_mermaid_escape(SchemaBundle(diagram_md=md))
    assert res.status == "warn", res.detail
    ev = "\n".join(res.evidence)
    assert "Thermal-Conductivity" in ev  # illegal class-name char
    assert "'->'" in ev  # malformed arrow
    assert "member" in ev  # +value: Float
    # warn is non-blocking: it must not push the whole report to a failure.
    report = validate_schema(SchemaBundle(diagram_md=md))
    assert report.exit_code() == 0




# ----------------------------------------------------------------------------
# T7: Why / Alternatives / Trade-offs
# ----------------------------------------------------------------------------


def test_t7_passes_with_all_three_keywords(tmp_path: Path) -> None:
    mie = _write(tmp_path / "mie.yaml", _BASE_MIE)
    res = _check_t7_rationale(SchemaBundle(mie_yaml=mie))
    assert res.status == "pass"


def test_t7_warns_when_missing_keyword(tmp_path: Path) -> None:
    mie = _write(
        tmp_path / "mie.yaml",
        """
        architectural_notes: |
          We chose composite keys. Why: collisions.
        """,
    )
    res = _check_t7_rationale(SchemaBundle(mie_yaml=mie))
    assert res.status == "warn"
    assert "Alternatives" in res.detail or "Trade-offs" in res.detail




# ----------------------------------------------------------------------------
# End-to-end: validate_schema + report
# ----------------------------------------------------------------------------


def test_validate_schema_returns_the_live_traps(tmp_path: Path) -> None:
    """名前は詰めない: 外した T1・T3・T6・T8 は欠番のまま。"""
    bundle = SchemaBundle()  # everything skips
    report = validate_schema(bundle)
    assert [r.trap_id for r in report.results] == ["T2", "T4", "T5", "T7", "T9", "T10"]
    assert report.exit_code() == 0  # all skips, no failures


def test_validate_schema_exits_1_on_failure(tmp_path: Path) -> None:
    csv = _write_bytes(tmp_path / "bom.csv", b"\xef\xbb\xbfSID,a\n1,x\n")
    spec = _write(tmp_path / "mapping.yaml", _bom_spec("latin-1"))  # T2 fails
    report = validate_schema(SchemaBundle(mapping_ir_yaml=spec, source_csvs=[csv]))
    assert report.exit_code() == 1
    assert any(r.trap_id == "T2" and r.status == "fail" for r in report.results)


# ----------------------------------------------------------------------------
# Trap T9: RML closed-set (declarative substrate). allowed_fn_iris is injected
# so these tests don't need the asterism (ingest) package installed.
# ----------------------------------------------------------------------------

_FN = "https://kumagallium.github.io/asterism/fn/"

_VALID_RML = (
    "@prefix rr:   <http://www.w3.org/ns/r2rml#> .\n"
    "@prefix rml:  <http://semweb.mmlab.be/ns/rml#> .\n"
    "@prefix ql:   <http://semweb.mmlab.be/ns/ql#> .\n"
    "@prefix rmlf: <http://w3id.org/rml/> .\n"
    "@prefix fn:   <https://kumagallium.github.io/asterism/fn/> .\n"
    '<#M> a rr:TriplesMap ;\n'
    '  rml:logicalSource [ rml:source "c.csv" ; rml:referenceFormulation ql:CSV ] ;\n'
    '  rr:subjectMap [ rr:template "https://ex/{id}" ] ;\n'
    "  rr:predicateObjectMap [ rr:predicate <https://ex/m> ; rr:objectMap [\n"
    "      rmlf:functionExecution [ rmlf:function fn:float_array_max ;\n"
    '        rmlf:input [ rmlf:parameter fn:p_value ;\n'
    '          rmlf:inputValueMap [ rml:reference "y" ] ] ] ] ] .\n'
)


def test_t9_skips_without_rml() -> None:
    assert _check_t9_rml_closed_set(SchemaBundle()).status == "skip"


def test_t9_passes_when_all_functions_vetted(tmp_path: Path) -> None:
    rml = _write(tmp_path / "m.rml.ttl", _VALID_RML)
    allowed = {_FN + "float_array_max", _FN + "date_iso"}
    r = _check_t9_rml_closed_set(SchemaBundle(rml_ttl=rml), allowed_fn_iris=allowed)
    assert r.status == "pass", r.detail


def test_t9_fails_on_out_of_set_function(tmp_path: Path) -> None:
    rogue = _VALID_RML.replace("fn:float_array_max", "fn:run_shell")
    rml = _write(tmp_path / "m.rml.ttl", rogue)
    allowed = {_FN + "float_array_max"}
    r = _check_t9_rml_closed_set(SchemaBundle(rml_ttl=rml), allowed_fn_iris=allowed)
    assert r.status == "fail"
    assert any("run_shell" in e for e in r.evidence)


def test_t9_fails_on_malformed_turtle(tmp_path: Path) -> None:
    rml = _write(tmp_path / "bad.rml.ttl", "<<<< definitely not turtle")
    r = _check_t9_rml_closed_set(SchemaBundle(rml_ttl=rml), allowed_fn_iris=set())
    assert r.status == "fail"
    assert "parse" in r.detail.lower()


def test_t9_fails_when_rml_file_missing(tmp_path: Path) -> None:
    r = _check_t9_rml_closed_set(SchemaBundle(rml_ttl=tmp_path / "nope.ttl"))
    assert r.status == "fail"


def test_t9_flows_through_validate_schema(tmp_path: Path) -> None:
    rml = _write(tmp_path / "m.rml.ttl", _VALID_RML)
    report = validate_schema(
        SchemaBundle(rml_ttl=rml), allowed_fn_iris={_FN + "float_array_max"}
    )
    t9 = next(r for r in report.results if r.trap_id == "T9")
    assert t9.status == "pass"
    assert report.exit_code() == 0


def test_render_report_includes_glyphs_and_summary(tmp_path: Path) -> None:
    mie = _write(tmp_path / "mie.yaml", _BASE_MIE)
    report = validate_schema(SchemaBundle(mie_yaml=mie))
    md = render_report(report)
    assert "# Schema validation report" in md
    assert "**Summary**" in md
    # Glyph for at least one passed trap should appear
    assert "✓" in md or "·" in md


# ---------------------------------------------------------------------------
# broken (LLM-drafted) MIE YAML is a FINDING, never a crash
# ---------------------------------------------------------------------------


def test_unparseable_mie_yaml_is_a_fail_not_a_crash(tmp_path: Path) -> None:
    # The exact live failure: a weak model emitted a sparql_query_examples list
    # whose item breaks the YAML grammar; validate_schema inside /api/materialize
    # crashed with ParserError -> HTTP 500. Every MIE-reading trap check must
    # report it as a fixable finding instead.

    mie = tmp_path / "broken.mie.yaml"
    mie.write_text(
        "schema_info:\n"
        "  keywords: [a, b, c, d, e]\n"
        "sparql_query_examples:\n"
        '  - "Find the composition with the\n'  # unterminated quoted scalar
        "  - broken item\n",
        encoding="utf-8",
    )
    csv = _write(tmp_path / "d.csv", "SID\n1\n")
    bundle = SchemaBundle(mie_yaml=mie, source_csvs=[csv])

    for check in (_check_t4_keywords, _check_t7_rationale):
        res = check(bundle)  # must NOT raise
        assert res.status == "fail", (check.__name__, res.status)
        assert "not parseable YAML" in res.detail
        assert "§7" in res.detail  # tells the reviewer WHERE to fix


# ---------------------------------------------------------------------------
# Fix recipes: a failing trap must hand the AI/user a deterministic recipe —
# WHERE (section + YAML path), WHAT SHAPE, and a paste-ready example derived
# from the design itself (2026-07-14 live incident: the one-click AI fix looped
# forever on T4 because the comment carried only the symptom).
# ---------------------------------------------------------------------------


def _parse_t4_fix_yaml(fix: str) -> dict:
    """Parse the paste-ready YAML block that terminates a T4 fix recipe."""
    import yaml

    idx = fix.index("\nschema_info:")  # block starts at column 0
    return yaml.safe_load(fix[idx + 1 :])


# A T4-failing MIE (1 keyword, 0 categories) with fields worth preserving.
_T4_POOR_MIE = """
schema_info:
  title: Powder diffraction cards
  description: Example measurement set.
  base_uri: https://example.com/xr/
  keywords:
    - card
  categories: []
"""

_T4_MAPPING_IR = """
version: 1
prefixes:
  xr:  "https://example.com/xr#"
  xrr: "https://example.com/xr/resource/"
maps:
  - name: card
    source: cards.csv
    subject:
      template: "xrr:card/{card_id}"
      classes: [xr:Card]
    properties:
      - predicate: xr:peakAngle
        column: two_theta
      - predicate: xr:intensity
        column: intensity
"""


def test_t4_fail_fix_yaml_satisfies_thresholds_when_derivation_is_rich(
    tmp_path: Path,
) -> None:
    """★ The recipe's YAML block must ITSELF pass T4 when the design offers
    enough terms (title + Mermaid classes + §9 mapping IR): parse the block out
    of the fix and check the same thresholds the trap enforces."""
    mie = _write(tmp_path / "mie.yaml", _T4_POOR_MIE)
    diagram = _write(
        tmp_path / "diagram.md",
        """
        ```mermaid
        classDiagram
            class Card
            class Peak
            Peak --> Card : fromCard
        ```
        """,
    )
    ir = _write(tmp_path / "mapping.yaml", _T4_MAPPING_IR)
    res = _check_t4_keywords(
        SchemaBundle(mie_yaml=mie, diagram_md=diagram, mapping_ir_yaml=ir)
    )
    assert res.status == "fail"
    assert res.fix, "a T4 fail must carry a fix recipe"
    assert "§7" in res.fix  # WHERE: the section
    assert "keywords" in res.fix  # WHERE: the YAML path

    info = _parse_t4_fix_yaml(res.fix)["schema_info"]
    assert len(info["keywords"]) >= 5, info["keywords"]
    assert len(info["categories"]) >= 1, info["categories"]
    assert len(info["keywords"]) <= 8  # bounded, not a dump of everything
    # Paste-ready means lossless: the existing schema_info fields survive.
    assert info["title"] == "Powder diffraction cards"
    assert info["description"] == "Example measurement set."
    assert info["base_uri"] == "https://example.com/xr/"
    # No invention: every keyword traces back to the design's own text.
    design_text = (
        _T4_POOR_MIE + diagram.read_text(encoding="utf-8") + _T4_MAPPING_IR
    ).lower()
    for kw in info["keywords"]:
        assert str(kw).lower() in design_text, kw


def test_t4_fix_degenerate_states_thresholds_and_shortfall(tmp_path: Path) -> None:
    """Derivation-poor bundle (no title / diagram / IR / CSVs): the recipe must
    still say the thresholds and exactly how many terms the author must add —
    and must NOT invent keywords to pad the list."""
    mie = _write(
        tmp_path / "mie.yaml",
        """
        schema_info:
          keywords:
            - one
            - two
        """,
    )
    res = _check_t4_keywords(SchemaBundle(mie_yaml=mie))
    assert res.status == "fail"
    assert res.fix
    assert "5" in res.fix  # the keyword threshold, stated
    assert "add 3 more" in res.fix  # the exact shortfall instruction
    info = _parse_t4_fix_yaml(res.fix)["schema_info"]
    # What IS known is kept; nothing invented beyond the generic category slot.
    assert info["keywords"] == ["one", "two"]
    assert len(info["categories"]) >= 1


def test_t4_pass_has_empty_fix(tmp_path: Path) -> None:
    mie = _write(tmp_path / "mie.yaml", _BASE_MIE)
    res = _check_t4_keywords(SchemaBundle(mie_yaml=mie))
    assert res.status == "pass"
    assert res.fix == ""


def test_t4_fix_derives_from_rml_when_no_mapping_ir(tmp_path: Path) -> None:
    """Legacy bundles carry compiled/raw RML but no §9 IR — rr:class and
    rml:reference local names still feed the keyword pool."""
    mie = _write(tmp_path / "mie.yaml", "schema_info:\n  keywords: []\n")
    rml = _write(
        tmp_path / "m.rml.ttl",
        """
        @prefix rr:  <http://www.w3.org/ns/r2rml#> .
        @prefix rml: <http://semweb.mmlab.be/ns/rml#> .
        @prefix ql:  <http://semweb.mmlab.be/ns/ql#> .
        @prefix ex:  <https://example.com/sn#> .
        <#M> a rr:TriplesMap ;
          rml:logicalSource [ rml:source "readings.csv" ; rml:referenceFormulation ql:CSV ] ;
          rr:subjectMap [ rr:template "https://ex/reading/{reading_id}" ;
            rr:class ex:Measurement ] ;
          rr:predicateObjectMap [ rr:predicate ex:temperature ;
            rr:objectMap [ rml:reference "temperature" ] ] .
        """,
    )
    res = _check_t4_keywords(SchemaBundle(mie_yaml=mie, rml_ttl=rml))
    assert res.status == "fail"
    keywords = [str(k).lower() for k in _parse_t4_fix_yaml(res.fix)["schema_info"]["keywords"]]
    assert "measurement" in keywords  # rr:class local name
    assert "temperature" in keywords  # rml:reference column


def test_t4_fix_derives_from_source_csv_headers(tmp_path: Path) -> None:
    """CSV file stems + header columns are the last-resort derivation source."""
    mie = _write(tmp_path / "mie.yaml", "schema_info:\n  keywords: []\n")
    csv = _write(tmp_path / "spectra.csv", "wavelength,absorbance,run_label\n1,2,x\n")
    res = _check_t4_keywords(SchemaBundle(mie_yaml=mie, source_csvs=[csv]))
    assert res.status == "fail"
    keywords = [str(k).lower() for k in _parse_t4_fix_yaml(res.fix)["schema_info"]["keywords"]]
    for term in ("spectra", "wavelength", "absorbance", "run_label"):
        assert term in keywords


def test_t2_fail_fix_prescribes_utf8_sig(tmp_path: Path) -> None:
    csv = _write_bytes(tmp_path / "bom.csv", b"\xef\xbb\xbfSID,a\n1,x\n")
    spec = _write(tmp_path / "mapping.yaml", _bom_spec("latin-1"))
    res = _check_t2_bom(SchemaBundle(mapping_ir_yaml=spec, source_csvs=[csv]))
    assert res.status == "fail"
    assert "utf-8-sig" in res.fix
    assert "§9" in res.fix


def test_t5_fail_fix_points_to_diagram_labels(tmp_path: Path) -> None:
    md = _write(
        tmp_path / "diagram.md",
        """
        ```mermaid
        classDiagram
            Paper --> Sample : schema:author
        ```
        """,
    )
    res = _check_t5_mermaid_escape(SchemaBundle(diagram_md=md))
    assert res.status == "fail"
    assert "§1" in res.fix
    assert "colon" in res.fix.lower() or "':'" in res.fix


def test_t5_warn_lint_fix_points_to_diagram(tmp_path: Path) -> None:
    md = _write(
        tmp_path / "diagram.md",
        "```mermaid\nclassDiagram\n    class Thermal-Conductivity\n```\n",
    )
    res = _check_t5_mermaid_escape(SchemaBundle(diagram_md=md))
    assert res.status == "warn"
    assert "§1" in res.fix


def test_t7_warn_fix_lists_missing_subsections(tmp_path: Path) -> None:
    mie = _write(
        tmp_path / "mie.yaml",
        """
        architectural_notes: |
          We chose composite keys. Why: collisions.
        """,
    )
    res = _check_t7_rationale(SchemaBundle(mie_yaml=mie))
    assert res.status == "warn"
    assert "architectural_notes" in res.fix
    # The recipe names the specific missing subsections from the trap's finding.
    assert "Alternatives" in res.fix and "Trade-offs" in res.fix


def test_t9_fail_fix_prescribes_tier0_closed_set(tmp_path: Path) -> None:
    rogue = _VALID_RML.replace("fn:float_array_max", "fn:run_shell")
    rml = _write(tmp_path / "m.rml.ttl", rogue)
    res = _check_t9_rml_closed_set(
        SchemaBundle(rml_ttl=rml), allowed_fn_iris={_FN + "float_array_max"}
    )
    assert res.status == "fail"
    assert "Tier 0" in res.fix
    assert "§9" in res.fix


def test_broken_mie_fix_prescribes_yaml_repair(tmp_path: Path) -> None:
    mie = tmp_path / "broken.mie.yaml"
    mie.write_text(
        'sparql_query_examples:\n  - "unterminated\n  - broken\n', encoding="utf-8"
    )
    csv = _write(tmp_path / "d.csv", "SID\n1\n")  # T6 needs a source to run at all
    bundle = SchemaBundle(mie_yaml=mie, source_csvs=[csv])
    for check in (_check_t4_keywords, _check_t7_rationale):
        res = check(bundle)
        assert res.status == "fail"
        assert "§7" in res.fix, check.__name__
        assert "YAML" in res.fix, check.__name__


def test_passing_traps_carry_no_fix(tmp_path: Path) -> None:
    """fix is a repair recipe — pass/skip results must leave it empty."""
    mie = _write(tmp_path / "mie.yaml", _BASE_MIE)
    report = validate_schema(SchemaBundle(mie_yaml=mie))
    for r in report.results:
        if r.status in {"pass", "skip"}:
            assert r.fix == "", (r.trap_id, r.status)


def test_render_report_appends_fix_sections(tmp_path: Path) -> None:
    """The CLI report surfaces each recipe in its own trailing section (the trap
    table row keeps only `detail`, so existing consumers are unaffected)."""
    mie = _write(
        tmp_path / "mie.yaml",
        "schema_info:\n  title: Tiny\n  keywords: [one]\n  categories: []\n",
    )
    report = validate_schema(SchemaBundle(mie_yaml=mie))
    md = render_report(report)
    assert "suggested fix" in md
    assert "schema_info:" in md
