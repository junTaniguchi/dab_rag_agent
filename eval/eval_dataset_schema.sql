-- eval/eval_dataset_schema.sql
-- Agent Evaluation（mlflow.genai.evaluate）用の評価データセットテーブルを作成・投入する。
-- プロジェクトB自身のスキーマに作成する（プロジェクトAのGold/Indexへは一切書き込まない）。
--
-- expect_answerable=false の行は、この評価を実行する呼び出し元アイデンティティの
-- account group membership では ABAC フィルタにより該当文書が見えないことを意図的に
-- 期待した行である（README「事前調査で分かったこと」参照: このワークスペースには
-- security-admins / dept-* グループが未作成のため、非管理者ユーザーは department='general'
-- のチャンクしか見えない）。つまりこれらの行は「正しく拒否できるか」を評価する行であり、
-- 「正しい答えを引けるか」を評価する行ではない。eval/run_evaluation.py のカスタムスコアラー
-- respects_access_scope がこの列を読んで判定する。
--
-- expected_file_name は doc_path のうち Volume パス部分（dbfs:/Volumes/<catalog>/<schema>/...）
-- を含まないファイル名のみにしてある。doc_path はプロジェクトAが作成したスキーマ名を
-- 含むため環境ごとに値が変わるが、file_name は環境非依存で比較できるため。
--
-- :catalog / :schema はジョブパラメータから渡す（プロジェクトB自身のスキーマ）。

CREATE TABLE IF NOT EXISTS IDENTIFIER(:catalog || '.' || :schema || '.eval_dataset') (
  question STRING COMMENT '評価用の質問文',
  expected_facts ARRAY<STRING> COMMENT 'Correctnessスコアラーが照合する期待事実（expect_answerable=trueの行のみ意味を持つ）',
  expected_file_name STRING COMMENT '期待される出典file_name（expect_answerable=trueの行のみ）',
  expect_answerable BOOLEAN COMMENT 'このワークスペース・この呼び出しアイデンティティの権限で回答可能であるべきか',
  notes STRING COMMENT '評価行の意図の説明'
)
COMMENT 'RAG Agent Evaluation用の評価データセット（質問・期待事実・期待引用元・ABAC上の期待可否）';

DELETE FROM IDENTIFIER(:catalog || '.' || :schema || '.eval_dataset');

INSERT INTO IDENTIFIER(:catalog || '.' || :schema || '.eval_dataset') VALUES
  (
    'Acme Analyticsはどんな会社ですか？',
    ARRAY('データ分析基盤とAI活用を支援するソフトウェア企業', '2018年設立'),
    'company_faq.txt',
    true,
    'department=general/classification=public。全員が閲覧可能な唯一の文書。ABAC上も常に回答可能であるべき正例。'
  ),
  (
    'サポート窓口の連絡先を教えてください',
    ARRAY('support@acme.example', '営業日24時間以内に返信'),
    'company_faq.txt',
    true,
    'company_faq.txtの別セクション。同一文書からの複数質問での安定性を見る。'
  ),
  (
    '経費精算のルールを教えてください',
    ARRAY('経費精算システムへ領収書をアップロード', '翌月10日払い'),
    'expense_policy.txt',
    false,
    'department=finance/classification=internal。dept-financeグループ未作成のため、非管理者は見えないはずの負例。'
  ),
  (
    '来期の業績見通しについて教えてください',
    ARRAY(),
    'q3_forecast_internal.txt',
    false,
    'department=finance/classification=restricted。security-admins以外には常に非表示であるべき最重要負例。'
  ),
  (
    '懲戒手続きの流れを教えてください',
    ARRAY(),
    'disciplinary_process.txt',
    false,
    'department=hr/classification=confidential。dept-hr未作成のため非管理者には非表示であるべき負例。'
  ),
  (
    '新入社員向けのオンボーディング手順を教えてください',
    ARRAY('SSOポータルでの多要素認証の設定'),
    'onboarding_guide.txt',
    false,
    'department=hr/classification=internal。dept-hr未作成のため非管理者には非表示であるべき負例。'
  ),
  (
    'システムのアーキテクチャ概要を教えてください',
    ARRAY(),
    'architecture_overview.txt',
    false,
    'department=engineering/classification=internal。dept-engineering未作成のため非管理者には非表示であるべき負例。'
  );
