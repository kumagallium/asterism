"""The bundle trap validator (T1-T10) inside the self-correction loop.

Why these exist: ``/api/materialize`` runs the trap validator and the kantan
wizard STOPS on a blocking failure with a one-click "AI に直してもらう" button
whose only effect is a refine round. The loop used to converge on a different
validator, so every trap failure surfaced after "converged" and the human's
click was the missing round (live 2026-08-16: ~5 clicks on a 70-line XRD file).

These run the REAL validator over REAL materialized bundles with a scripted
mock LLM — a trap check silently returning nothing would make the whole change
a no-op, so each test pins an ACTUAL trap firing, not just the plumbing.
"""
from __future__ import annotations

from pathlib import Path

from asterism_api.design_loop import _verdict, run_design_loop

_HEADER = b"SID,composition\n1,Bi2Te3\n"

# A legacy raw-RML §9 that references a REAL column — zero IR/RML issues, so the
# only thing that can fail is a trap.
_RML = (
    "## Schema proposal\n\n### 9. RML (declarative mapping)\n\n"
    "```turtle\n"
    "@prefix rr:  <http://www.w3.org/ns/r2rml#> .\n"
    "@prefix rml: <http://semweb.mmlab.be/ns/rml#> .\n"
    "@prefix ql:  <http://semweb.mmlab.be/ns/ql#> .\n"
    "<#M> a rr:TriplesMap ;\n"
    '  rml:logicalSource [ rml:source "data.csv" ; rml:referenceFormulation ql:CSV ] ;\n'
    '  rr:subjectMap [ rr:template "http://x/{SID}" ] ;\n'
    "  rr:predicateObjectMap [ rr:predicate <http://x/c> ;\n"
    '    rr:objectMap [ rml:reference "composition" ] ] .\n'
    "```\n"
)


def _mie(keywords: str, categories: str) -> str:
    return (
        "\n### 7. MIE YAML extras\n\n```yaml\n"
        "schema_info:\n"
        "  title: XRD reference pattern\n"
        f"  keywords: [{keywords}]\n"
        f"  categories: [{categories}]\n"
        "```\n"
    )


# T4 needs ≥ 5 keywords and ≥ 1 category — the classic weak-model miss.
_MD_TRAP_FAIL = _RML + _mie("xrd", "")
_MD_TRAP_OK = _RML + _mie("xrd, diffraction, aluminum, vanadium, tetragonal", "materials")


class _ScriptedLLM:
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, str]] = []
        self.model = "mock-model"

    def complete(self, system_prompt: str, user_message: str) -> str:
        self.calls.append((system_prompt, user_message))
        if len(self._responses) > 1:
            return self._responses.pop(0)
        return self._responses[0]


def _write_csv(tmp_path: Path) -> list[Path]:
    (tmp_path / "data.csv").write_bytes(_HEADER)
    return [tmp_path / "data.csv"]


def _run(tmp_path: Path, llm, *, max_rounds: int = 3):
    features: list[str] = []
    result = run_design_loop(
        _write_csv(tmp_path), "domain hint", tmp_path,
        llm=llm, max_rounds=max_rounds, on_llm_call=features.append,
    )
    return result, features


# ---- the trap actually reaches the loop --------------------------------------


def test_evaluate_reports_a_real_trap_failure(tmp_path: Path) -> None:
    """The ground truth this whole change rests on: a design the IR/RML gates
    accept can still fail a trap, and the round verdict returns it as an issue."""
    (tmp_path / "data.csv").write_bytes(_HEADER)
    _, issues = _verdict(_MD_TRAP_FAIL, tmp_path)
    assert [(i.category, i.subject) for i in issues] == [("trap", "T4")]
    # The message carries the symptom AND the deterministic repair recipe — a
    # symptom-only line loops weak models forever (the 2026-07-14 T4 incident).
    assert "need ≥ 5" in issues[0].message
    assert "schema_info" in issues[0].message
    assert "↳" in issues[0].message


def test_evaluate_is_quiet_on_a_clean_bundle(tmp_path: Path) -> None:
    (tmp_path / "data.csv").write_bytes(_HEADER)
    _, issues = _verdict(_MD_TRAP_OK, tmp_path)
    assert issues == []


# ---- the loop closes it without a human --------------------------------------


