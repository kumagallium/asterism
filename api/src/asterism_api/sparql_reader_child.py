# ruff: noqa: E501
"""公開データを読む問いを、別のプロセスで読む小さな子（ADR ``proposal-confirmation-model.md`` §14.1）。

``python -I -m asterism_api.sparql_reader_child`` で起こし、**標準入出力で 1 行ずつ**やり取りする
（1 行 = 1 つの JSON）。親は ``outer_door`` の読み手の集まり（``ReaderSet``）。

* 起動したら ``{"ready": true}`` を 1 行返す（rdflib の読み込みと文法の組み立てを済ませたあと）
* 親 → 子: ``{"id": n, "q": "<SPARQL の文>"}`` または ``{"id": n, "op": "canary"}``
* 子 → 親: 読めたら ``{"id": n, "ok": true, "kind": …, "service": …, "d": […], "n": […]}``。
  読めなければ ``{"id": n, "ok": false, "err": "syntax|recursion|too_complex|shape|fault"}``
  （木は運ばない。**素の値だけ**。例外の文字列も運ばない）

子が守る事:

* **アプリの秘密・ストアの在りか・鍵を受け取らない**（環境は親が絞って渡す。この部品は ``os.environ`` を読まない）。
  ネットワークもファイルも使わない（読むだけ）。問いの文字列を標準入力から受け取り、素の値を標準出力へ返すだけ
* 同時に 1 本だけ読む（rdflib の読みはスレッドをまたいで安全でない。子の中は直列）
* 親が終わったら終わる: 標準入力が閉じたら終わる。さらに親の PID が変わったら（SIGKILL で標準入力が閉じない
  形が在っても）0.5 秒おきの見張りで終わる
* ``outer_door`` を import しない（fastapi・httpx を引き込まない）。子 1 つのメモリ・起動を小さく保つ
"""

from __future__ import annotations

import json
import os
import sys
import threading
from typing import Any, Final

#: 再帰の深い読みが落ちないように、専用のスレッドに大きいスタックと再帰の上限を与える（親の読み専用スレッドと同じ値）
STACK_BYTES: Final[int] = 256 * 1024 * 1024
RECURSION_LIMIT: Final[int] = 20_000
#: 親が居なくなったかを見る間隔（秒）。SIGKILL でも、子が残るのはこの間隔＋読み中の 1 本の間だけ
WATCH_INTERVAL_S: Final[float] = 0.5

KIND_OF: Final[dict[str, str]] = {
    "SelectQuery": "select",
    "AskQuery": "ask",
    "ConstructQuery": "construct",
    "DescribeQuery": "describe",
}

#: 壊れの見張り用の、いつでも読める問い（4 つの形）。親の ``_ReadGuard.CANARIES`` と同じ
CANARIES: Final[tuple[str, ...]] = (
    "SELECT ?s (COUNT(?o) AS ?n) WHERE { ?s <http://e/p> ?o . FILTER(?o > 3) "
    "OPTIONAL { ?s ?q ?z } } GROUP BY ?s ORDER BY ?n LIMIT 1",
    "ASK { ?s a <http://e/x> . FILTER(?s != <http://e/y>) }",
    "CONSTRUCT { ?s <http://e/p> ?o } WHERE { GRAPH ?g { ?s ?p ?o } }",
    "DESCRIBE <http://e/x>",
)


class TooComplex(Exception):
    """木が大きすぎる（病的な入力の保険）。"""


def walk_parts(node: object, found: set[str]) -> None:
    """読み手が作った木を全部歩いて、部品の名前を集める（入れ子・EXISTS・部分問いの中も）。"""
    from rdflib.plugins.sparql.parserutils import CompValue

    stack: list[object] = [node]
    seen = 0
    while stack:
        n = stack.pop()
        seen += 1
        if seen > 2_000_000:
            raise TooComplex
        if isinstance(n, CompValue):
            found.add(n.name)
            stack.extend(n.values())
        elif isinstance(n, dict):
            stack.extend(n.values())
        elif isinstance(n, (list, tuple, set, frozenset)):
            stack.extend(n)
        elif hasattr(n, "asList"):
            stack.extend(n.asList())


