-- functions/get_user_clearance_level.sql
-- プロジェクトB独自のUC Function。呼び出し元ユーザーの権限レベル
-- （is_admin フラグ + 閲覧可能な department 一覧）を判定し、Agent側の
-- Vector Search filters 組み立て（src/rag_agent/filters.py の build_search_filters）が
-- そのまま使える形で返す。
--
-- 判定基準は、プロジェクトAの governance/abac_policies.sql が実際に作成した
-- classification_department_visible 関数の本体を `databricks functions get` で
-- 実機確認して揃えたもの（2026-07-24時点で実際に確認した本体をREADMEにも転記済み）:
--   (classification != 'restricted' OR IS_ACCOUNT_GROUP_MEMBER('security-admins'))
--   AND (department = 'general' OR IS_ACCOUNT_GROUP_MEMBER('security-admins')
--        OR IS_ACCOUNT_GROUP_MEMBER(CONCAT('dept-', department)))
--
-- classification側の判定（restrictedのみ管理者限定。confidential/internal/publicは
-- department側の条件だけで決まる非対称なルール）は department とは独立な条件なので、
-- この関数では is_admin フラグだけを返し、「is_admin でなければ classification != 'restricted'」
-- という同じ判定を呼び出し側（filters.py）で再現している。単純な大小比較
-- （例: public < internal < confidential < restricted）はプロジェクトAのロジックには
-- 存在しないため、そのような順序関係は実装しないこと。
--
-- department の候補一覧は、プロジェクトAのGoldテーブル（完全修飾名でのみ参照。
-- 書き込みは一切行わない）から DISTINCT で動的に取得する。department の値集合が
-- 将来増減してもこの関数は追従する。
--
-- 前提（未作成でもこの関数自体は失敗しない。IS_ACCOUNT_GROUP_MEMBER は単に false を返す
-- fail-closedな挙動。プロジェクトAの abac_policies.sql と同じ前提）:
--   - security-admins: 管理者グループ
--   - dept-hr / dept-finance / dept-engineering: 部署別グループ
-- 2026-07-24時点でこのワークスペースにはいずれのグループも作成されていないことを実機で
-- 確認済み（`databricks account groups list` が権限エラー、かつ IS_ACCOUNT_GROUP_MEMBER の
-- 直接SQL実行結果で確認）。そのため現状は非管理者ユーザーは department='general' の
-- チャンクしか見えない状態になる。詳細はREADME「事前調査で分かったこと」参照。
--
-- :catalog / :schema はプロジェクトB自身のスキーマ（ジョブパラメータから渡す）。
-- :upstream_gold_table はプロジェクトAのGoldテーブルの完全修飾名（ジョブパラメータから渡す）。

CREATE OR REPLACE FUNCTION IDENTIFIER(:catalog || '.' || :schema || '.get_user_clearance_level')()
RETURNS STRUCT<is_admin: BOOLEAN, visible_departments: ARRAY<STRING>>
COMMENT 'Agent側のVector Search filters組み立て用。プロジェクトAのclassification_department_visibleと同じ判定基準（department側のみ。classification側はis_adminフラグを見て呼び出し側で判定する）。'
RETURN (
  SELECT STRUCT(
    IS_ACCOUNT_GROUP_MEMBER('security-admins') AS is_admin,
    ARRAY_DISTINCT(
      COLLECT_LIST(
        CASE
          WHEN department = 'general'
            OR IS_ACCOUNT_GROUP_MEMBER('security-admins')
            OR IS_ACCOUNT_GROUP_MEMBER(CONCAT('dept-', department))
          THEN department
        END
      )
    ) AS visible_departments
  )
  FROM IDENTIFIER(:upstream_gold_table)
);