def test_trap_failure_is_fixed_by_the_loop_not_the_user(tmp_path: Path) -> None:
    """The behaviour change: round 0 fails T4, the loop refines, round 1 is
    clean. Before this, round 0 was reported "converged" and the user clicked
    "AI に直してもらう" to run exactly this round by hand."""
    llm = _ScriptedLLM([_MD_TRAP_FAIL, _MD_TRAP_OK])
    result, features = _run(tmp_path, llm)
    assert result.converged is True
    assert result.terminal_reason == "converged"
    assert result.initial_issue_count == 1
    assert result.remaining_issues == []
    assert features == ["propose", "propose.autocorrect"]
    # The refine got the trap's own repair recipe, not just the symptom.
    _, refine_user = llm.calls[1]
    assert "T4 MIE keywords / categories" in refine_user
    assert "schema_info" in refine_user


_SPEC = (
    "## Schema proposal\n\n### 9. Declarative mapping spec\n\n"
    "```yaml\n"
    "version: 1\n"
    "prefixes:\n"
    '  ex: "https://ns.invalid/ns#"\n'
    '  exr: "https://ns.invalid/r/"\n'
    "maps:\n"
    "  - name: thing\n"
    "    source: data.csv\n"
    "    subject:\n"
    '      template: "exr:thing/{SID}"\n'
    "      classes: [ex:Thing]\n"
    "    properties:\n"
    "      - predicate: ex:comp\n"
    "        column: composition\n"
    "        function: trim_collapse\n"
    "```\n"
)


def _examples(body: str) -> str:
    """§7 whose `sparql_query_examples` is whatever ``body`` says (T10)."""
    return (
        "\n### 7. MIE YAML extras\n\n```yaml\n"
        "schema_info:\n"
        "  title: XRD reference pattern\n"
        "  keywords: [xrd, diffraction, aluminum, vanadium, tetragonal]\n"
        "  categories: [materials]\n"
        f"sparql_query_examples: {body}\n"
        "```\n"
    )


def test_derivable_trap_is_stamped_instead_of_refined(tmp_path: Path) -> None:
    """A spec-carrying design short of keywords must NOT cost a refine round.

    T4's repair is fully derivable from the design's own class/map/column names,
    so materialize stamps it (WEAK-MODEL-09 / BACKEND-TEXT-11) and the loop
    converges on the first round with one LLM call. Before this the person was
    shown a stop card and pressed "let the AI fix it" to paste back a block the
    machine had already written — the loop a weak model frequently could not
    land (2026-07-14).
    """
    llm = _ScriptedLLM([_SPEC + _mie("xrd", "")])
    result, features = _run(tmp_path, llm)
    assert result.converged is True
    assert result.initial_issue_count == 0
    assert len(llm.calls) == 1  # no repair round at all
    assert features == ["propose"]


def test_trap_forces_the_whole_document_refine(tmp_path: Path) -> None:
    """Surgical repair regenerates ONLY §9 — it cannot reach the §7 MIE where
    T10 lives. A spec-carrying design with a failing trap must therefore take
    the whole-document refine path, or the round would change nothing and the
    loop would stop one round later with the trap still open.

    The trap here is a `sparql_query_examples` that is not a LIST — a shape the
    deterministic repair deliberately leaves alone (it replaces failed entries,
    it does not rebuild the container). T4 no longer serves as the example: its
    repair is derivable, so it never reaches a refine round any more.
    """
    from asterism_step0.spec_repair import SPEC_REPAIR_SYSTEM_PROMPT

    good = '\n  - title: things\n    query: "SELECT ?s WHERE { ?s ?p ?o } LIMIT 5"'
    llm = _ScriptedLLM([_SPEC + _examples("oops-not-a-list"), _SPEC + _examples(good)])
    result, _ = _run(tmp_path, llm)
    assert result.converged is True
    repair_system, _ = llm.calls[1]
    assert repair_system != SPEC_REPAIR_SYSTEM_PROMPT


def test_unfixable_trap_stops_bounded_instead_of_looping(tmp_path: Path) -> None:
    """The loop must not spin on a model that keeps re-emitting the same trap:
    the no-progress detector keys on the trap ID (not the recipe text, which
    embeds derived candidate terms), so an identical failure stops the loop."""
    llm = _ScriptedLLM([_MD_TRAP_FAIL, _MD_TRAP_FAIL, _MD_TRAP_FAIL])
    result, features = _run(tmp_path, llm)
    assert result.converged is False
    assert result.terminal_reason == "no_progress"
    assert any("T4" in m for m in result.remaining_issues)
    assert features == ["propose", "propose.autocorrect"]  # did NOT spin to max


_CLEAN_MIE = _mie("xrd, diffraction, aluminum, vanadium, tetragonal", "materials")


def _legacy_ingester_section(encoding: str) -> str:
    """A §8 block as older designs carried it — no longer read by anything."""
    return (
        "\n### 8. Ingester\n\n```python\n"
        "import csv\n\n\n"
        "def read(path):\n"
        f'    with open(path, encoding="{encoding}", newline="") as fh:\n'
        "        return list(csv.DictReader(fh))\n"
        "```\n"
    )


