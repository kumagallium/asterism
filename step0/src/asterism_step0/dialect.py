"""Source dialect — deterministic sniffing of legacy instrument-file dialects.

Design-time half of the source-dialect model (ADR
``docs/architecture/source-dialect.md``): real instrument exports are rarely
clean UTF-8 comma CSV — a CP932 tab export with a sample-name preamble line, an
ICDD reference card whose d-I table is whitespace-separated. ``detect_dialect``
sniffs the dialect ONCE at design time with a fixed, ordered, auditable
procedure (a pinned strict-decode attempt list, never a statistical detector);
the result is pinned into the Mapping IR ``dialects:`` section
(:func:`apply_detected_dialects`), compiled to ``ast:`` annotations on the RML
logical source, and normalized deterministically at ingest. The runtime twin
(``asterism.dialect``) implements the same field names and semantics; the two
sides communicate via the RML artifact, not Python imports (same boundary as
the IR compiler).

:func:`is_default` gates ALL downstream emission: a default dialect emits
nothing anywhere, keeping current behavior byte-identical.

Stdlib only (like the rest of the inspection prelude); PyYAML is lazy-imported
only for the YAML-text form of :func:`apply_detected_dialects` (same pattern as
``mapping_ir``).
"""

from __future__ import annotations

import codecs
import csv
import io
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from asterism_step0.spec_yaml import load_spec_yaml

__all__ = [
    "LEGACY_SUFFIXES",
    "PREAMBLE_MODES",
    "TABULAR_SUFFIXES",
    "WHITESPACE",
    "PreambleOrigin",
    "SourceDialect",
    "apply_detected_dialects",
    "describe_dialect",
    "detect_dialect",
    "detect_preamble_form",
    "dialect_ir_fields",
    "is_default",
    "iter_rows",
    "read_preamble",
    "read_preamble_origins",
    "resolve_header",
]

# The sentinel delimiter: split on runs of spaces/tabs (Excel's "treat
# consecutive delimiters as one") — covers fixed-width-ish instrument tables.
WHITESPACE = "whitespace"

# The instrument-export extensions beyond the classic pair. Morph-KGC cannot
# resolve their source type at all, so ingest normalizes them EVEN with a
# default dialect (extension-based normalization, ADR) — and inspection reads
# them through the same default read rules so both sides see the same rows.
LEGACY_SUFFIXES = frozenset({".txt", ".dat", ".asc"})

# The closed set of preamble-handling modes (ADR source-dialect.md, "Header
# metadata"): "drop" keeps today's behavior; "keyvalue"/"lines"/"keyvalue_cells"
# broadcast the parsed preamble metadata onto every body row ("keyvalue" = one
# `key: value` per LINE; "keyvalue_cells" = delimiter-separated CELLS each
# holding `key=value`, the ZEM-style meta line).
PREAMBLE_MODES = frozenset({"drop", "keyvalue", "lines", "keyvalue_cells"})

# Morph-KGC reserves these DataFrame column names when building term maps (mirror
# of ``asterism.dialect._RESERVED_COLUMNS`` / ``inspect._RESERVED_SOURCE_COLUMNS``).
_RESERVED_COLUMNS = frozenset({"subject", "predicate"})

# Tabular source suffixes the entrance accepts (ADR "entrance widening"):
# the classic pair plus the extensions instrument exports actually use.
TABULAR_SUFFIXES = frozenset({".csv", ".tsv"}) | LEGACY_SUFFIXES

# Detection sample bounds: enough to see any realistic preamble + table run.
_SAMPLE_BYTES = 1 << 20
_SAMPLE_LINES = 200

# The pinned strict-decode attempt list (ADR: deterministic and auditable —
# never chardet). latin-1 is the terminal fallback; it always succeeds.
_ENCODING_ATTEMPTS = ("utf-8-sig", "cp932")

# Delimiter candidates in priority order: comma > tab > semicolon > pipe >
# whitespace (ties on run length and column count break toward the earlier one).
_DELIMITER_CANDIDATES = (",", "\t", ";", "|", WHITESPACE)
_MIN_RUN = 5
_MIN_COLUMNS = 2

_WS_RUN = re.compile(r"[ \t]+")


