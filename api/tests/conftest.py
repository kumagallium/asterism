"""api のテストの共通の fixture。"""

import os

from tests.outer_real import real_pair

# 実行時の見張り（外側へ写す小さいグラフへ、印の関数を通らずに書く製品の書き手を見つける）
os.environ.setdefault("ASTERISM_ASSERT_OUTER_MARKS", "1")

__all__ = ["real_pair"]
