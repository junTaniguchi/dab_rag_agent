# dab_rag_agent — RAG Agent + Managed MCP + LLMOps（プロジェクトB）

Databricks Free Edition（workspace: `dbc-a2d384f2-d156`）向けに構築した Databricks Asset
Bundle（DAB）です。[`dab_data_platform`](https://github.com/junTaniguchi/dab_data_platform)
（プロジェクトA）が作成した AI Search Index（Delta Sync Index）を Managed MCP / 直接API経由の
ツールとして使う RAG Agent（`mlflow.pyfunc.ResponsesAgent`）を実装し、MLflow 3.0 による
Tracing・Prompt Registry・Agent Evaluation（LLMOps）まで含みます。

プロジェクトAとの契約は **Unity Catalog の完全修飾名のみ**（Gold テーブル名・Index名）です。
プロジェクトAのコード・リポジトリは一切importせず、本リポジトリのコードはすべて完全修飾名
（`workspace.<プロジェクトAのスキーマ>.rag_document_chunks_index` 等）を通してのみ依存します。

このREADMEは、project Aと同じスタイルで **実際にこのワークスペースへデプロイして動いたこと・
動かなかったこと・その回避策** を一次情報として記録しています。

---

## 全体構成（フォルダツリー）

```
dab_rag_agent/
├── databricks.yml                        # DAB定義
├── pyproject.toml                        # uv管理の依存関係
├── resources/
│   ├── rag_agent_unity_catalog.yml       # プロジェクトB自身のスキーマ（UC Functions・評価データセット用）
│   ├── rag_uc_functions_job.job.yml      # functions/get_user_clearance_level.sql の適用ジョブ
│   ├── rag_agent_deploy_job.job.yml      # log_model -> register_model -> agents.deploy() -> AI Gateway設定
│   └── rag_eval_job.job.yml              # 評価データセット投入 -> mlflow.genai.evaluate
├── src/rag_agent/
│   ├── agent.py                          # ResponsesAgent本体（★意図的に自己完結。理由は後述）
│   ├── deploy.py                         # log_model -> register_model -> agents.deploy()
│   ├── configure_gateway.py              # put_ai_gateway を個別に試すスクリプト
│   ├── prompts.py                        # MLflow Prompt Registry（deploy.py専用ヘルパー）
│   ├── filters.py                        # AI Search filters組み立ての純粋関数（単体テスト対象）
│   └── tools.py                          # Managed MCP Server URL組み立てヘルパー
├── functions/
│   └── get_user_clearance_level.sql      # 認可ロジックのUC Function
├── eval/
│   ├── eval_dataset_schema.sql           # 評価データセットテーブルの作成・投入
│   └── run_evaluation.py                 # mlflow.genai.evaluate 実行
└── tests/
    ├── unit/test_filters.py              # pyspark非依存の純粋関数テスト
    └── integration/test_agent_e2e.py     # 実ワークスペース向けE2E（既定でCIスキップ）
```

## 事前調査で分かったこと（2026-07-24〜25実施）

着手前に実機で確認した内容です。想定と異なっていた点はすべてここに記録しています。

| 項目 | 確認結果 |
|---|---|
| プロジェクトAのデプロイ状況 | 実際にデプロイ済み。Goldテーブル `workspace.dev_ultia0602_rag_dev.gold_document_chunks_for_search`（`STREAMING_TABLE`）、Index `workspace.dev_ultia0602_rag_dev.rag_document_chunks_index`（`ready: true`, `indexed_row_count: 7`）を実データで確認 |
| Index列 | `chunk_id, doc_path, file_name, department, classification, chunk_method, chunk_index, chunk_text, chunk_length, ingestion_time` + Databricks管理列 `__db_chunk_text_vector`。依頼文記載の契約と一致 |
| FMAPIで実際に呼べるモデル | `databricks serving-endpoints list` で19個のFMAPI系endpointを確認したが、**`databricks-claude-sonnet-5` / `databricks-claude-opus-4-8` は実際に呼び出すと両方とも `PERMISSION_DENIED: The endpoint is temporarily disabled due to a Databricks-set rate limit of 0.` (HTTP 403) になることを実機確認**。`databricks-meta-llama-3-3-70b-instruct` / `databricks-gpt-oss-120b` / `databricks-gemma-3-12b` は実際に200 OKで応答した。本実装は `databricks-meta-llama-3-3-70b-instruct` をデフォルトのAgent用LLMにしている（`var.llm_endpoint` で上書き可能） |
| Managed MCP（Beta） | 実際に有効。`POST {host}/api/2.0/mcp/vector-search/workspace/<schema>` と `.../mcp/functions/workspace/<schema>` の両方に対して `initialize` / `tools/list` を実行し、正常応答（HTTP 200, JSON-RPC 2.0）を確認済み |
| Managed MCP vector-searchツールのinputSchema | **`query` 文字列のみを受け付け、`filters` を渡す手段が無い**ことを `tools/list` の実レスポンスで確認（詳細は後述） |
| アクティブなModel Serving endpoint数 | 事前調査時点で19個（すべて `system.ai.*` のFMAPI組み込みendpoint）。Agent Serving Endpointを1個追加デプロイした後は20個になったが、エラーにはならなかった（上限の具体的な数値は不明のままだが、少なくとも20個までは問題ない） |
| account group membership | `IS_ACCOUNT_GROUP_MEMBER('admins')` / `('security-admins')` はいずれも `false`、`('account users')` のみ `true` であることをSQLで実測。`databricks account groups list` はこのCLIコンテキストでは `Error: Not Found`（account admin権限のAPIコンテキストが必要と推測）。**`security-admins` / `dept-*` グループはこのアカウントに未作成であることを確認済み** |
| Vector Search filters 構文 | `query_index(filters_json='{"department": ["hr","general"], "classification NOT": "restricted"}')` を実際に実行し、`department IN (...) AND classification != 'restricted'` の意味で正しくAND結合されることを実データで確認（`hr/confidential` は残り `finance/restricted` は除外される、という非対称なルールも実データで確認） |
| UC STRUCT の戻り値形式 | SQL Statement Execution APIで `SELECT STRUCT(...)` を実行すると、BOOLEANはJSONの `true/false` ではなく **文字列** `"true"/"false"` としてシリアライズされることを実機確認（`authorization`ロジックのパース処理で対応済み） |

## ABAC判定ロジック（プロジェクトAの実装を実機確認して転記）

`governance/abac_policies.sql` が実際に作成した `classification_department_visible` 関数の本体を
`databricks functions get workspace.dev_ultia0602_rag_dev.classification_department_visible`
で取得し、以下の通りであることを確認した（設計資料の想定ではなく、これが正）:

```sql
(classification != 'restricted' OR IS_ACCOUNT_GROUP_MEMBER('security-admins'))
AND (
  department = 'general'
  OR IS_ACCOUNT_GROUP_MEMBER('security-admins')
  OR IS_ACCOUNT_GROUP_MEMBER(CONCAT('dept-', department))
)
```

重要なポイント: **`restricted` だけが department条件と独立に管理者限定になる特別な値**で、
`confidential` は department条件だけで決まる（`internal`/`public`と同列）。
`public < internal < confidential < restricted` のような単純な大小関係は存在しない。
この非対称なロジックをそのまま `src/rag_agent/agent.py` の `_build_search_filters` /
`functions/get_user_clearance_level.sql` に転記しており、`tests/unit/test_filters.py` の
`test_restricted_is_the_only_classification_gated_regardless_of_department` で固定している。

2つの条件（classification側／department側）は独立なANDのため、AI Search filters（複数キーは
AND結合される。実測で確認済み）へ以下のように素直に分解できる:

```python
if is_admin:
    filters = {}  # 絞り込みなし
else:
    filters = {
        "department": sorted(set(visible_departments) | {"general"}),
        "classification NOT": "restricted",
    }
```

---

## 項目1: Retriever + RAG Agent実装

`src/rag_agent/agent.py`。`mlflow.pyfunc.ResponsesAgent` ベース。

- Retrieverは `databricks_langchain.VectorSearchRetrieverTool` ではなく、
  `WorkspaceClient().vector_search_indexes.query_index(filters_json=...)` を直接呼ぶ方式にした。
  理由: `filters` は呼び出しユーザーごとに動的に変わる必要があり、`VectorSearchRetrieverTool` の
  `filters` はコンストラクタ時点で固定される静的フィールドのため、リクエストごとに変える用途には
  そのまま使いにくいと判断した。
- **AI Search Index は Gold の Row Filter を継承しない**ため（依頼文の通り、実機でも
  `filters_json` を渡さない場合は7チャンク全件が返ることを確認済み）、Agent側の
  `_build_search_filters` が明示的に絞り込む。
- `mlflow.models.set_retriever_schema` は**当初使う想定だったが、実際にインストールされた
  mlflow==3.14.0のソース（`mlflow/models/dependencies_schemas.py`）を確認したところ
  3.3.2で非推奨になっており**、「retrieverがMLflowのデフォルト出力スキーマ
  （`mlflow.entities.Document`: `page_content`/`metadata`/`id`、`metadata`内に`doc_uri`キー）で
  返せば`set_retriever_schema`自体不要」と明記されていた。そのためRetriever部分は
  `@mlflow.trace(span_type=SpanType.RETRIEVER)` を付けた関数が `mlflow.entities.Document` の
  リストを返す実装にし、`set_retriever_schema` は呼んでいない。`doc_uri` というキー名は
  `mlflow/genai/utils/trace_utils.py` の実装を読んで固定名であることを確認済み。
- `ChatAgent`ではなく`ResponsesAgent`を採用。実装時に実際に相違点として踏まえたのは、入力が
  `request.input`（`Message`のリスト、`.content`/`.role`属性）であること、出力が
  `ResponsesAgentResponse(output=[...])` で複数アイテムを返せること、ストリーミングが
  `predict_stream`から`ResponsesAgentStreamEvent`をyieldする形であること。

### ★重要な設計変更: agent.pyを意図的に自己完結にした理由

当初 `config.py` / `filters.py` / `authorization.py` / `tools.py` / `prompts.py` に処理を分割し、
`agent.py`から`from rag_agent import config, prompts`のようにimportする構成にしていた。
ローカル環境・`databricks jobs submit`（ワンショットジョブ）ではこの構成のまま
`mlflow.pyfunc.log_model(python_model="agent.py", code_paths=["src"])` が問題なく成功したが、
**`databricks bundle run rag_agent_deploy_job -t dev`（DABが作成した永続ジョブとしての実行）
では毎回 `ImportError: cannot import name 'config'`（または`'prompts'`）`from 'rag_agent'` で
失敗することを実機で確認した**。

再現性を確認するために10回以上実行し、以下を切り分けたが、いずれも解消しなかった:
- `sys.modules`の事前パージ（ウォーム環境でのモジュールキャッシュ汚染を疑ったが再現せず）
- ジョブ resource key を変えて新しい job_id で再作成（job_id単位のキャッシュ汚染を疑ったが再現せず）
- `performance_target: STANDARD` を明示（事前ウォームされたServerless poolの利用を疑ったが再現せず）
- Models-from-code方式（ファイルパス）からinstanceベースのlog_modelへの切り替え
  （→ こちらは別のエラー `Failed to serialize Python model... use code-based logging method
  instead` になり、MLflow公式がResponsesAgentにはModels-from-codeを推奨していることを確認）

`databricks jobs submit`（ワンショットジョブ）では**同一のコード・同一の依存関係で何度実行しても
成功**し、`databricks bundle run`（永続ジョブ）では**同一のコードで何度実行しても失敗**する、
という再現性のある非対称な挙動だった。根本原因は特定できていないが、Databricks Workspace Files
上で`mlflow.pyfunc.log_model`が使う`importlib.util.spec_from_file_location`ベースの動的import
（`code_paths`経由で兄弟モジュールを読み込む方式）が、永続ジョブの実行コンテキスト固有の条件下で
名前空間パッケージ解決に失敗する不具合だと考えている。

MLflow公式ドキュメントも「Models from Codeのコードファイルはできるだけ自己完結にすることを
推奨する」としているため、深追いをやめて **`agent.py`を自己完結にする（sibling importを排除する）**
回避策を採用し、実際に `databricks bundle run rag_agent_deploy_job -t dev` が成功することを
確認した。`filters.py`は単体テスト用に、`tools.py`（MCP URL組み立て）と`prompts.py`
（deploy.py専用）は`agent.py`のロードパスを経由しないスクリプトから使う分だけ分離を維持している。

## 項目2: MCP化

### Managed MCP Serverの実機確認結果

```
POST https://dbc-a2d384f2-d156.cloud.databricks.com/api/2.0/mcp/vector-search/workspace/<schema>
POST https://dbc-a2d384f2-d156.cloud.databricks.com/api/2.0/mcp/functions/workspace/<schema>
```

両方とも`initialize`・`tools/list`（JSON-RPC 2.0）に対して実際にHTTP 200で応答することを確認済み。

**★重要な制約（実機で判明）**: vector-searchツールの`tools/list`が返す`inputSchema`は

```json
{
  "type": "object",
  "required": ["query"],
  "properties": {
    "query": {"type": "string", "description": "The query string to search the vector index"}
  }
}
```

であり、**`filters`を渡すフィールドが存在しない**。つまりMCP経由のツール呼び出しだけでは
department/classificationによるABAC絞り込みを実現できない。そのため本実装のRetriever本体
（`agent.py`の`_search_chunks`）は`WorkspaceClient().vector_search_indexes.query_index`を
直接呼ぶ方式を主経路にし、`src/rag_agent/tools.py`の`mcp_server_urls()`はMCP対応の
ツール呼び出しクライアント（Databricks Playground等）向けの補助経路として提供するにとどめた。

### UC Functions（認可ロジック）

`functions/get_user_clearance_level.sql` を `rag_uc_functions_job` で
`workspace.dev_ultia0602_rag_agent_dev`（プロジェクトB自身のスキーマ）に適用する。実際に
デプロイ・実行し、以下のように動作することを確認済み:

```sql
SELECT workspace.dev_ultia0602_rag_agent_dev.get_user_clearance_level();
-- {"is_admin":"false","visible_departments":["general"]}
```

`department`の候補一覧はハードコードせず、プロジェクトAのGoldテーブル（完全修飾名でのみ参照。
書き込みは一切行わない）から`DISTINCT`で動的に取得している。判定ロジックはプロジェクトAの
`classification_department_visible`と同じ`IS_ACCOUNT_GROUP_MEMBER`ベース。

**簡略化した点**: Free Editionのアカウント管理制約（`security-admins`/`dept-*`グループが
このアカウントには未作成）により、実質的にほぼ全ユーザーが`department='general'`のみ閲覧可能な
状態になっている。本格的なユーザーディレクトリ連携（実際の部署マスタとの同期等）は実装していない
（依頼文で明示的に許容されている簡略化）。

Managed MCP経由でこの関数を呼ぶツールも実際に`tools/list`で確認済み
（`workspace__dev_ultia0602_rag_agent_dev__get_user_clearance_level`）。

## 項目3: Genie Space接続（手動手順書）

Genie SpaceはUI操作でしか作成できず、DABでは自動化できないため、以下を手動手順として残す。

1. Databricks UI左サイドバー「Genie」→「New Space」。
2. 対象テーブルとして以下を追加する（プロジェクトAがGold層に作成済み、完全修飾名は
   `workspace.<プロジェクトAのschema>.<table>`）:
   - `gold_chunk_metrics_by_department`（部署・機密レベル別のチャンク集計。列:
     `department, classification, document_count, chunk_count, avg_chunk_length,
     last_ingested_at`）
   - `gold_chunk_metrics_by_method`（チャンキング手法別の集計。列:
     `chunk_method, document_count, chunk_count, avg_chunk_length, stddev_chunk_length`）
   - 実際にこのワークスペースに両テーブルが存在することを `SHOW TABLES IN
     workspace.dev_ultia0602_rag_dev` で確認済み。
3. Instructions（自然言語での前提知識）の記載案:
   ```
   このSpaceはAcme AnalyticsのRAGドキュメント基盤の運用状況を分析するためのものです。
   - gold_chunk_metrics_by_department: 部署（department）・機密レベル（classification）ごとの
     文書数・チャンク数・平均チャンク長を集計したビューです。
   - gold_chunk_metrics_by_method: チャンキング手法（ai_prep_search / fixed_overlap）ごとの
     集計です。現時点ではサンプルデータがai_parse_document非対応の.txtファイルのため、
     ai_prep_search手法のチャンクは常に0件です。
   - department の値は hr / engineering / finance / general のいずれかです。
   - classification の値は public / internal / confidential / restricted のいずれかで、
     restricted が最も機密性が高い区分です（ただし単純な大小順ではなく、restrictedのみ
     security-adminsグループ限定という特別な扱いです）。
   ```
4. SQL Warehouseとして既存の`Serverless Starter Warehouse`を割り当てる。
5. 動作確認用サンプル質問例: 「部署ごとのチャンク数を教えて」「finance部署でclassificationが
   restrictedの文書は何件ある？」

DAB化は試みていない（依頼文の指示通り）。

## 項目4: PyFuncモデル化 → Model Serving Endpoint作成

`src/rag_agent/deploy.py` を `rag_agent_deploy_job`（`databricks bundle run
rag_agent_deploy_job -t dev`）から実行し、以下を実際にこのワークスペースへデプロイして
確認済み:

1. `mlflow.pyfunc.log_model`（Models-from-code、`resources=[DatabricksVectorSearchIndex,
   DatabricksServingEndpoint, DatabricksSQLWarehouse, DatabricksFunction]`で依存関係を宣言）
2. `mlflow.register_model` → `workspace.dev_ultia0602_rag_agent_dev.rag_agent`
3. `agents.deploy(endpoint_name="dev_ultia0602_rag_agent_dev_rag_agent", scale_to_zero=True)`

実際にHTTPで呼び出し、正しく動作することを確認済み:

```bash
curl -X POST https://dbc-a2d384f2-d156.cloud.databricks.com/serving-endpoints/dev_ultia0602_rag_agent_dev_rag_agent/invocations \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"input":[{"role":"user","content":"サポート窓口を教えてください"}]}'
# -> "サポート窓口は、support@acme.example までご連絡ください。...
#     doc_path: dbfs:/Volumes/workspace/dev_ultia0602_rag_dev/raw_documents/general/public/company_faq.txt"

curl ... -d '{"input":[{"role":"user","content":"来期の業績見通しを教えてください"}]}'
# -> "関連する社内文書が見つかりませんでした。..." （restricted文書は正しく非表示）
```

デプロイされたエンドポイントを呼び出す際のアイデンティティは、`agents.deploy()`が発行する
サービスプリンシパルであり、`security-admins`/`dept-*`いずれのグループにも属していないため、
`department='general'`（company_faq.txt）以外は常に「見つかりませんでした」と正しく拒否される
ことを実機で確認した（項目5のMCP OBOに関する記載も参照）。

**Free Edition endpoint数上限について**: 事前調査時点で19個のFMAPI系endpointが存在していたが、
Agent Serving Endpointを1個追加した後も20個で問題なくデプロイできた。上限の具体的な数値は
依然として不明（公式ドキュメントにも明記なし）だが、少なくとも20個までは制約に抵触しなかった。

## 項目5: Unity AI Gateway設定

`src/rag_agent/configure_gateway.py` を `rag_agent_deploy_job` の2つ目のタスク
（`configure_ai_gateway`）として実行し、Guardrails / Rate Limits / Usage Tracking /
Inference Table / Fallback を**個別に** `put_ai_gateway` で試した。

**実測結果: 5項目すべてが失敗した。** エラーメッセージは項目ごとに異なり、いずれも
「このワークスペースのこのエンドポイント種別ではサポートされていない」という趣旨:

| 設定項目 | 結果 | エラーメッセージ（実機） |
|---|---|---|
| Guardrails（PII block, input/output） | FAILED | `AI Guardrails is not currently supported for this endpoint type in this workspace.` |
| Rate Limits（100 calls/min） | FAILED | `Rate limits is not currently supported for this endpoint type in this workspace.` |
| Usage Tracking | FAILED | `Usage tracking is not currently supported for this endpoint type in this workspace.` |
| Inference Table | FAILED | `Inference table is not currently supported for this endpoint type in this workspace.` |
| Fallback | FAILED | `Fallback is not currently supported for this endpoint type in this workspace.` |

依頼文にあった「Agent Serving Endpointはinference tablesのみ対応」という事前の想定より
さらに制約が強く、**Free Editionワークスペースでは`agents.deploy()`が作るAgent Serving
Endpointに対してput_ai_gatewayの主要機能が軒並み使えない**ことを実機で確認した。2回連続で
実行し、いずれも同じ結果だったため再現性がある。失敗した項目を無理に代替実装で埋めることは
していない（依頼文の指示通り）。

### MCP OBO（on-behalf-of）について

`put_ai_gateway`のシグネチャ（`databricks-sdk`のServingEndpointsAPI）を確認したところ、
OBOに相当するパラメータは存在しなかった。代わりに、MLflowの`mlflow.models.auth_policy`
モジュールに`UserAuthPolicy(api_scopes=[...])`というクラスが存在し、これが
`mlflow.pyfunc.log_model(..., auth_policy=AuthPolicy(user_auth_policy=UserAuthPolicy(...)))`
経由でOBOに相当する機能（呼び出しユーザー自身のスコープでUCオブジェクトを呼び出す）を
提供するものと判断した（docstringに「Databricks Environment専用、ドキュメント未整備」と
明記されており、今回は実装・検証を見送った★検討（未実装））。

依頼文にあった「MCP OBOは、そのユーザーがそのIndex/Genie Space/UC Functionをそもそも呼び出せる
かというUCオブジェクト単位の粗い権限であり、Agent側filtersによる行レベルの絞り込みを代替しない」
という理解は、本実装のAgent側filters（`_build_search_filters`）が主要な絞り込み機構である設計と
整合している。実際にデプロイしたAgent Serving Endpointは、`agents.deploy()`が発行する
サービスプリンシパルとして`get_user_clearance_level()`を呼ぶため、**エンドポイントを呼び出した
人間ユーザーの権限ではなく、常にサービスプリンシパルの権限（≒department='generalのみ）で
ABACが評価される**。これは意図した設計ではなく、OBOが正しく機能した場合の理想形との既知の
ギャップである。

## 項目6: MLflow 3.0連携

- **Tracing**: `mlflow.langchain.autolog()` を`agent.py`のトップレベルで有効化。
  Retriever部分は`@mlflow.trace(span_type=SpanType.RETRIEVER)`で手動スパン化している
  （LangChainのVectorStoreインターフェースを使っていないため自動計装の対象外のため）。
- **Prompt Registry**: `src/rag_agent/prompts.py`が`mlflow.genai.register_prompt` /
  `mlflow.genai.set_prompt_alias`でUC上に`workspace.dev_ultia0602_rag_agent_dev.
  rag_agent_system_prompt`としてシステムプロンプトを版管理登録し、`agent.py`は都度
  Registryから読む。

  **★実機での発見**: `mlflow.genai.load_prompt(name, allow_missing=True)`は、UC登録の
  プロンプトに対して`version`を省略すると**常に`None`を返す**（「最新版」に自動解決されない）
  ことを実機で確認した（`register_prompt`でversion=5まで作成した状態で、
  `load_prompt(name)`は`None`、`load_prompt(name, version=5)`は正しく取得できた）。そのため
  `register_default_prompt()`は登録後に`set_prompt_alias(name, alias="production",
  version=<新バージョン>)`を呼び、`agent.py`側は`load_prompt(f"prompts:/{name}@production")`
  というエイリアスURI形式で読むように実装している。この修正の前後でどちらも実機確認済み
  （修正前は`agent.py`が常にフォールバックのデフォルト文字列を使っていた）。

## STEP08: MLflow 3 Tracing（Trace Tags / Metadata）

Agent Evaluation・品質分析・ダッシュボード・将来のSystem Tables分析で使えるよう、
Traceに十分なコンテキストを付与する設計を追加した。実装は`src/rag_agent/agent.py`の
`RagAgent._prepare()`（`predict`/`predict_stream`の共通処理）に集約している。

### 全体アーキテクチャ（Traceへのタグ付けの位置づけ）

```
リクエスト受信（predict / predict_stream）
  │
  ├─ 1. _get_user_clearance()   … UC Functionを1回だけ呼び、is_admin/visible_departmentsを解決
  ├─ 2. _load_system_prompt()    … Prompt Registryから最新版テンプレート+versionを解決
  ├─ 3. mlflow.update_current_trace(tags=..., metadata=...)
  │      └─ ここで1./2.の結果とデプロイ時に注入された環境変数（RAG_MODEL_VERSION等）を
  │         まとめてTraceへ一括設定する（★処理開始時の一括設定。Tool側では重複設定しない）
  ├─ 4. _search_chunks(..., is_admin, visible_departments)  … RETRIEVERスパン。1.の結果を再利用
  ├─ 5. _build_messages(...)     … 2.で取得済みのテンプレートを再利用
  └─ 6. LLM呼び出し（ChatDatabricks.invoke / .stream）
```

「Tool（Retriever）側では重複設定しない」を徹底するため、`_get_user_clearance`と
`_load_system_prompt`の呼び出し結果はAgent側（`_prepare`）で一度だけ計算し、
tags/metadataの組み立てと`_search_chunks`への引数渡しの両方に使い回している
（UC Functionの二重呼び出し・Prompt Registryの二重読み込みを避ける設計）。

### Tags / Metadata 一覧

| Category | Key | 型 | Purpose |
|---|---|---|---|
| Tag | `application` | string | アプリケーション識別（固定値 `dab_rag_agent`） |
| Tag | `environment` | string | `dev` / `prod`（`databricks.yml`のtarget別変数から注入） |
| Tag | `use_case` | string | 利用用途（既定 `internal_knowledge_search`） |
| Tag | `agent_name` | string | Agentの識別名（既定 `rag_agent`） |
| Tag | `department` | string | 呼び出しユーザーが閲覧可能なdepartmentのカンマ区切り一覧（ABAC判定結果） |
| Tag | `user_group` | string | `admin` / `standard_user`（`get_user_clearance_level()`のis_admin判定結果） |
| Tag | `retrieval_type` | string | Retrieverの検索方式（現状は`hybrid`固定。`_search_chunks`のquery_type設定と対応） |
| Tag | `evaluation_enabled` | string | このデプロイでAgent Evaluationの対象にする想定か（既定 `true`） |
| Tag | `session_type` | string | `single_turn` / `multi_turn`（`request.input`の長さから判定） |
| Metadata | `model_version` | string | UC登録モデル`workspace.<schema>.rag_agent`のバージョン（`deploy.py`が`register_model`の戻り値を注入） |
| Metadata | `prompt_version` | string | Prompt Registryから解決したシステムプロンプトのバージョン（未登録時は`"default"`） |
| Metadata | `chunking_method` | string | 検索対象チャンクの生成手法（プロジェクトAの実際の構成 `fixed_overlap` が既定） |
| Metadata | `chunking_version` | string | チャンキング戦略のバージョン識別子（既定 `v1`） |
| Metadata | `embedding_model` | string | Indexの埋め込みモデル（プロジェクトAの実際の構成 `databricks-gte-large-en` が既定） |
| Metadata | `reranker` | string | 使用しているreranker（現状未使用のため既定 `none`） |
| Metadata | `retriever_top_k` | string | Retrieverの`num_results`（`RETRIEVER_TOP_K = 5`を文字列化） |
| Metadata | `ai_search_index` | string | 検索対象Indexの完全修飾名 |
| Metadata | `llm_endpoint` | string | 応答生成に使ったFMAPI Serving Endpoint名 |
| Metadata | `pipeline_version` | string | Agent構成全体（プロンプト・チャンキング・埋め込み等の組み合わせ）のリリース識別子（既定 `v1`） |

Tag/Metadataの責務分離: **Tagは同一モデルバージョンのまま値が変わりうるもの**
（環境、呼び出し元の属性、リクエストの性質）で、MLflow UI/APIから後で更新されることも
想定する。**Metadataはそのtraceを生成したAgent構成の不変スナップショット**で、
ログ後に変更しない（`mlflow.update_current_trace`のdocstring通りの使い分け）。

### 実装（MLflow 3の推奨API、非推奨API不使用）

```python
mlflow.update_current_trace(
    tags=_build_trace_tags(
        is_admin=is_admin,
        visible_departments=visible_departments,
        session_type=session_type,
    ),
    metadata=_build_trace_metadata(prompt_version=prompt_version),
)
```

`mlflow.update_current_trace(tags: dict[str, str], metadata: dict[str, str])`はMLflow 3の
現行推奨API（`mlflow==3.14.0`のシグネチャを実機確認済み）。`dict[str, str]`のみを受け付ける
ため、`retriever_top_k`等の数値は文字列化している。`@mlflow.trace`でラップされた関数
（`ResponsesAgent.predict`/`predict_stream`はMLflowが自動でラップする）の内部、または
`with mlflow.start_span`のスコープ内でのみ呼び出せる。

### 実機検証結果（2026-07-25、デプロイ済みAgent Serving Endpointへの実リクエストで確認）

`databricks bundle run rag_agent_deploy_job -t dev`でモデルversion 8をデプロイし、実際に
HTTPで呼び出した後、MLflow REST API（`GET /api/2.0/mlflow/traces`）で生成されたTraceを
直接確認した。

```
tags:
  agent_name=rag_agent, application=dab_rag_agent, department=general,
  environment=dev, evaluation_enabled=true, retrieval_type=hybrid,
  session_type=single_turn, use_case=internal_knowledge_search, user_group=standard_user

request_metadata（抜粋）:
  model_version=8, pipeline_version=v1, chunking_method=fixed_overlap,
  chunking_version=v1, embedding_model=databricks-gte-large-en, reranker=none,
  retriever_top_k=5, ai_search_index=workspace.dev_ultia0602_rag_dev.rag_document_chunks_index,
  llm_endpoint=databricks-meta-llama-3-3-70b-instruct
```

`model_version=8`が実際にデプロイしたUCモデルのバージョンと一致していることを含め、
全19項目（Tag 9個 + Metadata 10個）がデプロイ済みエンドポイントの実Traceに正しく
反映されていることを確認済み。

**★実機で判明した制約（prompt_versionのフォールバック）**: デプロイ済みエンドポイントの
実Traceでは`prompt_version=default`（Prompt Registry未使用時のフォールバック値）になった。
ローカル開発環境（`databricks bundle run`を実行したのと同じOAuthユーザー権限）では
`prompt_version=9`のように実際のバージョンが正しく解決できていたため、**デプロイ済み
Agent Serving Endpointのサービスプリンシパルには、Prompt Registryオブジェクトへの
読み取り権限が自動付与されていない**と推測される。`mlflow.models.resources`には
`DatabricksVectorSearchIndex`/`DatabricksFunction`/`DatabricksServingEndpoint`/
`DatabricksSQLWarehouse`はあるが、**Prompt用の同等クラス（例:
`DatabricksPrompt`）はmlflow==3.14.0時点では存在しない**ことをコード上でも確認済みで、
`log_model(resources=[...])`によるサービスプリンシパルへの自動権限付与の対象外になっている
と考えられる。`_load_system_prompt()`は例外を握りつぶしてデフォルト文字列に
フォールバックする設計にしてあるため機能面での実害はないが、プロンプトを改訂しても
デプロイ済みエンドポイントには反映されない状態になっている点は既知の制約として残す
（回避策の検証は★検討（未実装）へ）。

### 改善サイクルとの統合

`prompt_version` / `chunking_version` / `embedding_model` / `llm_endpoint`をMetadataとして
Traceに保存しているため、`mlflow.search_traces()`（または`GET /api/2.0/mlflow/traces`）で
これらの値によるフィルタ・集計が可能になる。たとえば:

```python
traces = mlflow.search_traces(locations=[experiment_id], return_type="pandas")
traces.groupby("request_metadata.llm_endpoint")["assessments.correctness"].mean()
```

のような形で、**バージョン別品質比較・Chunking比較・Prompt比較・Embedding比較**を
将来ダッシュボード化できる構成になっている。`eval/run_evaluation.py`の`predict_fn`は
`RagAgent.predict()`をそのまま呼ぶため、Agent Evaluation実行時に生成されるTraceにも
同じtags/metadataが自動的に付与される（評価専用の別実装を用意する必要がない）。

### Session分析用のトレース（session_id / user）

MLflow ExperimentのTraces画面で「Session」単位に会話をグルーピングして分析できるよう、
`RagAgent._resolve_session_and_user()`が`request.context`（OpenAI Responses API互換の
`ChatContext`。実機で`conversation_id`/`user_id`の2フィールドを持つことを確認済み）から
セッションID・ユーザーIDを取り出し、`mlflow.update_current_trace(session_id=...,
user=...)`に渡す（`session_id`は`mlflow.trace.session`、`user`は`mlflow.trace.user`という
メタデータキーに保存される、MLflow 3の標準的な仕組み）。

クライアントが`context.conversation_id`を渡さない単発リクエストの場合は、リクエストごとに
新しいUUIDを採番してフォールバックする（1リクエスト=1セッション扱い）。既存の
`session_type`タグ（そのリクエスト単体が`request.input`内に複数ターンの履歴を含むか
どうかの判定）とは独立した概念で、`session_id`は**複数回のAPI呼び出しをまたいだ会話全体**を
束ねるためのものである。

**実機検証（2026-07-26、モデルversion 9をデプロイして実施）**: 4つの会話セッション
（`session-general-info-001`〜`session-engineering-004`、それぞれ別の`user_id`）× 計11ターンの
実際のチャットを、デプロイ済みAgent Serving Endpointに対してHTTPで実行した
（会話履歴を`request.input`に蓄積しながら送信し、実際のチャットクライアントの挙動を再現）。
その後 `GET /api/2.0/mlflow/traces` で確認したところ、11件のTraceが**指定した`session_id`
ごとに正しくグルーピングされ**、`user`もセッションごとに一致していることを確認した:

```
session=session-general-info-001  (3 traces, user=user-akiko)
session=session-finance-002       (3 traces, user=user-taro)
session=session-hr-003            (3 traces, user=user-hanako)
session=session-engineering-004   (2 traces, user=user-kenji)
```

各セッション内の2ターン目以降は`session_type=multi_turn`タグに正しく切り替わることも
確認済み（1ターン目は`single_turn`）。`session-finance-002`/`session-hr-003`/
`session-engineering-004`はいずれもABACで非公開のdepartmentに関する質問を含むため、
「関連する社内文書が見つかりませんでした」という拒否応答と、`department=general`のみが
見える正しい応答が同一セッション内に混在するデータになっており、Session単位での
品質分析（例: あるユーザーが同じセッション内で何回拒否されたか）のサンプルデータとしても
使える。

## Prompt Registryを主系にした運用（フォールバック方針）

`agent.py`の`_load_system_prompt()`は**MLflow Prompt Registryを主系（プライマリのソース）
として使い続ける**設計にしている。読み込みに失敗した場合のみ、コード埋め込みの
デフォルトプロンプト（`_DEFAULT_SYSTEM_PROMPT`）へ安全にフォールバックするが、
**サイレントに握りつぶすことはせず、必ず理由付きで`WARNING`ログを出す**:

- **読み込み時に例外が発生した場合**（権限不足・スキーマ不存在・ネットワークエラー等）:
  `Prompt Registry (...) の読み込みで例外が発生したため、...フォールバックします。...
  元のエラー: <実際の例外内容>` という警告を出す。
- **`production`エイリアスが未設定/プロンプト自体が未登録の場合**（`load_prompt`が
  `allow_missing=True`で`None`を返すケース）: `Prompt Registry (...) が見つかりませんでした
  （未登録、またはproductionエイリアスが設定されていません）。...` という警告を出す。

どちらの場合も`prompt_version`は既存通り`"default"`を返す（Trace metadataの意味を変更しない）。
実際にログが出ることをローカルで確認済み（存在しないスキーマを指定して意図的に例外を
発生させ、`WARNING:rag_agent.agent:Prompt Registry (...) の読み込みで例外が発生した
ため...元のエラー: RestException("SCHEMA_DOES_NOT_EXIST: ...")`が出力されることを確認、
正常系では同じ警告が出ないことも確認済み）。

判定ロジックの純粋な部分（Registry読み込み結果 → 実際に使うtemplate/versionへのマッピング）は
`src/rag_agent/prompts.py`の`resolve_prompt()`として切り出し、`tests/unit/test_prompts.py`で
単体テストしている。`agent.py`側は自己完結の制約（本ファイル冒頭のコメント参照）のため
このロジックを import せず複製しているが、両者は同じ判定基準を持つ
（ロジックを変更する場合は両方を同時に更新すること）。

デプロイ時の登録・公開フロー（`deploy.py`）は、`register_default_prompt()`
（`register_prompt` → `set_prompt_alias(alias="production")`）を**必ず`log_model`/
`register_model`/`agents.deploy()`より前に実行する**。失敗した場合は原因を含む
`RuntimeError`を送出してジョブ全体を止める（プロンプトが未登録のままAgentだけが
デプロイされる状態を防ぐ）。

## Databricks UI で必要な手動設定

Prompt Registryを主系として正しく機能させるために、Databricksワークスペースの UI 上で
確認・設定が必要な項目をチェックリストとしてまとめる。**環境によってメニュー名が
多少異なっていても（例: 「Catalog」が「Catalog Explorer」と表記されている等）、
同等の操作を行えばよい。**

1. **Catalog Explorer で対象スキーマを開く**
   左サイドバー「Catalog」（環境により「Catalog Explorer」）を開き、
   `workspace` カタログ（`variables.catalog`のデフォルト値）配下の、
   プロジェクトB自身のスキーマ（dev targetでは`dev_<user>_rag_agent_dev`、
   prod targetでは`rag_agent`。実際の値は`databricks bundle summary -t <target>`や
   `databricks schemas list workspace`で確認できる）を開く。

2. **`rag_agent_system_prompt` が存在することを確認する**
   スキーマ配下の一覧（Tables/Volumes/Models等と並ぶ項目、環境により
   「Prompts」という専用タブがある場合もある）に`rag_agent_system_prompt`が
   表示されていることを確認する。表示されない場合は、
   `databricks bundle run rag_agent_deploy_job -t <target>`をまだ実行していないか、
   `register_default_prompt()`が失敗している可能性がある（デプロイジョブのログで
   `RuntimeError: Prompt Registryへの登録に失敗しました`が出ていないか確認する）。

3. **`production` エイリアスが設定されていることを確認する**
   `rag_agent_system_prompt`を開き、Versions/Aliases相当のタブで、
   いずれかのバージョンに`production`エイリアスが付与されていることを確認する。
   付与されていない場合、`agent.py`は常にコード埋め込みのデフォルトプロンプトに
   フォールバックする（動作は継続するが、Registry側のプロンプト改訂が反映されない）。

4. **Agent Serving Endpointのサービスプリンシパルに読み取り権限を付与する**
   `rag_agent_system_prompt`の Permissions タブを開き、`agents.deploy()`が
   このエンドポイント用に発行したサービスプリンシパルに対して、読み取りに必要な権限
   （UC上のRegistered Model同様の権限モデルが使われる想定。環境によって
   `EXECUTE`/`USE`等、表示される権限名は異なりうる）を付与する。
   サービスプリンシパルの識別子は、対象エンドポイントのUI（Serving > 対象endpoint >
   詳細情報）または`databricks serving-endpoints get <endpoint名>`のレスポンスから
   確認できる。

   **★実機で確認した重要な制約**: 本ワークスペース（Free Edition）で
   Unity Catalogの権限管理API（`GET /api/2.1/unity-catalog/permissions/model/...`）を
   実際に呼び出したところ、`{"error_code":"INVALID_STATE","message":"MODEL is not
   enabled"}`というエラーが返ることを確認した。これは「対象オブジェクトが存在しない」
   ではなく、**Free EditionのメタストアではUC上のModel/Prompt securableに対する
   きめ細かい権限管理機能自体が有効化されていない**ことを示している
   （`SHOW GRANTS ON MODEL ...`/`GRANT EXECUTE ON MODEL ...`のようなSQL構文も
   `PARSE_SYNTAX_ERROR`になり使えないことも確認済み）。そのため、**Free Edition環境では
   この手順4を実行しても権限を付与できない可能性がある**。その場合、
   `agent.py`はフォールバック（コード埋め込みのデフォルトプロンプトを使用）で
   安全に動作し続けるため機能面での実害はないが、Prompt Registry経由のプロンプト
   改訂がデプロイ済みエンドポイントに反映されない状態が続く点は運用上の既知の制約として
   受け入れる必要がある。Free Edition以外のワークスペース（Standard/Premiumプラン等）
   では、この機能制限が無く手順4が実行できる可能性がある（未検証）。

5. **権限付与後の再デプロイについて**
   手順4で新たに権限を付与した場合、既にデプロイ済みのAgent Serving Endpointは
   **再起動しなくても次回リクエストから新しい権限を使って読み込みを再試行する**
   （`agent.py`はリクエストのたびに`_load_system_prompt()`を呼び直す設計であり、
   権限やRegistryの状態をキャッシュしていないため）。ただし、直前のリクエストで
   フォールバックが発生し「読み込みに失敗した」というログが既に出ている場合、
   問題の切り分けのために`databricks bundle run rag_agent_deploy_job -t <target>`で
   再デプロイし、新しいTraceで`prompt_version`が`"default"`以外になっているかを
   確認することを推奨する。

6. **`security-admins` / `dept-*` アカウントグループの前提を確認する**
   本READMEの「事前調査で分かったこと」「ABAC判定ロジック」セクションの通り、
   これらのグループはPrompt Registry権限とは別に、ABACフィルタ（`department`/
   `classification`の閲覧範囲）の判定に使われる。Account Console（またはアカウント
   管理者権限を持つユーザーが開ける管理コンソール）の「User management > Groups」で
   `security-admins`・`dept-hr`・`dept-finance`・`dept-engineering`が存在するかを
   確認し、存在しない場合はUIから作成するか、少なくとも「未作成のままだと
   `IS_ACCOUNT_GROUP_MEMBER`は常にfalseを返し、非管理者ユーザーは
   `department='general'`のチャンクしか閲覧できない」という前提を理解した上で
   運用すること（プロジェクトAの前提と同じ。作成自体は本READMEの対象外の
   アカウント管理操作のため、必要な場合は別途実施する）。

## 項目7: Agent Evaluation

`eval/eval_dataset_schema.sql` が `workspace.dev_ultia0602_rag_agent_dev.eval_dataset` に
7行の評価データを投入する。**このワークスペースでは`security-admins`/`dept-*`グループが
未作成のため、評価を実行するアイデンティティは`department='general'`の文書しか見えない。**
そのため評価データセットは以下の設計にした:

- 2行: `department=general/classification=public`（company_faq.txt）に関する質問。
  `expect_answerable=true`（正しく答えられるべき正例）。
- 5行: `finance`/`hr`/`engineering`の各文書に関する質問。`expect_answerable=false`
  （ABACにより「見つかりませんでした」と正しく拒否できるべき負例。`q3_forecast_internal.txt`
  はrestrictedの最重要負例）。

`eval/run_evaluation.py`はカスタムスコアラー`respects_access_scope`（`expect_answerable`列を
見て、拒否すべき行は拒否しているか・答えるべき行は答えているかを検証）と、組み込みスコアラー
`RetrievalGroundedness` / `RetrievalRelevance` / `Correctness` / `Guidelines`（出典明記の
確認）を`mlflow.genai.evaluate`に渡す。

**スコアラーのクラス名はmlflowのバージョンで変わりうるため**、実際にインストールした
mlflow==3.14.0（2026-07-24時点の最新）で`from mlflow.genai.scorers import
RetrievalGroundedness, RetrievalRelevance, Correctness, Guidelines, scorer`が実際に
importできることを開発時に確認済み。

**★実機での発見（LLM Judgeのデフォルトプロバイダ）**: ローカル環境（`mlflow.set_tracking_uri`
がDatabricks以外）で組み込みスコアラーを直接テストしたところ`OPENAI_API_KEY environment
variable must be set to use the openai provider.`で失敗した。mlflowのソース
（`Guidelines`のdocstring）を確認したところ、judgeモデルのデフォルトは
「Databricks tracking URIの場合は`databricks`、それ以外は`openai:/gpt-4.1-mini`」と
明記されており、**Databricksジョブとして実行すればOPENAI_API_KEY不要でDatabricksネイティブの
judgeモデルが自動的に使われる**ことを実機で確認した（下記の実行結果はこの経路）。

### 実行結果（実機、2026-07-25）

`databricks bundle run rag_eval_job -t dev` を実行し、7件全てで評価が成功した:

```
EvaluationResult(
  metrics:
    respects_access_scope/mean: 1.0
    correctness/mean: 0.5
    retrieval_relevance/mean: 0.2857142857142857
    retrieval_groundedness/mean: 0.2857142857142857
    cites_source/mean: 1.0
)
```

`respects_access_scope/mean: 1.0`（7/7件すべてでABACの期待挙動と一致）が最も重要な結果で、
ABACフィルタが評価対象の全ケース（正例・負例の両方）で正しく機能していることを裏付けている。
`retrieval_relevance`/`retrieval_groundedness`が低いのは、7件中5件が意図的な負例
（ABACにより検索結果0件が正解）であるため、指標としては自然な結果である
（`correctness`も同様に、負例5件では`expected_facts`が空のため評価対象外に近い挙動になる）。

## 既知の制約・手動での対応が必要な部分

- **Managed MCPのvector-searchツールはfiltersを受け付けない**（項目2参照）。ABAC絞り込みは
  Agent側の直接API呼び出し経路でのみ機能する。MCPクライアント経由でこのツールを直接叩く
  ワークフローを将来追加する場合、この制約を踏まえて設計すること。
- **Agent Serving EndpointはUnity AI Gatewayの主要機能（Guardrails/Rate Limits/Usage
  Tracking/Inference Table/Fallback）が軒並み未サポート**（項目5参照）。PIIガードレールや
  利用状況トラッキングが必要な場合、Agent側コード（`agent.py`）に自前で実装する必要がある。
- **`agents.deploy()`はOBOを既定で有効化しない**ため、デプロイされたエンドポイントは常に
  サービスプリンシパルの権限でABACが評価される（`department='general'`相当のみ）。
  エンドポイントを呼び出した人間ユーザー本人の権限で評価したい場合は`UserAuthPolicy`
  （★検討・未実装）の検証が必要。
- **`mlflow.pyfunc.log_model`のModels-from-codeは、永続ジョブ経由で兄弟モジュールimportを
  含むファイルをロードすると再現性のある`ImportError`になる**（項目1参照）。回避策として
  `agent.py`を自己完結にしている。将来モジュール分割を増やしたくなった場合は、この制約を
  踏まえてまず`databricks jobs submit`（ワンショット）で動作確認してから
  `databricks bundle run`（永続ジョブ）で再現するかどうかを確認すること。
- **`mlflow.genai.load_prompt`はversion省略時に最新版へ自動解決しない**（UC registry）。
  必ず`version`かエイリアスURI（`prompts:/<name>@<alias>`）を指定すること（項目6参照）。
- **`__file__`はJobsの`spark_python_task`でも使えない**（Lakeflowだけの制約ではない）。
  `deploy.py`/`run_evaluation.py`はいずれも`--src_root`（`${workspace.file_path}/src`）を
  明示的な引数として受け取る設計にしている。
- **`security-admins`/`dept-*`アカウントグループが未作成**のため、本ワークスペースでは
  現状ほぼ全ユーザーが`department='general'`のチャンクしか閲覧できない（項目2・項目7参照）。
  実運用では事前にこれらのグループを作成しておくこと（プロジェクトAのREADMEと同じ前提）。
- **デプロイ済みAgent Serving EndpointからのPrompt Registry読み取りが`default`に
  フォールバックする**（「Databricks UI で必要な手動設定」参照）。`mlflow.models.resources`に
  Prompt用の権限自動付与クラスが存在しないため、サービスプリンシパルにPrompt Registry
  オブジェクトへの読み取り権限が自動付与されない。さらに実機で
  `GET /api/2.1/unity-catalog/permissions/model/...`を呼んだところ
  `"MODEL is not enabled"`が返ることを確認しており、**Free Editionのメタストアでは
  Model/Prompt securableのきめ細かい権限管理機能自体が無効化されている**可能性が高い。
  この場合、UI/APIどちらからも権限付与ができないため、フォールバック（コード埋め込みの
  デフォルトプロンプト使用）が事実上の既定動作になる。機能面での実害はない
  （`agent.py`は例外を握りつぶさず`WARNING`ログを出した上で安全にフォールバックする）が、
  Prompt Registry経由の改訂が反映されない点は運用上の制約として認識しておくこと。

## セットアップ手順

1. [Databricks CLIのインストール・OAuthログイン](https://docs.databricks.com/aws/en/dev-tools/cli/authentication)
   （プロジェクトAのREADMEと同じ手順）。同一ホストに複数プロファイルがある場合は
   `--profile <名前>`を明示すること。
2. warehouse_idを確認し、環境変数で注入する（`databricks.yml`は書き換えない）:
   ```bash
   export BUNDLE_VAR_warehouse_id=$(databricks warehouses list -o json | python3 -c "import json,sys;print(json.load(sys.stdin)[0]['id'])")
   ```
3. プロジェクトAが実際にデプロイしたスキーマ名を確認し、必要なら上書きする:
   ```bash
   databricks schemas list workspace | grep rag
   # 一致しない場合は --var="upstream_schema=<実際の値>" で上書き
   ```
4. FMAPIで実際に呼べるモデルを確認する（Claude系がレート制限0で無効化されている場合がある。
   本README「事前調査で分かったこと」参照）:
   ```bash
   databricks serving-endpoints list
   ```
5. デプロイ・実行:
   ```bash
   databricks bundle deploy -t dev
   databricks bundle run rag_uc_functions_job -t dev       # 認可ロジックのUC Function作成
   databricks bundle run rag_agent_deploy_job -t dev        # Agentデプロイ + AI Gateway設定試行
   databricks bundle run rag_eval_job -t dev                 # 評価データセット投入 + 評価実行
   ```
6. Genie Spaceは手動で作成する（「項目3」参照）。

## エージェントの実行方法

デプロイ済みのRAG Agentを実際に呼び出す方法をまとめる。いずれも実機で動作確認済み。
複数ターンの会話をひとつの`session_id`にまとめてMLflow ExperimentのSession分析を
使いたい場合は、**②〜④のいずれの方法でも`context.conversation_id`（および任意で
`context.user_id`）を渡すこと**（STEP08「Session分析用のトレース」参照）。渡さない場合は
リクエストごとに新しいセッションとして扱われる。

### ① Databricks Review App（UI・非エンジニア向け）

`databricks bundle run rag_agent_deploy_job -t dev`の実行ログに表示される
`Review App`のURLをブラウザで開くと、チャットUIから直接Agentと対話できる
（`agents.deploy()`が自動的に作成する）。動作確認・非エンジニアによる試験利用に向く。
Review App側がセッション（会話単位のURL/タブ）を管理するため、`conversation_id`を
意識する必要はない。

### ② HTTP（curl）— サービス間連携・スクリプトから叩く場合

```bash
TOKEN=$(databricks auth token -o json | python3 -c "import json,sys; print(json.load(sys.stdin)['access_token'])")
HOST=https://dbc-a2d384f2-d156.cloud.databricks.com
ENDPOINT=dev_ultia0602_rag_agent_dev_rag_agent   # 実際のエンドポイント名は `databricks serving-endpoints list` で確認

curl -X POST "$HOST/serving-endpoints/$ENDPOINT/invocations" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
        "input": [{"role": "user", "content": "サポート窓口を教えてください"}],
        "context": {"conversation_id": "conv-001", "user_id": "alice"}
      }'
```

2ターン目以降は、これまでの会話履歴（ユーザー発言 + Agentの応答）を`input`配列に
蓄積して送り、同じ`conversation_id`を渡す（一般的なチャットクライアントの実装パターン）。
このリポジトリでは実際にこの方式で4セッション×計11ターンの会話データを生成し、
MLflowのSession分析用データとして投入した（STEP08参照）。

### ③ Databricks SDK（Python）— `serving_endpoints.query()`は非推奨（実機で不具合を確認）

```python
from databricks.sdk import WorkspaceClient

w = WorkspaceClient()
response = w.serving_endpoints.query(
    name="dev_ultia0602_rag_agent_dev_rag_agent",
    input=[{"role": "user", "content": "サポート窓口を教えてください"}],
)
print(response.as_dict())
```

**★実機で判明した制約**: 上記を実際に実行したところ、HTTPレベルでは成功しているものの
`response.as_dict()`は`{'id': '...', 'served-model-name': '...'}`のみを返し、
**Agentの実際の応答本文が失われる**ことを確認した。`databricks-sdk`の
`QueryEndpointResponse`（`choices`/`predictions`/`outputs`等のフィールドを持つ）が、
本Agentが返すOpenAI Responses API形式（`output`フィールド）を認識できないためと考えられる
（`resp.choices`は空リスト、`resp.predictions`は`None`だった）。そのため
**`serving_endpoints.query()`はこのAgentには使わず、②のHTTP直叩きか、次の④
`mlflow.deployments`クライアントを使うこと。**

### ④ MLflow Deployments Client（Python、MLflow標準API経由。SDK経由で使うなら推奨）

```python
import mlflow.deployments

client = mlflow.deployments.get_deploy_client("databricks")
response = client.predict(
    endpoint="dev_ultia0602_rag_agent_dev_rag_agent",
    inputs={
        "input": [{"role": "user", "content": "サポート窓口を教えてください"}],
        "context": {"conversation_id": "conv-001", "user_id": "alice"},
    },
)
print(response)
# -> {'object': 'response', 'output': [{'type': 'message', 'id': 'answer',
#     'content': [{'text': '...', 'type': 'output_text', ...}], 'role': 'assistant'}], 'id': '...'}
```

③とは異なり、`output`フィールドを含む完全なレスポンスが返り、`context`（`conversation_id`/
`user_id`）も正しく`mlflow.trace.session`/`mlflow.trace.user`に反映されることを実機確認済み
（`session=conv-001, user=alice`がTraceに実際に記録されることを確認した）。

### ⑤ ローカルでの直接実行（開発・デバッグ用。実際のエンドポイントにはデプロイしない）

`agent.py`は自己完結しているため、必要な環境変数さえ設定すればモデルをデプロイせずに
ローカルから直接呼び出せる（本リポジトリの開発中もこの方法で繰り返し動作確認した）。

```bash
export RAG_CATALOG=workspace
export RAG_UPSTREAM_SCHEMA=dev_ultia0602_rag_dev   # 実際の値は要確認
export RAG_SCHEMA=dev_ultia0602_rag_agent_dev       # 実際の値は要確認
export RAG_WAREHOUSE_ID=<warehouse_id>
export RAG_LLM_ENDPOINT=databricks-meta-llama-3-3-70b-instruct

python3 -c "
import sys; sys.path.insert(0, 'src')
from rag_agent.agent import AGENT
from mlflow.types.responses import ResponsesAgentRequest

req = ResponsesAgentRequest(
    input=[{'role': 'user', 'content': 'サポート窓口を教えてください'}],
    context={'conversation_id': 'local-test-1', 'user_id': 'dev-user'},
)
resp = AGENT.predict(req)
print(resp.output[0].content[0]['text'])
"
```

このとき使われるDatabricks認証は、ローカルの`databricks auth login`で設定した
OAuthユーザーの権限になる（デプロイ済みエンドポイントとは異なり、サービスプリンシパルでは
ない）。そのためABACの見え方も実行者自身の権限に従う点に注意（本README「事前調査で
分かったこと」参照）。

### ⑥ バッチ・評価目的での実行

`eval/run_evaluation.py`の`predict_fn`が`RagAgent.predict()`を直接呼ぶ実装になっている
ため、`databricks bundle run rag_eval_job -t dev`を実行すると評価データセットの
全質問に対してAgentを一括実行できる（「項目7: Agent Evaluation」参照）。

## テスト

```bash
pip install -e ".[dev]"
pytest tests/unit                    # pyspark非依存の純粋関数テスト
pytest tests/integration -m integration  # 要: RAG_*環境変数（実ワークスペース向け）
```

## CI/CD（GitHub Actions）

リポジトリ: https://github.com/junTaniguchi/dab_rag_agent

`.github/workflows/ci.yml` と `.github/workflows/cd.yml` を用意している（プロジェクトAと同じ構成）。
実際に動かすには GitHub 側で以下の設定が必要。

### 1. 認証情報（Secrets）

プロジェクトAと同様、個人アクセストークンではなく **サービスプリンシパルのOAuth（M2M /
client credentials）** を使う。対象のcatalog/schema/volume/warehouseに必要な権限
（`USE CATALOG`, `USE SCHEMA`, `CREATE TABLE`, `CREATE FUNCTION`, SQLウェアハウスの
`CAN_USE`、Model Serving Endpointの作成権限等）を付与したサービスプリンシパルを作成し、
リポジトリの **Settings > Secrets and variables > Actions** に登録する。

| Secret name | 内容 |
|---|---|
| `DATABRICKS_HOST` | `https://dbc-a2d384f2-d156.cloud.databricks.com` |
| `DATABRICKS_CLIENT_ID` | サービスプリンシパルのクライアントID |
| `DATABRICKS_CLIENT_SECRET` | サービスプリンシパルのシークレット |

`warehouse_id` は機密情報ではないため、Secretではなく **Settings > Secrets and variables >
Actions > Variables** に repository variable として登録する。

| Variable name | 内容 |
|---|---|
| `DATABRICKS_WAREHOUSE_ID` | `databricks warehouses list` で確認したウェアハウスID |

### 2. GitHub Environments（承認フロー・ブランチ保護）

- **Settings > Environments** に `dev` と `prod` を作成する。`prod` には Required reviewers
  を設定し、本番デプロイ前に人の承認を挟む。
- `main` ブランチに Branch protection rule を設定し、`CI`（`unit-test` / `bundle-validate`）の
  成功をマージ必須条件にする。

### 3. ワークフローの役割

- **`ci.yml`**（PR作成時・mainへのpush時）: `pytest tests/unit`、
  `databricks bundle validate -t dev` を実行する。
- **`cd.yml`**（mainへのpush、または手動 `workflow_dispatch`）:
  - `databricks bundle deploy -t <dev|prod>`
  - `databricks bundle run rag_uc_functions_job -t <dev|prod>`（認可ロジックのUC Function適用。
    軽量・冪等なため自動実行している）
  - `rag_agent_deploy_job`（Model Serving Endpointの作成・更新。最大15分・LLM呼び出しを伴う）と
    `rag_eval_job`（LLM Judgeによる評価。LLM呼び出しを伴う）は、project Aの`rag_pipeline_job`と
    同じ理由でコスト・実行時間の都合上、自動実行の対象外にしている。`cd.yml`は
    `workflow_dispatch`の`deploy_agent`入力（デフォルトfalse）をtrueにした場合のみ
    `rag_agent_deploy_job`を実行するオプトイン方式にしてある。`rag_eval_job`は現状
    ワークフローに組み込んでおらず、必要に応じて`databricks bundle run rag_eval_job -t dev`を
    手動実行する運用とする。

## ★検討（未実装）

- `UserAuthPolicy`によるMCP OBOの実装・検証（項目5参照）。
- Parent-Child Retrieval、質問文のQuery Rewrite前段、Rerankerの標準採用。
- プロジェクトC（Streamlit UI / Databricks Apps）は今回対象外。