@dataclass(frozen=True)
class SourceDialect:
    """How to read one tabular source file (the pinned contract, ADR
    source-dialect.md). The header row is the first row AFTER ``skip_rows``."""

    encoding: str = "utf-8-sig"  # any Python codec name; "cp932" for Shift-JIS
    delimiter: str = ","  # single char, or the sentinel "whitespace"
    collapse: bool = False  # treat consecutive delimiters as one
    skip_rows: int = 0  # lines before the header row (preamble)
    preamble: str = "drop"  # one of PREAMBLE_MODES — how to treat the preamble
    preamble_names: dict[str, str] = field(default_factory=dict)
    """Machine-invented/file-parsed preamble column name → human-chosen name
    (ADR source-dialect.md, "Header metadata"). Applied AFTER
    :func:`read_preamble` (never inside it — that function's ordering/dedup
    rules are pinned by a property test against :func:`read_preamble_origins`),
    in :func:`_broadcast_rows`, so a renamed key still competes for collisions
    against the body header exactly like the machine name would have
    (:func:`resolve_header` never renames body columns). A missing key, or a
    blank/whitespace-only override, leaves the machine name untouched — an
    empty override is how a person says "not yet named"."""


_DEFAULT_DIALECT = SourceDialect()


def is_default(dialect: SourceDialect) -> bool:
    """True when every field is the default — the gate for ALL downstream
    emission (IR section / RML annotations / ingest normalization)."""
    return dialect == _DEFAULT_DIALECT


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


def _detect_encoding(sample: bytes) -> str:
    """First full strict decode of the sample wins (UTF-16 by BOM only)."""
    if sample.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16"
    for encoding in _ENCODING_ATTEMPTS:
        try:
            sample.decode(encoding)
        except UnicodeDecodeError:
            continue
        return encoding
    return "latin-1"


def _encoding_for_whole_file(path: Path | str, preferred: str) -> str:
    """The first candidate that decodes the ENTIRE file, starting from ``preferred``.

    Only used when the detection sample was truncated (a large file): for
    anything smaller the probe already is the whole file. ``latin-1`` closes the
    list because it decodes any byte sequence — a mojibake reading is a worse
    answer than a correct one, but it is a far better answer than refusing the
    file and asking the person to convert it by hand.
    """
    candidates = [preferred, *(e for e in _ENCODING_ATTEMPTS if e != preferred), "latin-1"]
    for encoding in candidates:
        try:
            with Path(path).open("r", encoding=encoding, errors="strict") as fh:
                while fh.read(1 << 20):
                    pass
        except (UnicodeDecodeError, LookupError):
            continue
        return encoding
    return "latin-1"


def _split_line(line: str, delimiter: str, collapse: bool) -> list[str]:
    """Tokenize ONE physical line under ``delimiter`` (detection-side counting;
    reading goes through :func:`iter_rows`). Single-char delimiters are
    csv-tokenized (quote-aware) so a quoted delimiter never splits a cell."""
    if delimiter == WHITESPACE:
        stripped = line.strip()
        return [t for t in _WS_RUN.split(stripped) if t] if stripped else []
    if not line:
        return []
    try:
        row = next(csv.reader([line], delimiter=delimiter), [])
    except csv.Error:
        row = line.split(delimiter)
    if collapse:
        return [t for t in row if t != ""]
    return row


def _logical_records(text: str, delimiter: str) -> list[tuple[int, int]]:
    """``(start physical line index, token count)`` per non-blank LOGICAL record.

    Single-char candidates count csv logical records, not physical lines: a
    quoted cell containing newlines is ONE record whose start line is what
    ``skip_rows`` (a physical count) must point at, and blank records (empty
    lines, all-empty rows) never enter the count column — so neither an
    interior blank line nor a multi-line cell can shift the run.
    """
    records: list[tuple[int, int]] = []
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    prev = 0
    try:
        for row in reader:
            start = prev
            prev = reader.line_num
            if not row or all(not t.strip() for t in row):
                continue
            records.append((start, len(row)))
    except csv.Error:
        # Unbalanced quoting etc. — fall back to a naive physical-line split.
        return [
            (i, len(line.split(delimiter)))
            for i, line in enumerate(text.splitlines())
            if line.strip()
        ]
    return records


def _trailing_run(records: list[tuple[int, int]]) -> tuple[int, int, int] | None:
    """``(run_length, columns, start line)`` of the trailing constant-count run,
    or None when the run is too short (< 5 records) or too narrow (< 2 cols)."""
    if not records:
        return None
    columns = records[-1][1]
    if columns < _MIN_COLUMNS:
        return None
    run = 1
    while run < len(records) and records[-run - 1][1] == columns:
        run += 1
    if run < _MIN_RUN:
        return None
    return run, columns, records[-run][0]


