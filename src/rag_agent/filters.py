"""AI Search Index の filters を組み立てる純粋関数（pyspark非依存）。

判定ロジックは、プロジェクトAの governance/abac_policies.sql が実際にデプロイした
classification_department_visible 関数の本体を `databricks functions get` で実機確認して
揃えたもの（2026-07-24時点。README「事前調査で分かったこと」参照）:

    (classification != 'restricted' OR IS_ACCOUNT_GROUP_MEMBER('security-admins'))
    AND (department = 'general' OR IS_ACCOUNT_GROUP_MEMBER('security-admins')
         OR IS_ACCOUNT_GROUP_MEMBER(CONCAT('dept-', department)))

この2条件はANDで独立しているため、AI Search の filters（複数キーはAND結合される。
実機で `query_index(filters_json=...)` を用いて確認済み）へは以下のように素直に分解できる:
  - is_admin なら絞り込みなし（フィルタ辞書は空）
  - is_admin でなければ:
      - classification NOT IN ('restricted')
      - department IN (visible_departments)

★注意: classification には public/internal/confidential/restricted の4値があるが、
このロジックには単純な大小関係（例: public < internal < confidential < restricted）は
存在しない。restricted **だけ**が department 条件とは独立に管理者限定になる特別な値で、
confidential は department 条件だけで決まる（他の値と同列）。ここを推測で
大小比較ロジックに置き換えないこと。
"""
from __future__ import annotations

RESTRICTED_CLASSIFICATION = "restricted"
GENERAL_DEPARTMENT = "general"


def build_search_filters(is_admin: bool, visible_departments: list[str]) -> dict:
    """AI Search Index の query_index(filters_json=...) にそのまま渡せる辞書を返す。

    is_admin=True の場合は空辞書（絞り込みなし = 全チャンクが検索対象）を返す。
    これは classification_department_visible が
    `IS_ACCOUNT_GROUP_MEMBER('security-admins')` の場合に両条件とも無条件でtrueになる
    のと同じ挙動。
    """
    if is_admin:
        return {}

    departments = sorted(set(visible_departments) | {GENERAL_DEPARTMENT})
    return {
        "department": departments,
        "classification NOT": RESTRICTED_CLASSIFICATION,
    }
