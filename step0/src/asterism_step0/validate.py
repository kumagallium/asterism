"""Schema validator for asterism (trap checks T1-T10 — six of them live).

Validates a schema bundle (Mermaid diagram doc + MIE YAML + §9 mapping spec +
compiled RML + the source files the spec names) the way ``/api/materialize``
and the design self-correction loop do.

The trap ids are NAMES, not a count. They are keyed by the UI copy, the
auto-repair routing and the ADRs, so a retired trap leaves a gap instead of
renumbering the rest. Retired on 2026-11-30 (ADR ``trap-checks-tidy.md``):

* **T1 ID uniqueness** — judged every key collision a failure. Entities minted
  from a repeating column (one node per distinct value) and file-scoped cards
  collide BY DESIGN, so a count cannot tell the accident from the intent. The
  skeleton gate's evidence (:mod:`asterism_step0.skeleton_annotate`) already
  reads the same uniqueness — through the pinned dialect, with non-ASCII column
  names — and shows a person which rows merge. One mechanism, not two.
* **T3 bnode-free** — only ever inspected a TBox Turtle file, and no stage of
  the pipeline produces one. ABox subjects come from a §9 template or constant,
  which is an IRI by construction.
* **T6 fake sample_rdf_entries** — matched ``sdr:`` IRIs only (one dataset's
  prefix), so it could not fail on any other design.
* **T8 hallucination test** — a never-implemented slot that always skipped.

The live traps and how this module checks each:

* **T2 BOM** — open every source the §9 spec names through the SAME dialect
  reader the ingest uses, with the dialect §9 pins, and fail if a byte-order
  mark is inside a column name. The reader itself drops a leading BOM; this is
  the last line of defence behind it.
* **T4 MIE keywords / categories** — YAML parse the MIE; require
  ``schema_info.keywords`` and ``schema_info.categories`` lists with ≥ 5
  entries each, and a configurable Japanese/synonym subset. On failure the
  trap emits a paste-ready ``schema_info`` fix recipe whose keyword candidates
  are derived deterministically from the design itself (title words, Mermaid
  class names, §9 mapping-spec map/class/column names, RML class/reference
  names, CSV stems/headers) — domain-independent by construction.
* **T5 Mermaid classDiagram syntax** — parse Mermaid blocks in the diagram doc.
  A colon in a relation label is a blocking ``fail`` (GitHub / mermaid.js both
  choke). A best-effort ``classDiagram`` lint (diagram header, class-name
  charset, relation-arrow shape, colon/paren danger) reports the AI-generated
  breakage that renders as a "bomb icon" in the UI as a non-blocking ``warn``
  (dogfood 2026-07-08).
* **T7 Why / Alternatives / Trade-offs** — YAML parse
  ``architectural_notes`` and check that every "decision-like" bullet has
  ``Why`` / ``Alternatives`` / ``Trade-offs`` keywords (heuristic; not
  enforced if the section is missing).
* **T9 RML closed set** (``docs/architecture/step0-rml-emission.md`` §5.2) —
  the declarative RML mapping references only vetted Tier 0 functions.
* **T10 MIE query examples** — every §7 ``sparql_query_examples`` entry must
  parse with the SAME engine the store runs (pyoxigraph), and — when the
  materialized draft Turtle is supplied (``--draft-ttl``) — must return rows
  against it. Nothing else checks the example QUERIES an agent imitates at
  runtime (the 2026-06-01 stale-ZT-example incident: a drifted example led an
  agent to fabricate an answer). On failure the recipe replaces the query with
  a broad probe over a predicate the draft provably contains.

Return shape: :class:`ValidationReport`. The CLI ``asterism-validate`` returns
exit code 0 if no trap fails, else 1 — suitable for CI.
"""
from __future__ import annotations

import contextlib
import csv
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from asterism_step0.dialect import SourceDialect, iter_rows
from asterism_step0.inspect import _stream_rows
from asterism_step0.mapping_ir import _is_tabular_source

# ----------------------------------------------------------------------------
# Report dataclasses
# ----------------------------------------------------------------------------


@dataclass
class TrapResult:
    """One trap check's outcome."""

    trap_id: str  # "T2", "T4", … — a name, not an index (see the module docstring)
    name: str
    status: str  # "pass" | "fail" | "warn" | "skip"
    detail: str  # human-readable explanation
    evidence: list[str] = field(default_factory=list)  # supporting paths/quotes
    fix: str = ""
    """Deterministic repair recipe, set by the check itself on an actionable
    fail/warn (empty on pass/skip). Says WHERE (design section + YAML path),
    WHAT SHAPE, and — where derivable from the design — a paste-ready example.
    Written for the one-click "ask AI to fix" flow: the 2026-07-14 live T4
    incident showed a symptom-only detail loops weak models forever."""

    @property
    def passed(self) -> bool:
        return self.status == "pass"

    @property
    def blocking(self) -> bool:
        """Failures are blocking for CI; warns and skips are not."""
        return self.status == "fail"


@dataclass
class ValidationReport:
    """Result of validating one schema bundle."""

    results: list[TrapResult]
    bundle_paths: dict[str, str]  # which files were validated

    @property
    def all_passed(self) -> bool:
        return all(r.status in {"pass", "skip", "warn"} for r in self.results)

    @property
    def blocking_failures(self) -> list[TrapResult]:
        return [r for r in self.results if r.blocking]

    def exit_code(self) -> int:
        return 0 if self.all_passed else 1


# ----------------------------------------------------------------------------
# Schema bundle
# ----------------------------------------------------------------------------


@dataclass
class SchemaBundle:
    """The set of files validated together.

    Any field may be None — validators skip traps whose required input is missing.
    Typical layout matches Phase 1 starrydata:
    """

    diagram_md: Path | None = None  # docs/ontology/diagram.md
    mie_yaml: Path | None = None  # data/togomcp/mie/{name}.yaml
    rml_ttl: Path | None = None  # {name}-mapping.rml.ttl (declarative substrate, T9)
    mapping_ir_yaml: Path | None = None  # {name}-mapping.yaml (§9 spec; feeds T4's fix)
    draft_ttl: Path | None = None  # materialized draft Turtle (T10 executes §7 queries)
    source_csvs: list[Path] = field(default_factory=list)


# ----------------------------------------------------------------------------
# Source files the design reads
# ----------------------------------------------------------------------------