def detect_dialect(path: Path | str) -> SourceDialect:
    """Deterministically sniff a tabular file's dialect (ADR source-dialect.md).

    Over a bounded sample (first 1 MiB / first 200 lines):

    1. **Encoding** — UTF-16 BOM check, then the pinned strict attempt list
       ``utf-8-sig`` → ``cp932``, then ``latin-1``.
    2. **Well-formed short circuit** — when the comma (default) read yields
       logical records with a constant column count ≥ 2 from the FIRST record
       on, the file already reads correctly under the default rules: only the
       encoding can pin, no other candidate is consulted.
    3. **Single-char candidates** (``, \\t ; |``) — per candidate, the trailing
       run of LOGICAL records (:func:`_logical_records`) with a constant token
       count ≥ 2; valid when the run is ≥ 5 records. Pick by
       ``(run_length, columns, candidate priority)``.
    4. **Whitespace subordination** — the whitespace candidate counts non-blank
       physical lines (no quote concept), and only ever wins:
       (a) over a valid single-char candidate when its run is strictly longer
       AND its column count differs (a tab table splits into the SAME columns
       under ``[ \\t]+``, so an equal count is a structural artifact of the
       single-char table, not evidence); (b) with no single-char candidate,
       when its run starts at the first record (a preamble-free whitespace
       table) or the comma read is not constant-width from the start (so a
       clean constant-width CSV — even 1-column — is never hijacked).
    5. ``skip_rows`` = the adopted run's first record's physical line index.

    No valid candidate ⇒ the default dialect (current behavior, nothing
    emitted anywhere).
    """
    with Path(path).open("rb") as fh:
        sample = fh.read(_SAMPLE_BYTES)
    truncated = len(sample) == _SAMPLE_BYTES
    probe = sample
    if truncated:
        # The cut may have split a multibyte char; probe whole lines only.
        cut = probe.rfind(b"\n")
        if cut != -1:
            probe = probe[: cut + 1]
    encoding = _detect_encoding(probe)
    if truncated:
        # The probe is only the first _SAMPLE_BYTES. A file whose head is plain
        # ASCII and whose tail carries one cp932 name decodes here as utf-8-sig
        # and then dies on the strict full read — which reached the person as
        # "save it again as CSV UTF-8", work the machine can do itself. Verify
        # the choice against the whole file and step through the candidates.
        encoding = _encoding_for_whole_file(path, encoding)

    lines = sample.decode(encoding, errors="replace").splitlines()
    if truncated and len(lines) > 1:
        lines = lines[:-1]
    lines = lines[:_SAMPLE_LINES]
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return SourceDialect()
    text = "\n".join(lines)

    comma_records = _logical_records(text, ",")
    comma_constant = bool(comma_records) and len({c for _, c in comma_records}) == 1
    if comma_constant and comma_records[0][1] >= _MIN_COLUMNS:
        # Already a well-formed CSV under the default read rules.
        return SourceDialect(encoding=encoding)

    best: tuple[tuple[int, int, int], str, int] | None = None
    for rank, delimiter in enumerate(_DELIMITER_CANDIDATES):
        if delimiter == WHITESPACE:
            continue
        records = comma_records if delimiter == "," else _logical_records(text, delimiter)
        found = _trailing_run(records)
        if found is None:
            continue
        run, columns, start = found
        key = (run, columns, -rank)
        if best is None or key > best[0]:
            best = (key, delimiter, start)

    ws_records = [
        (i, len(_split_line(line, WHITESPACE, collapse=False)))
        for i, line in enumerate(lines)
        if line.strip()
    ]
    ws_found = _trailing_run(ws_records)

    if best is not None:
        (run, columns, _), delimiter, start = best
        if ws_found is not None:
            ws_run, ws_columns, ws_start = ws_found
            if ws_run > run and ws_columns != columns:
                return SourceDialect(encoding=encoding, delimiter=WHITESPACE, skip_rows=ws_start)
        return SourceDialect(encoding=encoding, delimiter=delimiter, skip_rows=start)
    if ws_found is not None:
        ws_run, _ws_columns, ws_start = ws_found
        preamble_free = ws_start == ws_records[0][0]
        if preamble_free or not comma_constant:
            return SourceDialect(encoding=encoding, delimiter=WHITESPACE, skip_rows=ws_start)
    return SourceDialect()


# ---------------------------------------------------------------------------
# Reading through a dialect
# ---------------------------------------------------------------------------


def safe_column(name: str) -> str:
    """Rename a Morph-KGC-reserved column (``subject``/``predicate`` → suffixed
    ``_``); identity for every other name (mirror of the runtime twin)."""
    return f"{name}_" if name in _RESERVED_COLUMNS else name