def summarize(parsed: Any) -> dict[str, Any]:
    """木から、戸口が使う物だけを素の値で取り出す（種類・``SERVICE`` の有無・足した ``FROM``／``FROM NAMED``）。"""
    found: set[str] = set()
    walk_parts(parsed, found)
    form = parsed[1]
    kind = KIND_OF.get(getattr(form, "name", ""))
    got = form["datasetClause"] if "datasetClause" in form else []  # noqa: SIM401  CompValue.get は別物
    return {
        "kind": kind,
        "service": "ServiceGraphPattern" in found,
        "d": [str(c["default"]) for c in got if "default" in c],
        "n": [str(c["named"]) for c in got if "named" in c],
    }


def handle(req: dict[str, Any]) -> dict[str, Any]:
    """1 つの要求に答える。例外は種類の語にだけ変える（文字列は返さない）。"""
    import pyparsing
    from rdflib.plugins.sparql.parser import parseQuery

    rid = req.get("id")
    if req.get("op") == "canary":
        try:
            for q in CANARIES:
                parseQuery(q)
        except Exception:
            return {"id": rid, "ok": False, "err": "fault"}
        return {"id": rid, "ok": True}
    text = req.get("q")
    if not isinstance(text, str):
        return {"id": rid, "ok": False, "err": "fault"}
    try:
        parsed = parseQuery(text)
    except RecursionError:
        return {"id": rid, "ok": False, "err": "recursion"}
    except pyparsing.ParseBaseException:
        return {"id": rid, "ok": False, "err": "syntax"}
    except Exception:
        return {"id": rid, "ok": False, "err": "fault"}
    try:
        out = summarize(parsed)
    except TooComplex:
        return {"id": rid, "ok": False, "err": "too_complex"}
    except RecursionError:
        return {"id": rid, "ok": False, "err": "recursion"}
    except Exception:
        return {"id": rid, "ok": False, "err": "shape"}
    return {"id": rid, "ok": True, **out}


def _watch_parent(ppid: int) -> None:
    import time

    while True:
        time.sleep(WATCH_INTERVAL_S)
        if os.getppid() != ppid:
            os._exit(0)


def _serve(stdin: Any, out: Any) -> None:
    # 文法を組み立てる（最初の読みの遅さを、起動に寄せる）。読めなければ ready を返さず終わる
    from rdflib.plugins.sparql.parser import parseQuery

    parseQuery(CANARIES[0])

    def send(msg: dict[str, Any]) -> None:
        out.write(json.dumps(msg, ensure_ascii=True, separators=(",", ":")) + "\n")
        out.flush()

    send({"ready": True})
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            if not isinstance(req, dict):
                raise ValueError
        except ValueError:
            send({"id": None, "ok": False, "err": "fault"})
            continue
        send(handle(req))


def _lower_priority() -> None:
    """``argv[1]`` が在れば、その分だけ優先度を下げる（外の呼び手用の子。CPU が少ない機械で、外の重い読みが、
    中の呼び手の読み・親のイベントループから CPU を奪わないように）。Windows など無ければ何もしない。"""
    try:
        if len(sys.argv) > 1:
            os.nice(int(sys.argv[1]))
    except (AttributeError, OSError, ValueError):
        pass


def main() -> int:
    ppid = os.getppid()
    _lower_priority()
    # 応答用の出口を複製して、標準出力は標準エラー（親は捨てる）へ向ける。読み手が何か出力しても、
    # 応答の行を壊さない
    out = os.fdopen(os.dup(1), "w", encoding="ascii", newline="\n")
    os.dup2(2, 1)
    stdin = os.fdopen(os.dup(0), "r", encoding="utf-8", newline="\n")
    sys.setrecursionlimit(RECURSION_LIMIT)
    threading.Thread(target=_watch_parent, args=(ppid,), daemon=True).start()
    result: list[int] = [1]

    def run() -> None:
        try:
            _serve(stdin, out)
            result[0] = 0
        except (BrokenPipeError, OSError):
            result[0] = 0  # 親が閉じた
        except Exception:
            result[0] = 1

    threading.stack_size(STACK_BYTES)
    t = threading.Thread(target=run, name="reader-child")
    t.start()
    t.join()
    return result[0]


if __name__ == "__main__":
    sys.exit(main())