def spec_source_files(mapping_ir_yaml: Path | None, source_dir: Path | None) -> list[Path]:
    """The files in ``source_dir`` that the §9 mapping spec names as a ``source:``.

    This is what a caller passes as :attr:`SchemaBundle.source_csvs` on the
    ingest path. Only files the design itself declares are returned — a source
    directory also holds what the design does NOT read as a table (the JSON
    behind a tabularized ``<stem>.csv``, a workbook, a PDF), and feeding those to
    a text reader produces garbage column names rather than evidence. For the
    same reason a declared source that is not tabular (``.json`` / ``.xml``) is
    left out. A missing
    spec, an unreadable spec, or a missing directory is simply ``[]``: the traps
    that need sources then report ``skip``, exactly as before.
    """
    if mapping_ir_yaml is None or source_dir is None:
        return []
    import yaml  # lazy

    try:
        doc = yaml.safe_load(Path(mapping_ir_yaml).read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(doc, Mapping) or not isinstance(doc.get("maps"), list):
        return []
    out: list[Path] = []
    for m in doc["maps"]:
        name = m.get("source") if isinstance(m, Mapping) else None
        # A bare filename only — a declared source never reaches outside the
        # dataset's own directory (the ingest gate rejects that separately).
        if not isinstance(name, str) or not name or Path(name).name != name:
            continue
        # Tabular text only: a source the design reads as JSON/XML is not a
        # table, and reading it as one yields garbage "column names".
        if not _is_tabular_source(name):
            continue
        path = Path(source_dir) / name
        if path.is_file() and path not in out:
            out.append(path)
    return out


def _source_columns(csvs: list[Path]) -> list[str]:
    """Union of header column names across the source CSVs (first-seen order).

    Best-effort: this only feeds T4's keyword candidates, so a file that does
    not read as UTF-8 CSV (a cp932 export, an instrument file with a preamble)
    contributes nothing instead of failing the whole validation.
    """
    cols: list[str] = []
    for path in csvs:
        try:
            first = next(iter(_stream_rows(path)), None)
        except (OSError, UnicodeError, csv.Error):
            continue
        if first:
            for c in first:
                if c is not None and c not in cols:
                    cols.append(c)
    return cols


# ----------------------------------------------------------------------------
# Trap T2: BOM handling
# ----------------------------------------------------------------------------


_BOM_CHAR = "\ufeff"

# Fix recipe (T2): where (§9 dialects) + the exact key to set. There is only one
# reader on the ingest path — the dialect reader, opening each source with the
# encoding §9 pins — so there is only one place to fix.
_T2_FIX_DIALECT = (
    "In §9 (mapping spec) `dialects:`, set `encoding: utf-8-sig` for the source(s) listed "
    "in evidence (or remove the `encoding:` line — utf-8-sig is the default). A byte-order "
    "mark must never become part of a column name. If the mark sits INSIDE the header row "
    "rather than at the start of the file (two files pasted together), no encoding removes "
    "it — say so instead of editing §9: the source file itself has to be cleaned."
)


def _declarative_mapping(bundle: SchemaBundle) -> bool:
    """True when this design ingests through the compiled §9 mapping spec."""
    return bundle.mapping_ir_yaml is not None and bundle.mapping_ir_yaml.exists()


def _spec_dialects(bundle: SchemaBundle) -> dict[str, SourceDialect]:
    """Per-source read dialect declared in §9 (default dialect when unstated).

    Parsed with the IR parser's own ``dialects:`` reading, so "the spec says
    nothing" means "the ingest reads with the default dialect" (utf-8-sig), not
    "unknown" — and a malformed field falls back the same way the parser does.
    Lenient on purpose: a spec that does not compile is the compiler's finding
    (T9 / the mapping-spec issues), not a reason for this check to go blind.
    """
    if bundle.mapping_ir_yaml is None:
        return {}
    import yaml  # lazy

    from asterism_step0.mapping_ir import _parse_dialects

    try:
        doc = yaml.safe_load(bundle.mapping_ir_yaml.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(doc, Mapping):
        return {}
    out: dict[str, SourceDialect] = dict(_parse_dialects(doc.get("dialects"), (), []))
    if isinstance(doc.get("maps"), list):
        for m in doc["maps"]:
            if isinstance(m, Mapping) and isinstance(m.get("source"), str):
                out.setdefault(m["source"], SourceDialect())
    return out


def _utf8_bom_file(path: Path) -> bool:
    with contextlib.suppress(OSError), path.open("rb") as fh:
        return fh.read(3) == b"\xef\xbb\xbf"
    return False


def _is_utf8_codec(name: str) -> bool:
    import codecs

    try:
        return codecs.lookup(name).name in {"utf-8", "utf-8-sig"}
    except LookupError:
        return False


def _check_t2_bom(bundle: SchemaBundle) -> TrapResult:
    """Does a byte-order mark end up inside a column name?

    Answered by READING: each source the §9 spec names is opened through the
    SAME dialect reader the design and the ingest use, with the dialect §9 pins,
    and the header row it yields is inspected. The reader itself drops a leading
    BOM whatever encoding was pinned (``dialect.iter_rows``), so this is the
    last line of defence behind that — it fails only if a BOM really reaches a
    column name, by whatever route, and never on a declaration that merely
    looks risky. The one shape the reader cannot rescue is also caught here: a
    UTF-8 file with a BOM that §9 reads with a non-UTF-8 codec which happens to
    decode it (latin-1, gbk — the mark turns into ordinary characters). A codec
    that cannot decode the mark at all (cp932) is not a leak: the ingest refuses
    it and re-reads with an encoding that works.
    """
    if not _declarative_mapping(bundle):
        return TrapResult(
            "T2", "BOM", "skip", "Need the §9 mapping spec to know how sources are read."
        )
    if not bundle.source_csvs:
        return TrapResult("T2", "BOM", "skip", "Need source files to check.")

    evidence: list[str] = []
    leaks: list[str] = []
    dialects = _spec_dialects(bundle)
    checked = 0
    for csv_path in bundle.source_csvs:
        dialect = dialects.get(csv_path.name)
        if dialect is None:
            continue
        foreign = _utf8_bom_file(csv_path) and not _is_utf8_codec(dialect.encoding)
        try:
            header = next(iter(iter_rows(csv_path, dialect)), [])
        except (OSError, UnicodeError, csv.Error) as exc:
            # Unreadable with the pinned dialect is a different defect (wrong
            # encoding), not a BOM leak: the ingest refuses the pinned codec and
            # re-reads with one that decodes (``substrate.normalize_dialect_sources``),
            # so no column name is ever built from this reading.
            evidence.append(
                f"{csv_path.name}: not readable as {dialect.encoding} ({exc}) — not checked"
            )
            continue
        checked += 1
        tainted = [c for c in header if _BOM_CHAR in c]
        if foreign:
            # The file announces itself as UTF-8, §9 pins another codec, and that
            # codec DID decode it: the three BOM bytes became ordinary characters
            # glued onto the first column name. There is no U+FEFF to drop, so
            # the reader cannot rescue this one.
            first = repr(header[0]) if header else "(no header)"
            leaks.append(
                f"{csv_path.name}: the file starts with a UTF-8 byte-order mark but §9 "
                f"reads it as {dialect.encoding} — the mark's bytes became part of the "
                f"first column name {first}"
            )
        elif tainted:
            shown = ", ".join(repr(c) for c in tainted[:3])
            leaks.append(
                f"{csv_path.name}: read as {dialect.encoding}, the header carries a "
                f"byte-order mark inside column name(s) {shown}"
            )
        else:
            evidence.append(f"{csv_path.name}: read as {dialect.encoding}; no BOM in the header ✓")

    if leaks:
        return TrapResult(
            "T2",
            "BOM (header as the ingest reads it)",
            "fail",
            "A source's byte-order mark ends up inside a column name.",
            evidence=leaks + evidence,
            fix=_T2_FIX_DIALECT,
        )
    if not checked:
        return TrapResult(
            "T2",
            "BOM",
            "skip",
            "No readable source in the bundle is named by the §9 mapping spec.",
            evidence=evidence,
        )
    return TrapResult(
        "T2",
        "BOM (header as the ingest reads it)",
        "pass",
        "No source's header carries a byte-order mark.",
        evidence=evidence,
    )


# ----------------------------------------------------------------------------
# Trap T4: MIE keywords / categories
# ----------------------------------------------------------------------------


_MIN_KEYWORDS = 5
_MIN_CATEGORIES = 1

# Fix recipe (broken §7 YAML — shared by T4/T7/T10 via _mie_broken).
_MIE_BROKEN_FIX = (
    "Re-emit the WHOLE §7 (MIE YAML extras) block as valid YAML — the file must parse "
    "before any content check can run. Common causes: an unterminated quoted string, a "
    "bare `:` or `#` inside an unquoted value (quote the value), inconsistent "
    "indentation, tab characters."
)


def _load_mie_yaml(bundle: SchemaBundle) -> tuple[object, str | None]:
    """Parse the MIE YAML for a trap check: ``(data, parse_error)``.

    An LLM-drafted MIE can be broken YAML (observed live: an unparseable
    ``sparql_query_examples`` list item 500'd materialize from inside
    ``validate_schema``). Broken YAML is a validation FINDING the checks must
    report — never an exception that crashes the endpoint — so the reviewer
    gets a trap result they can bounce back to the AI, like every other issue.
    """
    import yaml  # lazy

    try:
        return yaml.safe_load(bundle.mie_yaml.read_text(encoding="utf-8")), None
    except Exception as exc:  # YAMLError, OSError, decode errors — all findings
        return None, " ".join(str(exc).split())[:240]


def _mie_broken(trap_id: str, name: str, bundle: SchemaBundle, err: str) -> TrapResult:
    return TrapResult(
        trap_id,
        name,
        "fail",
        f"{bundle.mie_yaml.name} is not parseable YAML — fix §7 (MIE YAML) first: {err}",
        fix=_MIE_BROKEN_FIX,
    )


# --- T4 fix-recipe derivation -------------------------------------------------
#
# The recipe's keyword candidates come from the DESIGN ITSELF (title words,
# Mermaid class names, §9 mapping-spec map/class/column names, RML class /
# reference local names, CSV stems/headers) — deterministic and domain-
# independent by construction: no hardcoded vocabulary of any field. When the
# design yields ≥ 5 terms the emitted YAML block alone satisfies T4 (tested by
# parsing the recipe); when it yields fewer, the recipe states exactly how many
# terms the author must add — it never invents domain words to pad the list.

_T4_MAX_KEYWORDS = 8  # keep the paste block a curated shortlist, not a dump
_T4_TERM = re.compile(r"[^\W\d_][\w-]*")  # a word that starts with a letter
_MERMAID_CLASS_DECL = re.compile(r"^\s*class\s+([A-Za-z_][A-Za-z0-9_]*)", re.MULTILINE)
_RML_CLASS = re.compile(r"\brr:class\s+<?([^\s;.\]>]+)>?")
_RML_REFERENCE = re.compile(r'\brml:reference\s+"([^"]+)"')
# Line-shape fallbacks for a §9 spec that does not even parse as YAML (that
# broken state is exactly when the recipe is needed most).
_IR_SCALAR_LINE = re.compile(
    r"^\s*-?\s*(name|source|column|predicate):\s*\"?([^\"\n]+?)\"?\s*$", re.MULTILINE
)
_IR_FLOW_LIST = re.compile(r"^\s*(?:classes|columns):\s*\[([^\]]*)\]", re.MULTILINE)


def _local_name(term: str) -> str:
    """CURIE/IRI → local name (``xr:Card`` → ``Card``; plain names pass through)."""
    return re.split(r"[:#/]", term.strip())[-1]


def _terms_from_mapping_ir(text: str) -> list[str]:
    """Keyword-candidate terms from a §9 mapping-spec text: map names, source
    stems, subject-class local names, property columns, predicate local names.
    Tolerant of broken YAML (regex fallback) — never raises."""
    import yaml  # lazy

    try:
        doc = yaml.safe_load(text)
    except Exception:
        doc = None
    terms: list[str] = []
    if isinstance(doc, Mapping) and isinstance(doc.get("maps"), list):
        for m in doc["maps"]:
            if not isinstance(m, Mapping):
                continue
            if isinstance(m.get("name"), str):
                terms.append(m["name"])
            if isinstance(m.get("source"), str):
                terms.append(Path(m["source"]).stem)
            subject = m.get("subject")
            if isinstance(subject, Mapping) and isinstance(subject.get("classes"), list):
                terms += [_local_name(c) for c in subject["classes"] if isinstance(c, str)]
            if isinstance(m.get("properties"), list):
                for p in m["properties"]:
                    if not isinstance(p, Mapping):
                        continue
                    if isinstance(p.get("predicate"), str):
                        terms.append(_local_name(p["predicate"]))
                    if isinstance(p.get("column"), str):
                        terms.append(p["column"])
                    if isinstance(p.get("columns"), list):
                        terms += [c for c in p["columns"] if isinstance(c, str)]
        return terms
    for key, val in _IR_SCALAR_LINE.findall(text):
        if key == "source":
            terms.append(Path(val).stem)
        elif key == "predicate":
            terms.append(_local_name(val))
        else:
            terms.append(val)
    for body in _IR_FLOW_LIST.findall(text):
        terms += [_local_name(v.strip().strip("\"'")) for v in body.split(",") if v.strip()]
    return terms


def _t4_candidate_terms(bundle: SchemaBundle, schema_info: Mapping) -> list[str]:
    """All derivable keyword candidates, in source-priority order (title words
    first, CSV header columns last). File problems are silently skipped — the
    recipe generator must never crash a trap check."""
    terms: list[str] = []
    title = schema_info.get("title") if isinstance(schema_info, Mapping) else None
    if isinstance(title, str):
        terms += _T4_TERM.findall(title)
    if bundle.diagram_md:
        with contextlib.suppress(OSError):
            text = bundle.diagram_md.read_text(encoding="utf-8")
            terms += _MERMAID_CLASS_DECL.findall(text)
    if bundle.mapping_ir_yaml:
        with contextlib.suppress(OSError):
            terms += _terms_from_mapping_ir(bundle.mapping_ir_yaml.read_text(encoding="utf-8"))
    if bundle.rml_ttl:
        with contextlib.suppress(OSError):
            rml_text = bundle.rml_ttl.read_text(encoding="utf-8")
            terms += [_local_name(c) for c in _RML_CLASS.findall(rml_text)]
            terms += _RML_REFERENCE.findall(rml_text)
    terms += [p.stem for p in bundle.source_csvs]
    with contextlib.suppress(Exception):  # unreadable/odd CSVs must not break the recipe
        terms += _source_columns(bundle.source_csvs)
    return terms


def repair_schema_info(
    schema_info: object,
    candidate_terms: Sequence[str],
    *,
    min_keywords: int = _MIN_KEYWORDS,
    title_fallback: str = "dataset",
) -> dict:
    """The T4-complete ``schema_info``, built from an existing one + candidates.

    Pure and deterministic — the SAME repair the paste-ready recipe shows a
    human is what the deterministic stamp writes (``materialize``) and what the
    §7 synthesizer starts from (:mod:`asterism_step0.doc_synth`). One function
    so those three can never drift apart.

    Every existing field survives verbatim (a repair must be lossless), the
    author's keywords keep their order and are only appended to, and
    ``categories`` falls back to the generic placeholder ``dataset`` — a
    placeholder is allowed here, an invented domain word never is.
    """
    info: dict = dict(schema_info) if isinstance(schema_info, Mapping) else {}
    existing_keywords = list(info["keywords"]) if isinstance(info.get("keywords"), list) else []
    categories = list(info["categories"]) if isinstance(info.get("categories"), list) else []
    keywords = list(existing_keywords)  # the author's entries survive verbatim
    seen = {str(k).strip().lower() for k in keywords}

    if len(keywords) < min_keywords:
        for term in candidate_terms:
            if len(keywords) >= _T4_MAX_KEYWORDS:
                break
            t = str(term).strip().strip("_-")
            if len(t) < 2 or not any(ch.isalpha() for ch in t) or t.lower() in seen:
                continue
            seen.add(t.lower())
            keywords.append(t)

    title = info.get("title")
    if not (isinstance(title, str) and title.strip()):
        title = title_fallback or "dataset"
    info["title"] = title
    info["keywords"] = keywords
    info["categories"] = categories if categories else ["dataset"]
    return info


def _t4_fix_recipe(bundle: SchemaBundle, schema_info: object, *, min_keywords: int) -> str:
    """Build the paste-ready §7 ``schema_info`` repair recipe.

    The emitted YAML preserves every existing ``schema_info`` field (a paste
    must be lossless), keeps the author's keywords verbatim, then appends
    derived candidates up to the cap. ``categories`` falls back to the generic
    placeholder ``dataset`` (a placeholder is allowed; invented domain terms
    are not).
    """
    import yaml  # lazy

    existing = schema_info if isinstance(schema_info, Mapping) else {}
    existing_keywords = (
        list(existing["keywords"]) if isinstance(existing.get("keywords"), list) else []
    )
    stem = bundle.mie_yaml.stem if bundle.mie_yaml else "dataset"
    info = repair_schema_info(
        existing,
        _t4_candidate_terms(bundle, existing),
        min_keywords=min_keywords,
        title_fallback=re.sub(r"[-._]mie$", "", stem, flags=re.IGNORECASE) or stem,
    )
    keywords = list(info["keywords"])

    block = yaml.safe_dump({"schema_info": info}, allow_unicode=True, sort_keys=False).rstrip()

    intro = (
        "Replace the `schema_info` block in §7 (MIE YAML extras) with the YAML below; "
        "keep every other §7 key (sample_rdf_entries, sparql_query_examples, "
        f"anti_patterns, architectural_notes) unchanged. T4 requires at least "
        f"{min_keywords} entries in `schema_info.keywords` and at least "
        f"{_MIN_CATEGORIES} in `schema_info.categories`."
    )
    if len(keywords) > len(existing_keywords):
        intro += (
            " The appended keyword candidates are derived from this design's own title, "
            "class/map and column names — refine the wording freely, but keep the counts."
        )
    parts = [intro]
    shortfall = min_keywords - len(keywords)
    if shortfall > 0:
        parts.append(
            f"Only {len(keywords)} keyword(s) could be derived from the design itself — "
            f"after pasting, add {shortfall} more short term(s) describing this data to "
            "`schema_info.keywords` (words a searcher would type; do not leave the list "
            "under the threshold)."
        )
    parts.append(block)
    return "\n\n".join(parts)


def _check_t4_keywords(bundle: SchemaBundle, *, min_keywords: int = _MIN_KEYWORDS) -> TrapResult:
    if not bundle.mie_yaml:
        return TrapResult("T4", "MIE keywords / categories", "skip", "No MIE YAML.")

    data, err = _load_mie_yaml(bundle)
    if err:
        return _mie_broken("T4", "MIE keywords / categories", bundle, err)
    if not isinstance(data, dict):
        return TrapResult(
            "T4",
            "MIE keywords / categories",
            "fail",
            f"{bundle.mie_yaml.name} did not parse as a YAML mapping.",
            fix=(
                "The §7 (MIE YAML extras) block must be a YAML MAPPING (top-level "
                "`key: value` sections such as `schema_info`, `sample_rdf_entries`, "
                "`anti_patterns`), not a list or plain text. Rebuild it starting from "
                "the block below, then re-add the other sections.\n\n"
                + _t4_fix_recipe(bundle, {}, min_keywords=min_keywords)
            ),
        )
    schema_info = data.get("schema_info") or {}
    keywords = schema_info.get("keywords") or []
    categories = schema_info.get("categories") or []

    issues: list[str] = []
    if len(keywords) < min_keywords:
        issues.append(f"keywords has {len(keywords)} entries, need ≥ {min_keywords}")
    if len(categories) < _MIN_CATEGORIES:
        issues.append(f"categories has {len(categories)} entries, need ≥ {_MIN_CATEGORIES}")

    evidence = [
        f"keywords: {len(keywords)} entries (first 5: {keywords[:5]})",
        f"categories: {len(categories)} entries ({categories[:5]})",
    ]
    if issues:
        return TrapResult(
            "T4",
            "MIE keywords / categories",
            "fail",
            "; ".join(issues) + " — AI discovery via find_databases will miss this dataset.",
            evidence=evidence,
            fix=_t4_fix_recipe(bundle, schema_info, min_keywords=min_keywords),
        )
    return TrapResult(
        "T4",
        "MIE keywords / categories",
        "pass",
        f"keywords ≥ {min_keywords} ✓, categories ≥ {_MIN_CATEGORIES} ✓.",
        evidence=evidence,
    )


# ----------------------------------------------------------------------------
# Trap T5: Mermaid classDiagram syntax
# ----------------------------------------------------------------------------
#
# Two layers, two severities:
#   * colon-in-relation-label → FAIL. GitHub and mermaid.js both choke on it;
#     this is the original, high-confidence check.
#   * best-effort classDiagram lint → WARN. Line-head keywords, class-name
#     charset, relation-arrow shape, and colon/paren danger. A regex lint can
#     never be a full Mermaid parser, so its findings never *block* CI — they
#     surface in the report so the reviewer / AI can fix a diagram that would
#     otherwise render as a broken "bomb icon" in the UI (dogfood 2026-07-08,
#     production dataset-9422ba7c). Ingest / promote are unaffected; the damage
#     is purely visual, hence warn.


# Capture the body of any ```mermaid ... ``` fenced block.
_MERMAID_BLOCK = re.compile(r"```mermaid\s*\n(.*?)\n```", re.DOTALL)

# Mermaid relation arrow patterns (classDiagram): A --> B, A ..> B, A o-- B, etc.
# We only care about labels AFTER the colon delimiter, e.g. `A --> B : has`.
_MERMAID_RELATION = re.compile(
    r"^\s*[A-Za-z_][A-Za-z0-9_]*\s*"
    r'(?:"[^"]*"\s*)?'  # optional cardinality `"1"`
    r"(?:-->|\.\.>|<--|<\.\.|--|o--|--o|\*--|--\*|<\|--|--\|>)"
    r'\s*(?:"[^"]*"\s*)?'  # optional cardinality on the other end
    r"[A-Za-z_][A-Za-z0-9_]*"
    r"\s*:\s*(.+)$",
    re.MULTILINE,
)

# Valid classDiagram relation arrows (Mermaid 11), matched as whole tokens.
# https://mermaid.js.org/syntax/classDiagram.html
_CLASS_ARROWS = frozenset(
    {
        "<|--", "--|>", "<|..", "..|>",  # inheritance / realization
        "*--", "--*", "o--", "--o",       # composition / aggregation
        "<--", "-->", "--",               # association / link (solid)
        "<..", "..>", "..",               # dependency / link (dashed)
    }
)

# A safe bare classDiagram identifier: letter/underscore start, then
# letters/digits/underscore, with an optional generic suffix `~...~` (List~int~).
_CLASS_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:~[^~]+~)?$")

# A relation line: LEFT [card] ARROW [card] RIGHT [: label]. The arrow group is
# any run of relation punctuation (2+ chars) so we can flag *invalid* arrows
# (`->`, `==>`, `=>`), not merely recognise the valid ones.
_REL_LINE_RE = re.compile(
    r"^(?P<left>\S+)\s+"
    r'(?:"[^"]*"\s+)?'  # optional cardinality on the left, e.g. "1"
    r"(?P<arrow>[-.<>|*o=~]{2,})"
    r'\s*(?:"[^"]*"\s+)?'  # optional cardinality on the right, e.g. "*"
    r"(?P<right>[^\s:]+)"
    r"\s*(?::\s*(?P<label>.*))?$"
)

# Non-classDiagram diagram headers we recognise — a ```mermaid block that opens
# with one of these is a different grammar, so the classDiagram lint stays quiet.
_KNOWN_DIAGRAM_HEADERS = (
    "flowchart", "graph", "sequenceDiagram", "stateDiagram", "erDiagram",
    "journey", "gantt", "pie", "mindmap", "timeline", "gitGraph",
    "quadrantChart", "requirementDiagram", "C4Context", "block-beta", "xychart",
)


def _lint_class_name(token: str) -> str | None:
    """Return an issue string if ``token`` is an unsafe classDiagram class name.

    Strips an optional bracketed/quoted display label (``Foo["Long name"]``), a
    ``:::cssClass`` style suffix, and a trailing block-opening ``{`` before
    validating the bare identifier — those parts may legally hold other chars.
    """
    bare = token.strip()
    # Order matters: a class-opening line is `class Id["label"] {` — the
    # brace trails the bracket, so it must come off FIRST or the `\[.*\]$`
    # anchor never matches (real incident: this used to run brace-strip
    # last, so `class ____["試料"] {` never had its bracket recognised and
    # the T5 lint flagged the whole `____["試料"]` token as invalid).
    bare = bare.rstrip("{").strip()  # drop a trailing block-opening brace
    bare = re.sub(r"\[.*\]$", "", bare).strip()  # drop ["display label"]
    bare = re.sub(r":::\w+$", "", bare).strip()  # drop :::cssStyle
    if not bare:
        return None
    if not _CLASS_NAME_RE.match(bare):
        return (
            f"class name {bare!r} has characters Mermaid rejects "
            "(allowed: letters, digits, underscore)"
        )
    return None


def _lint_classdiagram(block: str) -> list[str]:
    """Best-effort deterministic lint of one Mermaid ``classDiagram`` block.

    NOT a parser — it recognises the common valid line shapes and flags the
    AI-generated mistakes that make Mermaid 11 render a broken "bomb icon":
    a missing/foreign diagram header, illegal class-name characters, malformed
    relation arrows, and colon/paren danger inside members and labels. Returns
    human-readable issue strings (empty when the block looks clean).
    """
    issues: list[str] = []
    lines = block.splitlines()

    # The diagram header must be the first meaningful line.
    header = next(
        (ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("%%")),
        None,
    )
    if header is None:
        return ["mermaid block is empty"]
    if not re.match(r"^classDiagram(-v2)?\b", header):
        # A foreign header is fine (other diagram type); a header that matches
        # nothing known is genuinely broken.
        if not any(header.startswith(k) for k in _KNOWN_DIAGRAM_HEADERS):
            issues.append(
                f"first line {header!r} is not a valid diagram header "
                "(expected 'classDiagram')"
            )
        return issues

    in_members = False  # inside a `class X { ... }` member block
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("%%"):
            continue

        if in_members:
            if line.startswith("}"):
                in_members = False
                continue
            # Member line. A colon here breaks GitHub/mermaid property rendering
            # (ttl2mermaid deliberately emits `+x xsd_string`, never `+x: t`).
            if ":" in line:
                issues.append(
                    f"member {line!r} contains ':' — Mermaid property lines are "
                    "space-separated (`+name type`), not `+name: type`"
                )
            continue

        # Structural lines that are always fine.
        if re.match(r"^classDiagram(-v2)?\b", line):
            continue
        if re.match(r"^direction\s+(TB|BT|LR|RL)\b", line):
            continue
        if re.match(r"^direction\b", line):
            issues.append(f"invalid direction {line!r} (use TB, BT, LR or RL)")
            continue
        if line in ("{", "}"):
            continue
        if re.match(
            r"^(note\b|<<|click\b|link\b|style\b|cssClass\b|callback\b|namespace\b)",
            line,
        ):
            continue

        # class declaration (optionally opening a `{` member block).
        m = re.match(r"^class\s+(?P<rest>.+)$", line)
        if m:
            issue = _lint_class_name(m.group("rest").strip())
            if issue:
                issues.append(issue)
            if line.rstrip().endswith("{"):
                in_members = True
            continue

        # relation line?
        rel = _REL_LINE_RE.match(line)
        if rel:
            arrow = rel.group("arrow")
            if arrow not in _CLASS_ARROWS:
                issues.append(
                    f"relation {line!r} uses arrow {arrow!r}, not a valid "
                    "classDiagram arrow (e.g. -->, --|>, o--, ..>)"
                )
            for endpoint in (rel.group("left"), rel.group("right")):
                ep_issue = _lint_class_name(endpoint)
                if ep_issue:
                    issues.append(f"relation endpoint: {ep_issue}")
            label = (rel.group("label") or "").strip()
            # Colon-in-label is the FAIL check's job; here flag unquoted brackets.
            if any(c in label for c in "()[]{}") and '"' not in label:
                issues.append(
                    f"relation label {label!r} has unquoted brackets/parens — "
                    "wrap the label in double quotes"
                )
            continue

        # member shorthand: `ClassName : +member` (the colon is legal here).
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*:\s*.+$", line):
            continue

        # Nothing matched — a structural line Mermaid likely cannot parse.
        issues.append(f"unrecognized classDiagram line: {line!r}")

    opens, closes = block.count("{"), block.count("}")
    if opens != closes:
        issues.append(f"unbalanced braces: {opens} '{{' vs {closes} '}}'")
    return issues


# Fix recipes (T5): the section is §1 (class diagram); the evidence lists the
# exact offending labels/lines, so the recipes reference it.
_T5_FIX_COLON = (
    "In §1 (class diagram), rewrite each relation label listed in evidence WITHOUT the "
    "colon — Mermaid reserves `:` as the label delimiter, so use the plain local name "
    "(`Paper --> Sample : author`, never `Paper --> Sample : schema:author`; prefix→IRI "
    "mapping belongs in §2)."
)
_T5_FIX_LINT = (
    "In §1 (class diagram), fix each lint finding listed in evidence: class names may "
    "use only letters/digits/underscore; relation arrows must be valid classDiagram "
    "arrows (e.g. `-->`, `--|>`, `o--`, `..>`); member lines are space-separated "
    "(`+name type`, no colon); double-quote any label containing brackets/parens."
)
_T5_FIX_NO_BLOCK = (
    "Add a fenced ```mermaid code block containing a `classDiagram` to §1 (class "
    "diagram): declare each entity class (`class Name`) and the relations between them "
    "(`Child --> Parent : linkName`)."
)


def _check_t5_mermaid_escape(bundle: SchemaBundle) -> TrapResult:
    name = "Mermaid classDiagram syntax"
    if not bundle.diagram_md:
        return TrapResult("T5", name, "skip", "No diagram doc.")

    text = bundle.diagram_md.read_text(encoding="utf-8")
    blocks = _MERMAID_BLOCK.findall(text)
    if not blocks:
        return TrapResult(
            "T5",
            name,
            "warn",
            f"{bundle.diagram_md.name} has no ```mermaid fenced blocks.",
            fix=_T5_FIX_NO_BLOCK,
        )

    bad_labels: list[str] = []  # colon-in-relation-label → FAIL
    lint_issues: list[str] = []  # best-effort classDiagram lint → WARN
    label_count = 0
    for block in blocks:
        for label in _MERMAID_RELATION.findall(block):
            label_count += 1
            stripped = label.strip().strip('"')
            if ":" in stripped:
                bad_labels.append(stripped)
        lint_issues.extend(_lint_classdiagram(block))

    if bad_labels:
        return TrapResult(
            "T5",
            name,
            "fail",
            f"{len(bad_labels)} relation label(s) contain ':' — "
            "GitHub / mermaid.js renderer will fail.",
            evidence=[f"Bad label: {lbl!r}" for lbl in bad_labels]
            + [f"lint: {issue}" for issue in lint_issues],
            fix=_T5_FIX_COLON,
        )
    if lint_issues:
        return TrapResult(
            "T5",
            name,
            "warn",
            f"{len(lint_issues)} classDiagram lint issue(s) — the UI may render "
            "this diagram as a broken 'bomb icon' (ingest/promote unaffected).",
            evidence=lint_issues,
            fix=_T5_FIX_LINT,
        )
    return TrapResult(
        "T5",
        name,
        "pass",
        f"classDiagram lint clean; all {label_count} relation label(s) colon-free.",
    )


# ----------------------------------------------------------------------------
# Trap T7: Why / Alternatives / Trade-offs in architectural_notes
# ----------------------------------------------------------------------------


_WHY_KEYWORDS = ("why", "理由", "rationale")
_ALT_KEYWORDS = ("alternative", "alternative considered", "代替", "代案", "alt:")
_TRADEOFF_KEYWORDS = (
    "trade-off",
    "tradeoff",
    "limitation",
    "limit:",
    "cost:",
    "drawback",
    "代償",
    "限界",
)


def _t7_fix(missing: list[str]) -> str:
    """Recipe naming the exact missing rationale element(s) from the finding."""
    return (
        "In §7 (MIE YAML extras) `architectural_notes` (the summary of §5 Design "
        f"rationale), add the missing element(s): {', '.join(missing)}. For each major "
        "design decision write three lines — `Why:` (grounded in the source data), "
        "`Alternatives:` (what you considered and rejected), `Trade-offs:` (the cost of "
        "this choice and when to revisit it)."
    )


def _check_t7_rationale(bundle: SchemaBundle) -> TrapResult:
    if not bundle.mie_yaml:
        return TrapResult("T7", "Why / Alternatives / Trade-offs", "skip", "No MIE YAML.")

    data, err = _load_mie_yaml(bundle)
    if err:
        return _mie_broken("T7", "Why / Alternatives / Trade-offs", bundle, err)
    notes = data.get("architectural_notes") if isinstance(data, dict) else None
    if not notes:
        return TrapResult(
            "T7",
            "Why / Alternatives / Trade-offs",
            "warn",
            "architectural_notes is empty — future maintainers won't know 'why'.",
            fix=_t7_fix(["Why", "Alternatives", "Trade-offs"]),
        )

    text = notes.lower() if isinstance(notes, str) else str(notes).lower()
    has_why = any(k in text for k in _WHY_KEYWORDS)
    has_alt = any(k in text for k in _ALT_KEYWORDS)
    has_tradeoff = any(k in text for k in _TRADEOFF_KEYWORDS)

    sections = (("Why", has_why), ("Alternatives", has_alt), ("Trade-offs", has_tradeoff))
    missing = [name for name, present in sections if not present]
    if missing:
        return TrapResult(
            "T7",
            "Why / Alternatives / Trade-offs",
            "warn",
            f"architectural_notes lacks: {', '.join(missing)}.",
            evidence=[f"present: Why={has_why}, Alt={has_alt}, Trade-offs={has_tradeoff}"],
            fix=_t7_fix(missing),
        )
    return TrapResult(
        "T7",
        "Why / Alternatives / Trade-offs",
        "pass",
        "architectural_notes mentions Why + Alternatives + Trade-offs.",
    )


# ----------------------------------------------------------------------------
# Trap T9: RML closed-set (declarative substrate) — step0-rml-emission.md §5.2
# ----------------------------------------------------------------------------


# Fix recipes (T9): §9 may reference only the vetted Tier 0 closed set, and
# humans/AI never hand-write RML — the deterministic compiler owns that syntax.
_T9_FIX_CLOSED_SET = (
    "In §9 (mapping spec), `function:` / `transform:` may name ONLY vetted Tier 0 "
    "functions (the closed menu in the design instructions — bare names, no prefix). "
    "For each out-of-set function listed in evidence: pick the closest Tier 0 function, "
    "or drop the transform and map the column raw (`fallback: true` with the predicate "
    "renamed `...Raw`). Never invent or hand-write a function."
)
_T9_FIX_UNPARSEABLE = (
    "Do not hand-write RML/Turtle. Re-emit §9 as the YAML mapping spec "
    "(version/prefixes/maps) and let the deterministic compiler produce the RML."
)
_T9_FIX_FILE_MISSING = (
    "Re-run materialize so the §9 mapping spec is compiled to RML again, or point "
    "--rml at the compiled mapping file."
)


def _check_t9_rml_closed_set(
    bundle: SchemaBundle,
    *,
    allowed_fn_iris: set[str] | None = None,
) -> TrapResult:
    """The declarative RML must reference only vetted Tier 0 functions (no new code).

    Skips when no ``--rml`` is given, or when ``asterism`` (the canonical function
    registry) is not importable in this environment — enforcement is
    best-effort and never blocks merely because a dependency is absent.
    ``allowed_fn_iris`` may be injected (tests) instead of loading the registry.
    """
    name = "RML closed-set (Tier 0 only)"
    if bundle.rml_ttl is None:
        return TrapResult("T9", name, "skip", "No --rml provided.")
    if not bundle.rml_ttl.exists():
        return TrapResult(
            "T9",
            name,
            "fail",
            f"RML file not found: {bundle.rml_ttl}",
            fix=_T9_FIX_FILE_MISSING,
        )

    from .rml_check import load_registry_fn_iris, referenced_function_iris

    if allowed_fn_iris is None:
        try:
            allowed_fn_iris = load_registry_fn_iris()
        except ImportError:
            return TrapResult(
                "T9", name, "skip",
                "asterism (ingest) not importable — install it to enforce the closed set.",
            )

    rml_text = bundle.rml_ttl.read_text(encoding="utf-8")
    try:
        used = referenced_function_iris(rml_text)
    except ImportError:
        return TrapResult("T9", name, "skip", "rdflib not installed — cannot parse RML.")
    except Exception as exc:  # malformed Turtle
        return TrapResult(
            "T9",
            name,
            "fail",
            f"Could not parse RML Turtle: {exc}",
            fix=_T9_FIX_UNPARSEABLE,
        )

    violations = sorted(used - allowed_fn_iris)
    if violations:
        return TrapResult(
            "T9", name, "fail",
            f"{len(violations)} function IRI(s) outside the vetted Tier 0 set.",
            evidence=violations,
            fix=_T9_FIX_CLOSED_SET,
        )
    return TrapResult(
        "T9", name, "pass",
        f"All {len(used)} referenced function(s) are vetted Tier 0.",
    )


# ----------------------------------------------------------------------------
# Trap T10: MIE query examples must parse — and run against the draft, when given
# ----------------------------------------------------------------------------
#
# The 2026-06-01 ZT incident: an MIE example drifted from the data and an agent,
# imitating the stale example, fabricated an answer. Nothing checked the example
# QUERIES themselves. T10 closes that: every §7 ``sparql_query_examples`` entry
# must parse with the SAME engine
# the store runs (pyoxigraph — the query_tools lint precedent), and when the
# materialized draft Turtle is supplied it must return rows against it — the
# bundle is validated at design time, before anything is published.

_T10_QUERY_KEYS = ("query", "sparql")  # asterism MIEs use `query`; togomcp-style `sparql`
_T10_DATASET_IRI = re.compile(r"\b(?:FROM\s+(?:NAMED\s+)?|GRAPH\s+)<([^>]+)>", re.IGNORECASE)
_T10_RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"

_T10_FIX_MISSING = (
    "In §7 (MIE YAML), add a `sparql_query_examples:` list with 3-5 entries, each\n"
    "`- title: ...` / `description: ...` / `query: |` — runnable, read-only\n"
    "SELECT/ASK queries over the §2/§3 classes and predicates, LIMIT included.\n"
    "Start from this always-valid probe, then specialize it per class:\n\n"
    "  - title: Inspect typed records\n"
    "    description: One row per record with its class.\n"
    "    query: |\n"
    "      SELECT ?s ?type WHERE { ?s a ?type } LIMIT 20"
)


def _t10_entries(document: Mapping) -> tuple[list[tuple[int, str, str]], list[str]]:
    """``(index, label, query-text)`` triples + structure issues from §7 examples."""
    entries: list[tuple[int, str, str]] = []
    issues: list[str] = []
    examples = document.get("sparql_query_examples")
    if not isinstance(examples, list):
        issues.append(
            "sparql_query_examples must be a list of {title, description, query} objects"
        )
        return entries, issues
    for index, item in enumerate(examples):
        if not isinstance(item, Mapping):
            issues.append(f"sparql_query_examples[{index}] is not an object")
            continue
        label = str(item.get("title") or f"#{index}")
        text = next(
            (item[k] for k in _T10_QUERY_KEYS if isinstance(item.get(k), str)), None
        )
        if not text or not text.strip():
            issues.append(
                f"sparql_query_examples[{index}] ({label}) has no `query:`/`sparql:` string"
            )
            continue
        entries.append((index, label, text))
    return entries, issues


def _pyox_load_turtle(store: Any, ttl: Path, graph_iri: str | None) -> None:
    """Load Turtle into ``store`` (default or named graph) across pyoxigraph 0.3/0.4."""
    import pyoxigraph  # lazy — guarded by the caller

    to_graph = pyoxigraph.NamedNode(graph_iri) if graph_iri else None
    try:  # 0.4+: load(path=..., format=RdfFormat.TURTLE, to_graph=...)
        fmt = pyoxigraph.RdfFormat.TURTLE
        if to_graph is None:
            store.load(path=str(ttl), format=fmt)
        else:
            store.load(path=str(ttl), format=fmt, to_graph=to_graph)
    except (AttributeError, TypeError):  # 0.3 (morph-kgc pin): load(input, mime_type)
        with ttl.open("rb") as fh:
            if to_graph is None:
                store.load(fh, "text/turtle")
            else:
                store.load(fh, "text/turtle", to_graph=to_graph)


def _t10_has_rows(result: Any) -> bool:
    """True when a query result carries any row / triple / ``ASK`` true."""
    if isinstance(result, bool):  # 0.3 ASK
        return result
    try:
        return next(iter(result), None) is not None
    except TypeError:  # 0.4 QueryBoolean is not iterable
        return bool(result)


def _t10_proven_predicate(store: Any) -> str | None:
    """The draft's most-used non-``rdf:type`` predicate — recipe raw material."""
    query = (
        "SELECT ?p (COUNT(*) AS ?n) WHERE { ?s ?p ?o } "
        "GROUP BY ?p ORDER BY DESC(?n) LIMIT 5"
    )
    with contextlib.suppress(Exception):
        for row in store.query(query):
            try:
                term = row["p"]
            except (KeyError, TypeError, IndexError):
                term = row[0]
            value = getattr(term, "value", None)
            if value and value != _T10_RDF_TYPE:
                return str(value)
    return None


def _t10_fix_recipe(store: Any) -> str:
    """Paste-ready §7 repair: a broad query over a predicate the draft proves."""
    predicate = _t10_proven_predicate(store) if store is not None else None
    if predicate:
        example = f"      SELECT ?s ?o WHERE {{ ?s <{predicate}> ?o }} LIMIT 20"
        proven = f"a predicate the draft actually contains (most-used: <{predicate}>)"
    else:
        example = "      SELECT ?s ?type WHERE { ?s a ?type } LIMIT 20"
        proven = "a predicate from §3 that the mapping actually emits"
    return (
        "In §7 (MIE YAML) `sparql_query_examples`, REPLACE each failed entry's\n"
        "`query:` (listed in evidence) with a broad query over " + proven + ",\n"
        "then re-add filters one at a time, re-validating each step:\n\n"
        "  - title: Inspect records\n"
        "    description: Broad probe over a proven predicate.\n"
        "    query: |\n" + example + "\n\n"
        "Keep every query read-only with a LIMIT. Never ship an example that\n"
        "returns nothing — an agent imitating it will fabricate answers\n"
        "(the 2026-06-01 ZT incident)."
    )


def _check_t10_query_examples(bundle: SchemaBundle) -> TrapResult:
    """§7 example queries must parse; with ``draft_ttl`` they must return rows."""
    name = "MIE query examples"
    if bundle.mie_yaml is None or not bundle.mie_yaml.exists():
        return TrapResult("T10", name, "skip", "No MIE YAML.")
    document, err = _load_mie_yaml(bundle)
    if err:
        return _mie_broken("T10", name, bundle, err)
    if not isinstance(document, Mapping) or "sparql_query_examples" not in document:
        return TrapResult(
            "T10",
            name,
            "warn",
            "§7 has no sparql_query_examples — an MIE without runnable examples "
            "gives an AI agent nothing proven to imitate (propose §7 mandates 3-5).",
            fix=_T10_FIX_MISSING,
        )
    entries, issues = _t10_entries(document)
    if issues:
        return TrapResult(
            "T10",
            name,
            "fail",
            f"{len(issues)} malformed sparql_query_examples entrie(s).",
            evidence=issues,
            fix=_T10_FIX_MISSING,
        )
    if not entries:
        return TrapResult(
            "T10",
            name,
            "warn",
            "sparql_query_examples is empty — add 3-5 runnable examples (§7).",
            fix=_T10_FIX_MISSING,
        )
    try:
        import pyoxigraph
    except ImportError:
        return TrapResult(
            "T10",
            name,
            "skip",
            "pyoxigraph not installed — cannot parse/execute MIE example queries "
            "(install the ingest package, or `pip install pyoxigraph`).",
        )
    failures: list[str] = []
    parsed: list[tuple[int, str, str]] = []
    probe = pyoxigraph.Store()
    for index, label, text in entries:
        try:
            probe.query(text)
            parsed.append((index, label, text))
        except Exception as exc:
            first = " ".join(str(exc).split())[:200]
            failures.append(f"sparql_query_examples[{index}] ({label}): parse error: {first}")
    executed = False
    store = None
    if bundle.draft_ttl is not None and bundle.draft_ttl.exists() and parsed:
        store = pyoxigraph.Store()
        try:
            # Default graph first; then every named graph a query scopes to, so a
            # GRAPH/FROM-scoped example is not a false negative (the draft file
            # itself carries no graph name).
            _pyox_load_turtle(store, bundle.draft_ttl, None)
            scoped = {g for _, _, text in parsed for g in _T10_DATASET_IRI.findall(text)}
            for graph_iri in sorted(scoped):
                _pyox_load_turtle(store, bundle.draft_ttl, graph_iri)
        except Exception as exc:
            first = " ".join(str(exc).split())[:200]
            return TrapResult(
                "T10",
                name,
                "fail",
                f"draft Turtle {bundle.draft_ttl.name} could not be loaded: {first}",
                fix=(
                    "Re-materialize the draft (the §9 mapping spec compiles to RML "
                    "deterministically) and pass the produced .ttl to --draft-ttl."
                ),
            )
        executed = True
        for index, label, text in parsed:
            try:
                if not _t10_has_rows(store.query(text)):
                    failures.append(
                        f"sparql_query_examples[{index}] ({label}): returned no rows "
                        f"against {bundle.draft_ttl.name}"
                    )
            except Exception as exc:
                first = " ".join(str(exc).split())[:200]
                failures.append(
                    f"sparql_query_examples[{index}] ({label}): execution error: {first}"
                )
    if failures:
        stage = "parse + live run against the draft" if executed else "parse"
        return TrapResult(
            "T10",
            name,
            "fail",
            f"{len(failures)}/{len(entries)} example querie(s) failed ({stage}).",
            evidence=failures,
            fix=_t10_fix_recipe(store),
        )
    if executed:
        detail = (
            f"All {len(entries)} §7 example queries parse and return rows "
            f"against {bundle.draft_ttl.name}."
        )
    else:
        detail = (
            f"All {len(entries)} §7 example queries parse (same engine as the "
            "store). Pass --draft-ttl to also verify they return rows."
        )
    return TrapResult("T10", name, "pass", detail)


# ----------------------------------------------------------------------------
# Public entry point
# ----------------------------------------------------------------------------


def validate_schema(
    bundle: SchemaBundle,
    *,
    allowed_fn_iris: set[str] | None = None,
) -> ValidationReport:
    """Run every live trap check against ``bundle``. Returns a :class:`ValidationReport`."""
    results = [
        _check_t2_bom(bundle),
        _check_t4_keywords(bundle),
        _check_t5_mermaid_escape(bundle),
        _check_t7_rationale(bundle),
        _check_t9_rml_closed_set(bundle, allowed_fn_iris=allowed_fn_iris),
        _check_t10_query_examples(bundle),
    ]
    bundle_paths = {
        "diagram_md": str(bundle.diagram_md) if bundle.diagram_md else "",
        "mie_yaml": str(bundle.mie_yaml) if bundle.mie_yaml else "",
        "rml_ttl": str(bundle.rml_ttl) if bundle.rml_ttl else "",
        "mapping_ir_yaml": str(bundle.mapping_ir_yaml) if bundle.mapping_ir_yaml else "",
        "draft_ttl": str(bundle.draft_ttl) if bundle.draft_ttl else "",
        "source_csvs": ", ".join(str(p) for p in bundle.source_csvs),
    }
    return ValidationReport(results=results, bundle_paths=bundle_paths)


# ----------------------------------------------------------------------------
# Markdown rendering for CLI / CI logs
# ----------------------------------------------------------------------------


_STATUS_GLYPH = {"pass": "✓", "fail": "✗", "warn": "⚠", "skip": "·"}


def render_report(report: ValidationReport) -> str:
    lines: list[str] = []
    lines.append("# Schema validation report\n")
    lines.append("## Bundle\n")
    for k, v in report.bundle_paths.items():
        lines.append(f"- **{k}**: `{v or '(not provided)'}`")
    lines.append("\n## Trap results\n")
    lines.append("| # | Trap | Status | Detail |")
    lines.append("|---|---|---|---|")
    for r in report.results:
        glyph = _STATUS_GLYPH.get(r.status, "?")
        lines.append(f"| {r.trap_id} | {r.name} | {glyph} {r.status} | {r.detail} |")
    lines.append("")
    for r in report.results:
        if r.evidence:
            lines.append(f"### {r.trap_id} {r.name} — evidence")
            for line in r.evidence:
                lines.append(f"- {line}")
            lines.append("")
    # Repair recipes last (additive: the table above is unchanged). Fenced so a
    # multi-line recipe (e.g. T4's paste-ready YAML) survives Markdown rendering.
    for r in report.results:
        if r.fix:
            lines.append(f"### {r.trap_id} {r.name} — suggested fix")
            lines.append("")
            lines.append("```")
            lines.append(r.fix)
            lines.append("```")
            lines.append("")
    if report.all_passed:
        summary = "all checks passed"
    else:
        summary = f"{len(report.blocking_failures)} blocking failure(s)"
    lines.append(f"\n**Summary**: {summary} (exit code {report.exit_code()}).")
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------


def _build_arg_parser():  # type: ignore[no-untyped-def]
    import argparse

    p = argparse.ArgumentParser(
        prog="asterism-validate",
        description=(
            "Run the trap validator on a schema bundle "
            "(diagram / MIE / mapping spec / RML / draft TTL / source files). "
            "Returns exit 0 if all required traps pass, else 1. Suitable for CI."
        ),
    )
    p.add_argument("--diagram", type=Path, default=None, help="Mermaid diagram .md path")
    p.add_argument("--mie", type=Path, default=None, help="MIE YAML path")
    p.add_argument(
        "--rml",
        type=Path,
        default=None,
        help="Declarative RML mapping .ttl path (T9 closed-set check).",
    )
    p.add_argument(
        "--mapping-ir",
        type=Path,
        default=None,
        help="§9 mapping spec .yaml path (T2 reads its dialects; improves T4's fix recipe).",
    )
    p.add_argument(
        "--draft-ttl",
        type=Path,
        default=None,
        help=(
            "Materialized draft Turtle; T10 then also EXECUTES the §7 example "
            "queries against it (zero rows = fail), not just parses them."
        ),
    )
    p.add_argument(
        "--csv", type=Path, action="append", default=[], help="Source file (repeatable)"
    )
    p.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Write Markdown report here. Defaults to stdout.",
    )
    return p


def _main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    bundle = SchemaBundle(
        diagram_md=args.diagram,
        mie_yaml=args.mie,
        rml_ttl=args.rml,
        mapping_ir_yaml=args.mapping_ir,
        draft_ttl=args.draft_ttl,
        source_csvs=args.csv,
    )
    report = validate_schema(bundle)
    md = render_report(report)
    if args.output is None:
        print(md)
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(md, encoding="utf-8")
    return report.exit_code()


if __name__ == "__main__":
    raise SystemExit(_main())