# Preamble parsing (ADR source-dialect.md, "Header metadata"): a section heading
# (a run of 3+ leading hyphens) is skipped; a ``key: value`` line splits on its
# FIRST colon only (a second colon stays inside the value — lossless).
_PREAMBLE_SECTION = re.compile(r"^\s*-{3,}")
_PREAMBLE_KV = re.compile(r"^\s*([^:]+?)\s*:\s*(.*)$")


def _preamble_cells(line: str, delimiter: str) -> list[str]:
    """Tokenize ONE preamble line under the body's delimiter rule (quote-aware
    for single-char delimiters, run-split for ``whitespace``). Shared verbatim
    with the runtime twin; used only by the ``keyvalue_cells`` mode."""
    if delimiter == WHITESPACE:
        stripped = line.strip()
        return _WS_RUN.split(stripped) if stripped else []
    try:
        return next(csv.reader([line], delimiter=delimiter), [])
    except csv.Error:
        return line.split(delimiter)


def read_preamble(lines: list[str], mode: str, *, delimiter: str = ",") -> list[tuple[str, str]]:
    """Parse the decoded preamble ``lines`` into ordered ``(name, value)`` pairs.

    Shared verbatim with the runtime twin (``asterism.dialect.read_preamble``).
    ``mode == "lines"`` — each non-blank line ``i`` becomes ``("preamble_{i+1}",
    stripped)``. ``mode == "keyvalue"`` — line by line, in fixed priority: a
    section heading (``^\\s*-{3,}``) is skipped; a ``key: value`` line splits on
    its FIRST colon only (``strip``ed key/value, a second colon preserved inside
    the value, a multi-value cell kept whole for Tier-0 to split later); any other
    non-blank line WITHOUT a colon is a CONTINUATION appended (space-joined) to the
    previous key's value, or, with no previous key, a ``preamble_{i+1}`` fallback.
    A duplicate key is suffixed ``key_2``/``key_3`` (lossless). An unknown mode
    yields nothing (the caller's ``drop`` path handles the default).

    ``mode == "keyvalue_cells"`` (the ZEM-style meta line) — each line is
    tokenized under the BODY's ``delimiter`` (:func:`_preamble_cells`), empty
    cells are always dropped, and each cell splits on its FIRST ``=`` only
    (stripped key/value — lossless). A cell without ``=`` (or with an empty
    left side) is a bare value — typically the sample name leading the line —
    named ``preamble_{n}`` by order of appearance. Duplicate keys are suffixed
    like the line mode. ``:`` cells are deliberately NOT split (a colon is too
    common inside values — timestamps, ratios — to be a safe cell separator).

    A wrapped line that itself contains a colon is indistinguishable from a real
    new field and is parsed as its own ``key: value`` pair (deterministic; the text
    lands in an extra column, never lost — see the ADR / report Limitations)."""
    if mode == "lines":
        out: list[tuple[str, str]] = []
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped:
                out.append((f"preamble_{i + 1}", stripped))
        return out
    if mode == "keyvalue_cells":
        cell_pairs: list[tuple[str, str]] = []
        cell_key_counts: dict[str, int] = {}
        bare = 0
        for line in lines:
            for cell in _preamble_cells(line, delimiter):
                cell = cell.strip()
                if not cell:
                    continue
                key, eq, value = cell.partition("=")
                if eq and key.strip():
                    k = key.strip()
                    cell_key_counts[k] = cell_key_counts.get(k, 0) + 1
                    if cell_key_counts[k] > 1:
                        k = f"{k}_{cell_key_counts[k]}"
                    cell_pairs.append((k, value.strip()))
                else:
                    bare += 1
                    cell_pairs.append((f"preamble_{bare}", cell))
        return cell_pairs
    if mode != "keyvalue":
        return []
    pairs: list[list[str]] = []  # [key, value], value mutated by continuation lines
    key_counts: dict[str, int] = {}
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or _PREAMBLE_SECTION.match(line):
            continue
        m = _PREAMBLE_KV.match(line)
        if m:
            key = m.group(1).strip()
            value = m.group(2).strip()
            key_counts[key] = key_counts.get(key, 0) + 1
            if key_counts[key] > 1:
                key = f"{key}_{key_counts[key]}"
            pairs.append([key, value])
        elif pairs:
            pairs[-1][1] = f"{pairs[-1][1]} {stripped}".strip()
        else:
            pairs.append([f"preamble_{i + 1}", stripped])
    return [(k, v) for k, v in pairs]


