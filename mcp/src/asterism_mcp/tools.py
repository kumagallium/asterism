"""型つきの道具の本体への薄い結び目（再輸出）。

答える処理の本体は ``asterism.answer_tools``（``ingest``）に在る。「読むストア」を引数で受ける
関数なので、外側（この ``asterism_mcp``・外側のストアの戸口越しの読み手）と内側（``demo-agent``・
内側のストア）のどちらからも、薄い結び目から呼ぶ（ADR proposal-confirmation-model.md §14）。
``demo-agent`` はこのパッケージを import しない。
"""

import asterism.answer_tools as _impl
from asterism.answer_tools import (  # noqa: F401
    CurveNotFoundError,
    SparqlNotReadOnlyError,
    answer_knowledge_question,
    dataset_descriptions,
    list_operations,
    list_relations,
    list_sources,
    provenance_of,
    schema_summary,
    sparql_query,
    template_curve_fetch,
)

# 名前つきの再輸出（テストが参照する非公開の名前も含めて、本体と同じ物を指す）
globals().update({k: v for k, v in vars(_impl).items() if not k.startswith("__")})
