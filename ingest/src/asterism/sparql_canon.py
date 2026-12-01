# ruff: noqa: E501, RUF001
"""SPARQL の問いを、自前の字句分けで「決まった形」に書き直す（P0 Step 4b・戸口の核）。

呼び手の文字列をそのまま Oxigraph へ送り、``rdflib`` で読んで確かめる作りは、2 つの読み手の
字句の切り方が違う所で破れる（実行で確かめた事実: ``#`` コメントを Oxigraph は ``\\r`` でも終える・
``\\uXXXX`` を Oxigraph は文字列の中でだけ展開する）。そこで戸口は **自分の字句で読み**、決まった形に
書き直した文だけを、読み手にも Oxigraph にも渡す。

字句は 4 種だけ:

* コメント（IRI・文字列の外の ``#`` から ``\\n`` まで）→ **捨てる**
* 文字列（``"…"``・``'…'``・``\"\"\"…\"\"\"``・``'''…'''``）→ エスケープを仕様どおりに解いて、短い形
  ``"…"`` に書き直す（``\\\\``・``\\"``・``\\n``・``\\r``・``\\t`` 以外の ASCII の印字可能文字以外は
  ``\\uXXXX``／``\\UXXXXXXXX``）。閉じていない物・不正なエスケープは断る
* IRI（``<`` のあと ``<>"{}|^`\\`` と 0x20 以下の文字を含まずに ``>`` で閉じる物。仕様の IRIREF）→ そのまま。
  合わなければ ``<`` は演算子（コードの 1 文字）
* コード（それ以外）→ **ASCII の印字可能文字と空白・改行・タブ、と名前に使える非 ASCII（``PN_CHARS_BASE``／``PN_CHARS`` の範囲）**。
  バックスラッシュ・制御文字・範囲外の非 ASCII・（正規化のあとに残る）``\\r`` は断る

正準形＝コメント無し・``\\r`` 無し・文字列は全部同じ形。空白と隣り合わせは元のまま保つ（``"x"^^ex:t`` を
``"x" ^^ ex:t`` にしない）。

字句は ``kind``（``ws``・``word``・``var``・``iri``・``str``・``punct``）つきの列で持つ。``SERVICE``／``FROM`` の
語の検査と、範囲を足す位置は、この列の上で決める（元の文字列を正規表現で探さない）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

__all__ = ["Canon", "CanonError", "Token", "canonicalize"]


class CanonError(ValueError):
    """断る問い。``code`` は戸口が返す決まった形の名前（``outer_door.<code>``）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Token:
    kind: str  # ws | word | var | iri | str | punct
    text: str


@dataclass(frozen=True)
class Canon:
    tokens: tuple[Token, ...]

    @property
    def text(self) -> str:
        return "".join(t.text for t in self.tokens)

    def words(self) -> list[str]:
        """コードの語（小文字・``:`` を含まない物）。"""
        return [w for t in self.tokens if t.kind == "word" and (w := _keyword(t.text)) is not None]


_KEYWORD_CHARS = re.compile(r"[A-Za-z]+")


def _keyword(word: str) -> str | None:
    """``word`` が（接頭辞つき名前でなく）素の語なら小文字の語を返す。末尾の ``.``・``-`` は落とす。"""
    if ":" in word:
        return None
    w = word.rstrip(".-")
    return w.lower() if _KEYWORD_CHARS.fullmatch(w) else None


# 順に試す（先に書いた物が勝つ）。長い文字列は ``"{1,2}(?!")`` で中の引用符を許す。
_MASTER = re.compile(
    r"""
    (?P<comment>\#[^\n]*)
  | (?P<ldq>\"\"\"(?:[^"\\]++|\\.|"{1,2}+(?!"))*+\"\"\")
  | (?P<lsq>'''(?:[^'\\]++|\\.|'{1,2}+(?!'))*+''')
  | (?P<sdq>"(?:[^"\\\n]++|\\.)*+")
  | (?P<ssq>'(?:[^'\\\n]++|\\.)*+')
  | (?P<iri><[^<>"{}|^`\\\x00-\x20]*>)
  | (?P<code>[^#"'<]+)
  | (?P<lt><)
    """,
    re.VERBOSE | re.DOTALL,
)
# SPARQL の名前に使える非 ASCII（仕様の PN_CHARS_BASE と、PN_CHARS が足す結合文字）。この範囲に無い物
# （空白の類・書式制御・BOM・私用領域・文字でない符号位置など）はコードの中で断る。
_PN_CHARS_BASE_NON_ASCII = (
    "\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u02ff\u0370-\u037d\u037f-\u1fff\u200c-\u200d"
    "\u2070-\u218f\u2c00-\u2fef\u3001-\ud7ff\uf900-\ufdcf\ufdf0-\ufefe\uff00-\ufffd"
    "\U00010000-\U000effff"
)  # \ufeff（BOM）は仕様の範囲の中だが、名前に使えない物として外す
_PN_CHARS_EXTRA = "\u00b7\u0300-\u036f\u203f-\u2040"
_NAME_NON_ASCII = _PN_CHARS_BASE_NON_ASCII + _PN_CHARS_EXTRA
_CODE_WORD = re.compile(
    rf"(?P<ws>[ \t\n]+)|(?P<lang>@[A-Za-z]+(?:-[A-Za-z0-9]+)*)|(?P<var>[?$][A-Za-z0-9_{_NAME_NON_ASCII}]*)"
    rf"|(?P<word>[A-Za-z0-9_:%{_NAME_NON_ASCII}][A-Za-z0-9_:%\-.{_NAME_NON_ASCII}]*)|(?P<punct>.)",
    re.DOTALL,
)
_BAD_CODE = re.compile(rf"[^\x20-\x7e\n\t{_NAME_NON_ASCII}]|\\")
_ESC = re.compile(r"\\(?:u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8})|(.))", re.DOTALL)
_SIMPLE_ESC: Final[dict[str, str]] = {
    "t": "\t",
    "b": "\b",
    "n": "\n",
    "r": "\r",
    "f": "\f",
    "\\": "\\",
    '"': '"',
    "'": "'",
}