@dataclass(frozen=True)
class PreambleOrigin:
    """Where one broadcast preamble column's NAME and VALUE came from.

    ``name`` is the resolved-side key exactly as :func:`read_preamble` emits it
    (including any ``_2``/``_3`` duplicate suffix) — callers match this against
    :func:`resolve_header`'s output, not the raw source text. ``named`` is True
    only when the file itself wrote that name (a ``key:``/``key=`` label); a
    ``preamble_N`` name is a MACHINE invention (``read_preamble``'s fallback) and
    ``named`` is False so a display surface can say so instead of presenting the
    invented name as if the person had written it. ``line`` is the 1-based
    physical line number within the file (the preamble occupies the file's first
    ``skip_rows`` lines, so this is a file line number, not just an index into the
    preamble block). ``text`` is the raw, decoded source text the name/value pair
    was read from — the stripped line for ``"lines"``/``"keyvalue"``, the single
    cell for ``"keyvalue_cells"``."""

    name: str
    line: int
    text: str
    named: bool


def read_preamble_origins(
    lines: list[str], mode: str, *, delimiter: str = ","
) -> list[PreambleOrigin]:
    """Provenance twin of :func:`read_preamble`: same names, same order, same
    duplicate-suffixing — plus WHERE each name/value came from and whether the
    file wrote the name or ``read_preamble`` invented it.

    Deliberately a separate function rather than a flag on ``read_preamble``:
    the latter has many callers and its signature/return type must not change.
    This one must stay in exact lockstep with it (same rules, walked in the same
    order) or a column's displayed origin would point at the wrong column."""
    if mode == "lines":
        out: list[PreambleOrigin] = []
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped:
                out.append(PreambleOrigin(f"preamble_{i + 1}", i + 1, stripped, False))
        return out
    if mode == "keyvalue_cells":
        origins: list[PreambleOrigin] = []
        cell_key_counts: dict[str, int] = {}
        bare = 0
        for i, line in enumerate(lines):
            for cell in _preamble_cells(line, delimiter):
                cell = cell.strip()
                if not cell:
                    continue
                key, eq, _value = cell.partition("=")
                if eq and key.strip():
                    k = key.strip()
                    cell_key_counts[k] = cell_key_counts.get(k, 0) + 1
                    if cell_key_counts[k] > 1:
                        k = f"{k}_{cell_key_counts[k]}"
                    origins.append(PreambleOrigin(k, i + 1, cell, True))
                else:
                    bare += 1
                    origins.append(PreambleOrigin(f"preamble_{bare}", i + 1, cell, False))
        return origins
    if mode != "keyvalue":
        return []
    origins = []  # type: list[PreambleOrigin]
    key_counts: dict[str, int] = {}
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or _PREAMBLE_SECTION.match(line):
            continue
        m = _PREAMBLE_KV.match(line)
        if m:
            key = m.group(1).strip()
            key_counts[key] = key_counts.get(key, 0) + 1
            if key_counts[key] > 1:
                key = f"{key}_{key_counts[key]}"
            origins.append(PreambleOrigin(key, i + 1, stripped, True))
        elif origins:
            # A continuation line extends the previous entry's VALUE (in
            # read_preamble) but is not itself a new column — mirror that by
            # leaving the existing origin (name/line/text) untouched.
            continue
        else:
            origins.append(PreambleOrigin(f"preamble_{i + 1}", i + 1, stripped, False))
    return origins


def _apply_preamble_names(meta_names: list[str], preamble_names: Mapping[str, str]) -> list[str]:
    """Rename ``meta_names`` (already produced by :func:`read_preamble`) through
    the human-chosen ``preamble_names`` overrides. A missing key, or an override
    that is empty/whitespace-only, leaves the machine name untouched — renaming
    happens strictly AFTER ``read_preamble`` so its naming/dedup order stays the
    single source of truth (:func:`read_preamble_origins` pins it)."""
    if not preamble_names:
        return meta_names
    out = []
    for name in meta_names:
        override = preamble_names.get(name)
        if override is not None and override.strip():
            out.append(override)
        else:
            out.append(name)
    return out


def resolve_header(body_names: list[str], meta_names: list[str]) -> list[str]:
    """Resolve the broadcast META column names against the body header.

    Shared verbatim with the runtime twin. Each meta name is ``safe_column``ed and,
    if it would collide with a body column or an earlier meta column, suffixed
    ``_2``/``_3`` — the BODY columns are never renamed. Returns the resolved meta
    names only; the full header is ``body_names + resolve_header(...)``."""
    seen = {safe_column(b) for b in body_names}
    out: list[str] = []
    for name in meta_names:
        base = safe_column(name)
        candidate = base
        n = 2
        while candidate in seen:
            candidate = f"{base}_{n}"
            n += 1
        seen.add(candidate)
        out.append(candidate)
    return out