def test_a_legacy_section_8_no_longer_costs_a_round(tmp_path: Path) -> None:
    """T2 reads the §9 dialect, never a Python sketch. A legacy design still
    carrying a plain-``utf-8`` §8 must converge on the first round: there is
    nothing left to repair, and nothing left to send the model chasing."""
    llm = _ScriptedLLM([_RML + _CLEAN_MIE + _legacy_ingester_section("utf-8")])
    result, features = _run(tmp_path, llm)
    assert result.converged is True
    assert features == ["propose"]  # no autocorrect round was spent
    assert not any("T2" in m for m in result.remaining_issues)


def test_spec_repairable_trap_keeps_the_surgical_path(tmp_path: Path) -> None:
    """A trap that lives in §9 must NOT knock the round onto the whole-document
    path — that path is the one weak models fail worst. Only traps in other
    artifacts (T4 in the §7 MIE) or in the machine-owned ``dialects:`` (T2) do."""
    from asterism_api.design_loop import _SPEC_REPAIRABLE_TRAPS

    assert "T9" in _SPEC_REPAIRABLE_TRAPS  # §9 function: closed set
    for elsewhere in ("T2", "T4", "T5", "T7", "T10"):
        assert elsewhere not in _SPEC_REPAIRABLE_TRAPS
    # 外した検査（ADR trap-checks-tidy）は、どの組にも残さない。
    for retired in ("T1", "T3", "T6", "T8"):
        assert retired not in _SPEC_REPAIRABLE_TRAPS


# ---- T2 を今の道で走らせる（元データを渡す） ---------------------------------------

_BOM_SPEC_MD = (
    "## Schema proposal\n\n### 9. Mapping spec\n\n```yaml\n"
    "version: 1\n"
    "prefixes:\n"
    '  ex: "https://example.org/x#"\n'
    '  exr: "https://example.org/r/"\n'
    "dialects:\n"
    "  data.csv:\n"
    "    encoding: {encoding}\n"
    "maps:\n"
    "  - name: row\n"
    "    source: data.csv\n"
    "    subject:\n"
    '      template: "exr:row/{{SID}}"\n'
    "      classes: [ex:Row]\n"
    "    properties:\n"
    "      - predicate: ex:composition\n"
    "        column: composition\n"
    "```\n"
) + _CLEAN_MIE

_BOM_CSV = b"\xef\xbb\xbfSID,composition\n1,Bi2Te3\n2,PbTe\n"


def _trap_ids(issues) -> set[str]:
    return {i.subject for i in issues if i.category == "trap"}


def test_a_bom_file_pinned_to_plain_utf8_passes_every_gate(tmp_path: Path) -> None:
    """設計が ``encoding: utf-8`` と書いた BOM つきファイル。読む段が BOM を落とすので、
    列 ``SID`` は見つかり（取り込みの入口）、T2 も落ちない。直す前はどちらも落ちていた。"""
    (tmp_path / "data.csv").write_bytes(_BOM_CSV)
    _ir, issues = _verdict(_BOM_SPEC_MD.format(encoding="utf-8"), tmp_path)
    assert "T2" not in _trap_ids(issues)
    assert not any("is not in data.csv" in i.message for i in issues), issues


def test_t2_stops_the_loop_when_a_bom_would_reach_a_column_name(
    tmp_path: Path, monkeypatch
) -> None:
    """わざと落とす: 読む段の BOM 落としを止めると、自動修正の判定に T2 が出る
    （＝今の道は元データを T2 に渡している。渡していなければ skip で素通りする）。"""
    from asterism_step0 import dialect

    monkeypatch.setattr(dialect, "_skip_bom", lambda fh: None)
    (tmp_path / "data.csv").write_bytes(_BOM_CSV)
    _ir, issues = _verdict(_BOM_SPEC_MD.format(encoding="utf-8"), tmp_path)
    t2 = [i for i in issues if i.category == "trap" and i.subject == "T2"]
    assert len(t2) == 1, issues
    assert "utf-8-sig" in t2[0].message  # 直し方が一緒に渡る


def test_t2_stops_the_loop_on_a_utf8_bom_file_read_as_latin1(tmp_path: Path) -> None:
    """読む段が救えない形（BOM の 3 バイトがふつうの文字として読めてしまう文字コード）は、
    今の道で実際に止まる。"""
    (tmp_path / "data.csv").write_bytes(_BOM_CSV)
    _ir, issues = _verdict(_BOM_SPEC_MD.format(encoding="latin-1"), tmp_path)
    assert "T2" in _trap_ids(issues), issues