def _decode(body: str) -> str:
    def rep(m: re.Match[str]) -> str:
        u4, u8, simple = m.group(1), m.group(2), m.group(3)
        if simple is not None:
            if simple not in _SIMPLE_ESC:
                raise CanonError("unsupported_syntax", "文字列の中のエスケープが不正です")
            return _SIMPLE_ESC[simple]
        cp = int(u4 or u8, 16)
        if cp > 0x10FFFF or 0xD800 <= cp <= 0xDFFF:
            raise CanonError("unsupported_syntax", "文字列の中の \\u の値が不正です")
        return chr(cp)

    if "\\" not in body:
        return body
    return _ESC.sub(rep, body)


def _encode(value: str) -> str:
    out = ['"']
    for ch in value:
        o = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif 0x20 <= o <= 0x7E:
            out.append(ch)
        elif o <= 0xFFFF:
            out.append(f"\\u{o:04X}")
        else:
            out.append(f"\\U{o:08X}")
    out.append('"')
    return "".join(out)


#: 字句の数・括弧の深さの上限（既定）。rdflib の読みの重さ・再帰の深さを、読む前に字句の側で抑える
DEFAULT_MAX_TOKENS = 6000
DEFAULT_MAX_DEPTH = 40


def canonicalize(
    text: str, *, max_tokens: int = DEFAULT_MAX_TOKENS, max_depth: int = DEFAULT_MAX_DEPTH
) -> Canon:
    """問いを正準形の字句の列にする。断る形は :class:`CanonError`。"""
    try:
        text.encode("utf-8")  # 孤立サロゲートなど、符号化できない文字は入口で断る
    except UnicodeEncodeError as exc:
        raise CanonError("unsupported_syntax", "符号化できない文字（孤立サロゲートなど）が含まれています") from exc
    src = text.replace("\r\n", "\n")
    if "\r" in src:
        raise CanonError("unsupported_syntax", "改行は \\n か \\r\\n にしてください（\\r だけは使えません）")
    tokens: list[Token] = []
    pos = 0
    n = len(src)
    while pos < n:
        m = _MASTER.match(src, pos)
        if m is None:
            ch = src[pos]
            if ch in "\"'":
                raise CanonError("unsupported_syntax", "閉じていない文字列、または不正な文字列です")
            raise CanonError("unsupported_syntax", "問いを字句に分けられませんでした")
        kind = m.lastgroup
        s = m.group()
        pos = m.end()
        if kind == "comment":
            continue  # 捨てる（直後の改行は次の code に残る）
        if kind in ("ldq", "lsq"):
            tokens.append(Token("str", _encode(_decode(s[3:-3]))))
        elif kind in ("sdq", "ssq"):
            tokens.append(Token("str", _encode(_decode(s[1:-1]))))
        elif kind == "iri":
            tokens.append(Token("iri", s))
        elif kind == "lt":
            tokens.append(Token("punct", "<"))
        else:  # code
            bad = _BAD_CODE.search(s)
            if bad is not None:
                raise CanonError(
                    "unsupported_syntax",
                    "文字列の外では、ASCII の印字可能文字・空白・改行・タブだけが使えます"
                    "（バックスラッシュ・\\uXXXX・非 ASCII・制御文字は文字列の中だけ）",
                )
            for cm in _CODE_WORD.finditer(s):
                tokens.append(Token(cm.lastgroup or "punct", cm.group()))
        if len(tokens) > max_tokens:
            raise CanonError("too_complex", f"問いが複雑すぎます（字句は {max_tokens} 個まで）")
    depth = 0
    for t in tokens:
        if t.kind == "punct":
            if t.text in "({[":
                depth += 1
                if depth > max_depth:
                    raise CanonError("too_complex", f"括弧の入れ子が深すぎます（{max_depth} 段まで）")
            elif t.text in ")}]":
                depth -= 1
    return Canon(tuple(tokens))