def detect_preamble_form(lines: list[str], *, delimiter: str = ",") -> str | None:
    """Classify a preamble block's shape for the inspect advisory (identify, do
    NOT adopt — ADR source-dialect.md): when the block actually splits into
    multiple cells under the body's ``delimiter`` AND a majority of those cells
    are ``key=value`` → ``"keyvalue_cells"`` (the ZEM-style meta line);
    otherwise a majority of ``key:<space>`` lines → ``"keyvalue"``, else
    ``"lines"``; an empty block → ``None``."""
    nonblank = [line for line in lines if line.strip()]
    if not nonblank:
        return None
    cells = [c.strip() for line in nonblank for c in _preamble_cells(line, delimiter) if c.strip()]
    # Cell mode needs evidence of actual cell structure: more cells than lines
    # (a single-cell-per-line block with a stray '=' must fall through to the
    # line-based classification, e.g. an ICDD card).
    if len(cells) > len(nonblank):
        kv_cells = sum(1 for c in cells if "=" in c and c.partition("=")[0].strip())
        if kv_cells * 2 > len(cells):
            return "keyvalue_cells"
    kv = sum(1 for line in nonblank if re.match(r"^\s*[^:]+:\s", line))
    return "keyvalue" if kv * 2 > len(nonblank) else "lines"


def _skip_bom(fh) -> None:
    """Drop a leading byte-order mark from an opened text source.

    ``utf-8-sig`` / ``utf-16`` consume their own BOM, but a design may pin
    ``utf-8`` (or ``utf-16-le``) on a file that carries one — and then U+FEFF
    becomes the first character of the first column name: invisible on screen,
    and every reference to that column silently misses. A BOM is never data, so
    the reader drops it whatever encoding was pinned; the design cannot get this
    wrong. Mirrored verbatim in the runtime (``asterism.dialect``) twin."""
    if fh.read(1) != "\ufeff":
        fh.seek(0)


def _body_tokens(fh, dialect: SourceDialect) -> Iterator[list[str]]:
    """Tokenize the body (post-``skip_rows``) rows under ``dialect`` — the same
    single tokenizer rule the ``drop`` path uses inline. Used only by the
    broadcast path so the ``drop`` branch stays byte-identical to today."""
    if dialect.delimiter == WHITESPACE:
        for raw in fh:
            line = raw.strip()
            if not line:
                continue
            yield [t for t in _WS_RUN.split(line) if t]
    else:
        for row in csv.reader(fh, delimiter=dialect.delimiter):
            tokens = [t.strip() for t in row]
            if not any(tokens):
                continue
            yield [t for t in tokens if t] if dialect.collapse else tokens


def _broadcast_rows(path: Path | str, dialect: SourceDialect) -> Iterator[list[str]]:
    """Broadcast the parsed preamble metadata onto every body row (ADR
    source-dialect.md, "Header metadata"). Mirror of the runtime twin: the
    ``skip_rows`` preamble lines become constant metadata columns appended AFTER
    the body columns; each body row is fitted to the body header width so the
    metadata lands in the right columns. Reached only when ``preamble != "drop"``."""
    with Path(path).open(encoding=dialect.encoding, newline="") as fh:
        _skip_bom(fh)
        preamble_lines: list[str] = []
        for _ in range(dialect.skip_rows):
            line = fh.readline()
            if not line:
                break
            preamble_lines.append(line)
        meta = read_preamble(preamble_lines, dialect.preamble, delimiter=dialect.delimiter)
        meta_names = _apply_preamble_names([name for name, _ in meta], dialect.preamble_names)
        meta_values = [value for _, value in meta]
        body = _body_tokens(fh, dialect)
        header = next(body, None)
        if header is None:
            return
        width = len(header)
        yield list(header) + resolve_header(header, meta_names)
        for row in body:
            fitted = list(row[:width]) + [""] * (width - len(row))
            yield fitted + meta_values


