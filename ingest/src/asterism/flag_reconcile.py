# ruff: noqa: RUF001
"""起動時の旗の立て直しの決め方（契約 §1.4・§8.6 D6）。

取り下げの正は、**内側のストアの旗の状態**。``meta.json``（登録簿）は写し。取り下げで、ストアの
旗は外れたが ``meta.json`` の書き込みだけ落ちたとき、起動で ``meta.json`` を正として公開へ戻して
はいけない（取り下げたはずの物が黙って戻る）。逆に、公開へ戻す書き込みの途中で落ちても、起動で
取り下げてはいけない。

決め方（データセットごと。ストアの旗 × ``meta.json``）:

=============  ====================================  =====================================
ストアの旗      ``meta.json``                         する事
=============  ====================================  =====================================
取り下げ        公開（取り下げ済みでない）            ``meta.json`` を取り下げ済みに直す
削除（墓標）    公開済み                              「削除が途中」と出すだけ（消さない）。未公開の meta は何もしない
公開            取り下げ済み                          ``meta.json`` を公開に直す
旗なし          公開（取り下げ済みでない）            旗を立てる（ストアを作り直した・今までどおり）
それ以外        —                                     何もしない
=============  ====================================  =====================================

純粋な関数（:func:`plan`）と、ストアの旗を読む関数（:func:`read_flags`）。直した物は黙って直さず、
呼び手が置いた記録（理由つき）と ``/health`` の件数に出す（:class:`FlagFix`）。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Final

from asterism import substrate

ACTION_RESTORE: Final[str] = "restore-flag"  # 旗なし・meta が公開 → 旗を立てる
ACTION_META_RETRACTED: Final[str] = "meta-retracted"
ACTION_META_PROMOTED: Final[str] = "meta-promoted"
#: 削除が途中で止まっている（墓標が在るのに、登録簿が公開済みのまま残る）。自動では消さない。
ACTION_DELETE_UNFINISHED: Final[str] = "delete-unfinished"


@dataclass(frozen=True)
class StoreFlag:
    status: str | None
    invalidated: bool = False


@dataclass(frozen=True)
class FlagFix:
    dataset_id: str
    action: str
    key: str
    reason: str
    live_graph: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "dataset_id": self.dataset_id,
            "action": self.action,
            "reason": self.reason,
        }


async def read_flags(client: Any) -> dict[str, StoreFlag]:
    """旗のグラフの、鍵ごとの状態（``status`` と取り下げの印）。"""
    data = await client.sparql_select(
        f"SELECT ?c ?p ?o WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ ?c ?p ?o . "
        f"FILTER(?p IN (<{substrate.STATUS_PREDICATE}>, <{substrate.INVALIDATED_PREDICATE}>)) }} }}"
    )
    results: Any = data.get("results", {})
    status: dict[str, str] = {}
    inv: set[str] = set()
    for b in results.get("bindings", []) if isinstance(results, dict) else []:
        c = str(b["c"]["value"])
        if b["p"]["value"] == substrate.STATUS_PREDICATE:
            status[c] = str(b["o"]["value"])
        else:
            inv.add(c)
    return {c: StoreFlag(status.get(c), c in inv) for c in set(status) | inv}


def _retired(flag: StoreFlag | None) -> bool:
    return flag is not None and (
        flag.status in (substrate.STATUS_RETRACTED, substrate.STATUS_DELETED)
        or (flag.invalidated and flag.status != substrate.STATUS_PROMOTED)
    )


def plan(metas: Iterable[dict[str, Any]], flags: dict[str, StoreFlag]) -> list[FlagFix]:
    """登録簿の各データセットについて、起動時に直す物を決める。"""
    out: list[FlagFix] = []
    for meta in metas:
        if meta.get("is_shared_vocab"):
            continue  # 共有の言葉は canonical ではない
        did = str(meta.get("id") or "")
        if not did:
            continue
        key = str(meta.get("canonical_graph") or substrate.canonical_graph_iri(did))
        flag = flags.get(key)
        meta_promoted = bool(meta.get("promoted"))
        meta_retracted = meta.get("status") == "retracted"
        if flag is not None and flag.status == substrate.STATUS_DELETED:
            # 起動は登録簿を消さない（人のいない場面・ファイルを消す事は戻せない・墓標が在る限り
            # 外側は答えない）。墓標が在り、かつ meta.json が公開済みの物だけ「削除が途中」と出す。
            # 未公開の meta.json（同じ ID で取り込み直した下書き）には何もしない。墓標は消さない。
            if meta_promoted:
                out.append(
                    FlagFix(
                        did,
                        ACTION_DELETE_UNFINISHED,
                        key,
                        "削除が途中で止まっています（ストアに墓標が在り、登録簿は公開済みのまま）。"
                        "続きの削除を押して終えてください（自動では消しません）",
                    )
                )
        elif _retired(flag):
            if meta_promoted and not meta_retracted:
                out.append(
                    FlagFix(
                        did,
                        ACTION_META_RETRACTED,
                        key,
                        "ストアの旗は取り下げ済み。meta.json を取り下げ済みに直した"
                        "（公開へ戻さない）",
                    )
                )
        elif flag is not None and flag.status == substrate.STATUS_PROMOTED and meta_retracted:
            out.append(
                FlagFix(
                    did,
                    ACTION_META_PROMOTED,
                    key,
                    "ストアの旗は公開。meta.json を公開に直した（取り下げない）",
                )
            )
        elif meta_promoted and not meta_retracted:
            # 旗が無い（作り直した）か、旗は公開で meta も公開: 今までどおり meta の版へ旗を揃える
            # （データの入れ替えの途中で落ちたとき、旗が古い版を指したままになる穴を、起動が直す）
            out.append(
                FlagFix(
                    did,
                    ACTION_RESTORE,
                    key,
                    "ストアに旗が無かったので、meta.json から立て直した",
                    live_graph=meta.get("live_graph"),
                )
            )
    return out