def iter_rows(path: Path | str, dialect: SourceDialect) -> Iterator[list[str]]:
    """Yield dialect-applied token rows (the first yielded row is the header).

    One tokenizer rule, shared verbatim with the runtime twin
    (``asterism.dialect.dialect_rows``): ``skip_rows`` counts PHYSICAL lines;
    after that a single-char delimiter reads csv LOGICAL records straight off
    the file handle (quoted newlines stay inside their cell), every cell is
    stripped, and blank records (all cells empty) are dropped. ``whitespace``
    splits non-blank physical lines on ``[ \\t]+`` (collapse implied).

    ``dialect.preamble != "drop"`` (the opt-in header-metadata path) broadcasts
    the parsed preamble onto every body row; the default ``drop`` path below is
    byte-identical to today.
    """
    if dialect.preamble != "drop":
        yield from _broadcast_rows(path, dialect)
        return
    with Path(path).open(encoding=dialect.encoding, newline="") as fh:
        _skip_bom(fh)
        for _ in range(dialect.skip_rows):
            if not fh.readline():
                return
        if dialect.delimiter == WHITESPACE:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                yield [t for t in _WS_RUN.split(line) if t]
        else:
            for row in csv.reader(fh, delimiter=dialect.delimiter):
                tokens = [t.strip() for t in row]
                if not any(tokens):
                    continue
                yield [t for t in tokens if t] if dialect.collapse else tokens


_DELIMITER_LABELS = {
    ",": "comma",
    "\t": "tab",
    ";": "semicolon",
    "|": "pipe",
    " ": "space",
    WHITESPACE: WHITESPACE,
}


def describe_dialect(dialect: SourceDialect) -> str:
    """A short human-readable summary of the non-default fields (for the
    inspection Markdown), e.g. ``encoding=cp932, delimiter=tab, skip_rows=1``."""
    parts: list[str] = []
    if dialect.encoding != "utf-8-sig":
        parts.append(f"encoding={dialect.encoding}")
    if dialect.delimiter != ",":
        label = _DELIMITER_LABELS.get(dialect.delimiter, repr(dialect.delimiter))
        parts.append(f"delimiter={label}")
    if dialect.collapse:
        parts.append("collapse=true")
    if dialect.skip_rows:
        parts.append(f"skip_rows={dialect.skip_rows}")
    if dialect.preamble != "drop":
        parts.append(f"preamble={dialect.preamble}")
    return ", ".join(parts) or "default"


# ---------------------------------------------------------------------------
# Overlay onto the Mapping IR
# ---------------------------------------------------------------------------


def dialect_ir_fields(dialect: SourceDialect, *, full: bool = False) -> dict[str, Any]:
    """The dialect's fields in the IR ``dialects:`` entry shape.

    ``full=False`` (default) emits only NON-default fields — the detection path, kept
    minimal so a clean design never churns and the RML/normalize contract stays
    byte-identical. ``full=True`` emits ALL four fields (defaults included): a
    human-override entry is the source's complete intended dialect, so an explicit
    default (e.g. ``skip_rows`` corrected 1→0) must be authoritative and survive the
    materialize re-pin. Without the explicit default, "set to default" and "unset" are
    indistinguishable and re-detection silently refills the field (FIX2). The RML
    compiler still emits only non-default annotations, so the extra IR fields never
    change the compiled artifact."""
    if full:
        out_full: dict[str, Any] = {
            "encoding": dialect.encoding,
            "delimiter": dialect.delimiter,
            "collapse": dialect.collapse,
            "skip_rows": dialect.skip_rows,
            "preamble": dialect.preamble,
        }
        if dialect.preamble != "drop" and dialect.preamble_names:
            out_full["preamble_names"] = dict(dialect.preamble_names)
        return out_full
    out: dict[str, Any] = {}
    if dialect.encoding != "utf-8-sig":
        out["encoding"] = dialect.encoding
    if dialect.delimiter != ",":
        out["delimiter"] = dialect.delimiter
    if dialect.collapse:
        out["collapse"] = True
    if dialect.skip_rows:
        out["skip_rows"] = dialect.skip_rows
    if dialect.preamble != "drop":
        out["preamble"] = dialect.preamble
        if dialect.preamble_names:
            out["preamble_names"] = dict(dialect.preamble_names)
    return out


def _declared_sources(ir_dict: Mapping[str, Any]) -> set[str]:
    maps = ir_dict.get("maps")
    if not isinstance(maps, Sequence) or isinstance(maps, str):
        return set()
    return {
        m["source"] for m in maps if isinstance(m, Mapping) and isinstance(m.get("source"), str)
    }


def _overlay(
    ir_dict: Mapping[str, Any],
    detected: Mapping[str, SourceDialect],
    full_fields: frozenset[str] = frozenset(),
    authoritative: bool = False,
) -> dict[str, Any]:
    sources = _declared_sources(ir_dict)
    existing = ir_dict.get("dialects")
    merged: dict[str, Any] = {}
    if isinstance(existing, Mapping):
        merged = {str(k): (dict(v) if isinstance(v, Mapping) else v) for k, v in existing.items()}
    if authoritative:
        # 権威は双方向: 正しいものを書き込むだけでなく、壊れたものを消す。
        # LLM が書いた「dialects: {encoding: utf-8-sig}」のようなフラット形
        # [ソース名なし] や、表形式でないソース名のエントリは、コンパイラが
        # 必ず拒否する — 残すと修理ラウンドがそこで空転する [実測 2026-09-01:
        # 元素表 JSON。JSON の dialect を差し込まなくした結果、モデルの書いた
        # ゴミを上書きする者もいなくなっていた]。
        tabular = {".asc", ".csv", ".dat", ".tsv", ".txt"}
        merged = {
            k: v
            for k, v in merged.items()
            if isinstance(v, Mapping) and Path(k).suffix.lower() in tabular
        }
    for name, dialect in detected.items():
        if name not in sources or is_default(dialect):
            continue
        prior = merged.get(name)
        if prior is not None and not isinstance(prior, Mapping):
            continue  # malformed explicit entry — leave it for lint to flag
        # A human-override source (name in full_fields) emits ALL four fields so an
        # explicit default is authoritative and survives a later re-pin (FIX2);
        # detection-only sources stay minimal (byte-equivalence).
        entry = dialect_ir_fields(dialect, full=name in full_fields)
        if isinstance(prior, Mapping):
            if authoritative:
                # The caller's map already IS the settled answer (detection with the
                # human's corrections merged in), so anything the LLM wrote in
                # `dialects:` loses field by field. How to READ a file is not a design
                # decision an LLM round gets to revise — an "improved" encoding is a
                # file ingest can no longer open.
                entry = {**prior, **entry}
            else:
                entry.update(prior)  # explicit IR values win (the human gate)
        merged[name] = entry
    out = dict(ir_dict)
    if merged:
        out["dialects"] = merged
    elif authoritative and "dialects" in out:
        # 掃除の結果すべて消えたら、空ブロックを残さない [空 mapping も
        # コンパイラの検証対象]。
        del out["dialects"]
    return out


def apply_detected_dialects(
    ir: Mapping[str, Any] | str,
    detected: Mapping[str, SourceDialect],
    full_fields: frozenset[str] | set[str] | None = None,
    *,
    authoritative: bool = False,
) -> dict[str, Any] | str:
    """Overlay detected dialects onto a Mapping IR (dict or YAML text).

    The deterministic design-pipeline step (the LLM never authors
    ``dialects:``): every non-default detected dialect of a file some map
    declares as its source is written into the ``dialects:`` section, field by
    field. Default dialects and files no map reads are skipped.

    ``full_fields`` names the sources whose entry must carry ALL four fields
    (defaults included) rather than only the non-default ones — the human-override
    set (ADR source-dialect.md, the wizard's "read settings"). An override entry is
    the source's complete intended dialect, so an explicit default (``skip_rows``
    corrected 1→0) is pinned verbatim and survives the materialize re-pin (FIX2).
    The default (empty set) is byte-identical to the pre-FIX behavior: detection-only
    sources keep their minimal entries.

    ``authoritative`` decides who wins a field both sides carry:

    * ``False`` (the re-pin from a bare artifact, e.g. ``materialize --source-dir``):
      explicit IR values win. The section it finds was written by THIS function
      upstream — the settled answer — and re-detection must not walk over a human's
      correction it has no way to see.
    * ``True`` (the design loop, which passes detection already merged with the
      human's corrections): the caller's map wins. What the LLM wrote in ``dialects:``
      is not evidence about the file — and an encoding an autocorrect round "improved"
      to ``utf-8-sig`` is a source ingest can no longer open (live 2026-08-26).

    A dict input returns a new dict (the input is not mutated). A YAML-text
    input returns YAML text, byte-identical when there is nothing to add — a
    clean design is never re-serialized.
    """
    ff = frozenset(full_fields or ())
    if isinstance(ir, str):
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover - environment failure
            raise ImportError(
                "PyYAML is required to overlay dialects onto a mapping-spec text."
            ) from exc

        try:
            doc = load_spec_yaml(ir)
        except yaml.YAMLError:
            return ir  # a spec too broken to parse flows on; lint reports it
        if not isinstance(doc, Mapping):
            return ir
        overlaid = _overlay(doc, detected, ff, authoritative)
        if overlaid.get("dialects") == doc.get("dialects"):
            return ir
        return yaml.safe_dump(overlaid, sort_keys=False, allow_unicode=True)
    return _overlay(ir, detected, ff, authoritative)
