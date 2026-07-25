"""RAG Agent 本体（`mlflow.pyfunc.ResponsesAgent` ベース）。

★実機での発見（このファイルが単体で完結している理由）:
当初 `config.py` / `filters.py` / `authorization.py` / `tools.py` / `prompts.py` に処理を
分割し、本ファイルから `from rag_agent import config, prompts` のように import する構成にして
いた。ローカル環境や `databricks jobs submit`（ワンショットジョブ）ではこの構成のまま
`mlflow.pyfunc.log_model(python_model="agent.py", code_paths=["src"])` が問題なく成功したが、
`databricks bundle run rag_agent_deploy_job -t dev`（DABが作成した永続ジョブとしての実行）
では毎回 `ImportError: cannot import name 'config'（または'prompts'）from 'rag_agent'` で
失敗することを実機で確認した（`performance_target: STANDARD` の明示、job_idを変えての再作成、
`sys.modules` の事前パージ、Models-from-code方式からinstanceベースのlog_modelへの切り替え、
の4つの回避策を順に試したがいずれも解消しなかった）。ワンショットジョブでは何度実行しても
成功し、永続ジョブでは何度実行しても失敗するという再現性のある非対称な挙動だったため、
Databricks Workspace Files 上で `mlflow.pyfunc.log_model` が使う
`importlib.util.spec_from_file_location` ベースの動的import（サービング用に兄弟モジュールを
`code_paths` 経由で読み込む方式）が、永続ジョブの実行コンテキスト固有の条件下で
名前空間パッケージ解決に失敗する不具合と判断した（根本原因は特定できていない）。
MLflow公式ドキュメントも「Models from Codeのコードファイルはできるだけ自己完結にすることを
推奨する」としているため、深追いせず本ファイルを自己完結にする回避策を採用した。
`filters.py` 等の分割ファイルは純粋関数の単体テスト・将来の再分割のために残している
（tests/unit/test_filters.py 参照）。

ChatAgent/ChatModelはレガシー扱いのため、OpenAI Responses API互換の ResponsesAgent を使う。
`ChatAgent` との違いで実装時に注意した点:
  - 入力は `request.input`（`Message` のリスト。`.content` / `.role` を持つ）であり、
    ChatAgentの `messages` とは型が異なる。
  - 出力は `ResponsesAgentResponse(output=[...])` で複数の出力アイテムを返せる
    （`self.create_text_output_item(text=..., id=...)` で組み立てる）。
  - ストリーミングは `ResponsesAgentStreamEvent(type="response.output_text.delta", ...)` を
    `predict_stream` から yield する。

この Retriever は AI Search Index の Row Filter を引き継がない（README参照）ため、
department/classification に基づく filters を明示的に組み立てて渡す（_build_search_filters）。

後段の Agent Evaluation（mlflow.genai.evaluate）が「どのチャンクを検索結果として引いたか」を
トレースから認識できるようにする方法として、当初 `mlflow.models.set_retriever_schema` を
使う想定だったが、実際にインストールされた mlflow==3.14.0 のソース
（mlflow/models/dependencies_schemas.py）を確認したところ **3.3.2 で非推奨** になっており、
「retrieverがMLflowのデフォルト出力スキーマ（mlflow.entities.Document）で返せば
set_retriever_schema 自体不要」と明記されていた。そのため _search_chunks は
最初から `mlflow.entities.Document` のリストを返すようにしている。

★Managed MCPで判明した制約: MCP の vector-search ツール（`tools/list` で実機確認）の
inputSchema は `query` 文字列のみを受け付け、`filters` を渡す手段が無い。そのためMCP経由の
ツール呼び出しだけでは department/classification によるABAC絞り込みを実現できない。
本実装のRetrieverは `WorkspaceClient().vector_search_indexes.query_index` を直接呼ぶ
（`filters_json` を渡せる）方式を主経路にしている。
"""
from __future__ import annotations

import json
import logging
import os
import uuid

import mlflow
from databricks.sdk import WorkspaceClient
from databricks_langchain import ChatDatabricks
from mlflow.entities import Document, SpanType
from mlflow.pyfunc import ResponsesAgent
from mlflow.types.responses import (
    ResponsesAgentRequest,
    ResponsesAgentResponse,
    ResponsesAgentStreamEvent,
)

_logger = logging.getLogger(__name__)

mlflow.langchain.autolog()

# --- config（元 config.py と同内容） ------------------------------------------------
GOLD_TABLE_NAME = "gold_document_chunks_for_search"
INDEX_NAME = "rag_document_chunks_index"


def _catalog() -> str:
    return os.environ.get("RAG_CATALOG", "workspace")


def _upstream_schema() -> str:
    value = os.environ.get("RAG_UPSTREAM_SCHEMA")
    if not value:
        raise RuntimeError(
            "RAG_UPSTREAM_SCHEMA が未設定です。プロジェクトAが実際にデプロイしたスキーマ名を渡してください。"
        )
    return value


def _own_schema() -> str:
    value = os.environ.get("RAG_SCHEMA")
    if not value:
        raise RuntimeError("RAG_SCHEMA が未設定です。")
    return value


def _index_fullname() -> str:
    return f"{_catalog()}.{_upstream_schema()}.{INDEX_NAME}"


def _clearance_function_fullname() -> str:
    return f"{_catalog()}.{_own_schema()}.get_user_clearance_level"


def _llm_endpoint() -> str:
    value = os.environ.get("RAG_LLM_ENDPOINT")
    if not value:
        raise RuntimeError("RAG_LLM_ENDPOINT が未設定です。事前調査で確認したFMAPIエンドポイント名を渡してください。")
    return value


# --- trace tags/metadata用の設定値 ---------------------------------------------------
# MLflow 3 Tracing の Tags（可変・検索/フィルタ用）と Metadata（不変・実験再現性用）を
# 組み立てるための設定値。責務分離の方針:
#   - Tags: 同一モデルバージョンのまま値が変わりうるもの（環境、呼び出し元の属性、
#     リクエストの性質等）。MLflow UI/APIから後で更新することも想定される。
#   - Metadata: そのTraceを生成したAgent構成のスナップショットであり、ログ後に変更しない
#     もの（モデル/プロンプト/チャンキング/埋め込み/LLMのバージョン情報）。
#     Agent Evaluationやダッシュボードでの「バージョン別品質比較」はこのMetadataの値で
#     group byする前提。
# アプリケーション名はこのリポジトリ固有の値のため環境変数化していない。
_APPLICATION_NAME = "dab_rag_agent"

# チャンキング・埋め込みはプロジェクトAが所有するAI Search Indexの実際の構成を表す値。
# 2026-07時点で実機確認した値をデフォルトにしている
# （`databricks vector-search-indexes get-index` で embedding_source_columns[].
# embedding_model_endpoint_name=databricks-gte-large-en を確認、
# README「事前調査で分かったこと」参照: chunk_methodはfixed_overlapのみ実データが存在）。
# プロジェクトAの構成が変わった場合に追従できるよう環境変数で上書き可能にしている。
_DEFAULT_CHUNKING_METHOD = "fixed_overlap"
_DEFAULT_EMBEDDING_MODEL = "databricks-gte-large-en"
_DEFAULT_RERANKER = "none"  # query_type=HYBRIDのみでrerankerは未設定（_search_chunks参照）
_RETRIEVAL_TYPE = "hybrid"  # _search_chunksがquery_type="HYBRID"を固定使用しているため定数
RETRIEVER_TOP_K = 5


def _environment() -> str:
    return os.environ.get("RAG_ENVIRONMENT", "dev")


def _use_case() -> str:
    return os.environ.get("RAG_USE_CASE", "internal_knowledge_search")


def _agent_name() -> str:
    return os.environ.get("RAG_AGENT_NAME", "rag_agent")


def _evaluation_enabled() -> str:
    return os.environ.get("RAG_EVALUATION_ENABLED", "true")


def _model_version() -> str:
    # deploy.py が mlflow.register_model() の戻り値（registered.version）を
    # agents.deploy() の environment_vars 経由で注入する。ローカル実行・deploy前は
    # "unknown" にフォールバックする。
    return os.environ.get("RAG_MODEL_VERSION", "unknown")


def _pipeline_version() -> str:
    return os.environ.get("RAG_PIPELINE_VERSION", "v1")


def _chunking_method() -> str:
    return os.environ.get("RAG_CHUNKING_METHOD", _DEFAULT_CHUNKING_METHOD)


def _chunking_version() -> str:
    return os.environ.get("RAG_CHUNKING_VERSION", "v1")


def _embedding_model() -> str:
    return os.environ.get("RAG_EMBEDDING_MODEL", _DEFAULT_EMBEDDING_MODEL)


def _reranker() -> str:
    return os.environ.get("RAG_RERANKER", _DEFAULT_RERANKER)


# --- filters（元 filters.py と同内容。判定基準はプロジェクトAの
#     governance/abac_policies.sql が実際に作成した classification_department_visible の
#     本体を実機確認して揃えたもの。restrictedのみis_admin限定、departmentはgeneral以外は
#     所属部署のみという非対称なルールで、単純な大小比較ではないことに注意） ------------------
_RESTRICTED_CLASSIFICATION = "restricted"
_GENERAL_DEPARTMENT = "general"


def _build_search_filters(is_admin: bool, visible_departments: list[str]) -> dict:
    if is_admin:
        return {}
    departments = sorted(set(visible_departments) | {_GENERAL_DEPARTMENT})
    return {
        "department": departments,
        "classification NOT": _RESTRICTED_CLASSIFICATION,
    }


# --- authorization（元 authorization.py と同内容） -----------------------------------
def _get_user_clearance(client: WorkspaceClient) -> tuple[bool, list[str]]:
    """get_user_clearance_level() UC Functionを呼び出し、(is_admin, visible_departments) を返す。

    呼び出しに失敗した場合はfail-closed（False, []）を返す。
    """
    warehouse_id = os.environ.get("RAG_WAREHOUSE_ID")
    if not warehouse_id:
        return False, []

    fn = _clearance_function_fullname()
    try:
        result = client.statement_execution.execute_statement(
            warehouse_id=warehouse_id,
            statement=f"SELECT {fn}() AS clearance",
            wait_timeout="30s",
        )
        raw = result.result.data_array[0][0]
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        is_admin_raw = parsed.get("is_admin", False)
        is_admin = is_admin_raw is True or str(is_admin_raw).lower() == "true"
        return is_admin, list(parsed.get("visible_departments") or [])
    except Exception:
        return False, []


# --- retriever（元 tools.py と同内容） ------------------------------------------------
_SEARCH_COLUMNS = [
    "chunk_id",
    "doc_path",
    "file_name",
    "department",
    "classification",
    "chunk_method",
    "chunk_index",
    "chunk_text",
]


@mlflow.trace(span_type=SpanType.RETRIEVER, name="rag_document_chunks_index")
def _search_chunks(
    query: str,
    num_results: int,
    client: WorkspaceClient,
    is_admin: bool,
    visible_departments: list[str],
) -> list[Document]:
    """AI Search Indexを検索する。呼び出しユーザーの権限判定（is_admin/visible_departments）は
    Agent側（predict/predict_stream）で一度だけ解決し、ここには結果を渡すだけにしている
    （Trace tags/metadataの一括設定と同じ判定結果を再利用し、UC Functionの二重呼び出しを避ける）。
    """
    filters = _build_search_filters(is_admin, visible_departments)

    kwargs = dict(
        index_name=_index_fullname(),
        columns=_SEARCH_COLUMNS,
        query_text=query,
        num_results=num_results,
        query_type="HYBRID",
    )
    if filters:
        kwargs["filters_json"] = json.dumps(filters)

    response = client.vector_search_indexes.query_index(**kwargs)
    col_names = [c.name for c in response.manifest.columns]

    documents: list[Document] = []
    for row in response.result.data_array or []:
        record = dict(zip(col_names, row))
        documents.append(
            Document(
                page_content=record["chunk_text"],
                metadata={
                    "doc_uri": record["doc_path"],
                    "chunk_id": record["chunk_id"],
                    "file_name": record["file_name"],
                    "department": record["department"],
                    "classification": record["classification"],
                    "chunk_method": record["chunk_method"],
                    "chunk_index": record["chunk_index"],
                    "score": record.get("score"),
                },
                id=record["chunk_id"],
            )
        )
    return documents


# --- prompt（元 prompts.py と同内容。MLflow Prompt Registryからの読み込みをまず試み、
#     未登録の場合はデフォルトにフォールバックする） --------------------------------------
_PROMPT_NAME = "rag_agent_system_prompt"
_PROMPT_ALIAS = "production"  # prompts.py の PROMPT_ALIAS と同じ値に保つこと

_DEFAULT_SYSTEM_PROMPT = """あなたはAcme Analyticsの社内向けRAGアシスタントです。
以下の制約を必ず守って回答してください。
1. 提供された検索結果（コンテキスト）に書かれている内容のみに基づいて回答すること。
   コンテキストに答えがない場合は、推測せずに「関連する社内文書が見つかりませんでした」と答える。
2. 回答の末尾に、根拠にした文書の出典を doc_path（または file_name）で必ず明記すること。
3. 検索結果はあなたが閲覧権限を持つ範囲に既に絞り込まれている。フィルタされて見えていない
   情報について尋ねられた場合も、権限外の内容を推測して補完しないこと。
"""


def _load_system_prompt() -> tuple[str, str]:
    """(system_prompt_template, prompt_version) を返す。MLflow Prompt Registryを主系とし、
    読み込みに失敗した場合のみコード埋め込みのデフォルトプロンプトへフォールバックする。

    ★実機での発見: UC登録プロンプトは version を省略すると load_prompt が常に None を
    返す（「最新版」に自動解決されない）。`prompts:/<name>@production` というエイリアスURIで
    解決する必要がある（prompts.py の register_default_prompt が production エイリアスを
    更新する）。

    戻り値の version は Trace metadata（prompt_version）にそのまま使う。Registry未登録・
    読み込み失敗の場合は "default"（コード埋め込みのフォールバック文字列を使っていることが
    分かる値）にする。この意味は変更しない（既存のTrace metadata/評価結果との互換性のため）。

    ★フォールバック方針: サイレントに握りつぶさない。Registry読み込みに失敗した場合は
    必ず`_logger.warning`でその理由を明示する。デプロイ済みAgent Serving Endpointの
    サービスプリンシパルにPrompt Registryオブジェクトへの読み取り権限が付与されていない
    ケースが主な原因として実機で確認済み（README「Databricks UIで必要な手動設定」参照）。
    このロジックは `prompts.resolve_prompt()` と同じ判定基準（README「Prompt Registryを
    主系にした運用」参照）。agent.pyの自己完結制約（本ファイル冒頭のコメント参照）のため
    importはせず複製している。ロジックを変更する場合は両方を同時に更新すること。
    """
    prompt_uc_name = f"{_catalog()}.{_own_schema()}.{_PROMPT_NAME}"
    prompt_uri = f"prompts:/{prompt_uc_name}@{_PROMPT_ALIAS}"

    try:
        mlflow.set_registry_uri("databricks-uc")
        prompt_version = mlflow.genai.load_prompt(prompt_uri, allow_missing=True)
    except Exception as e:
        _logger.warning(
            "Prompt Registry (%s) の読み込みで例外が発生したため、コード埋め込みの"
            "デフォルトプロンプトにフォールバックします。権限不足（Agent Serving "
            "Endpointのサービスプリンシパルへの読み取り権限未付与）が主な原因として"
            "考えられます。README「Databricks UIで必要な手動設定」を参照してください。"
            "元のエラー: %r",
            prompt_uri,
            e,
        )
        return _DEFAULT_SYSTEM_PROMPT, "default"

    if prompt_version is None:
        _logger.warning(
            "Prompt Registry (%s) が見つかりませんでした（未登録、または%sエイリアスが"
            "設定されていません）。コード埋め込みのデフォルトプロンプトにフォールバック"
            "します。`databricks bundle run rag_agent_deploy_job` を実行して"
            "register_default_prompt() で登録するか、README「Databricks UIで必要な"
            "手動設定」の手順を確認してください。",
            prompt_uri,
            _PROMPT_ALIAS,
        )
        return _DEFAULT_SYSTEM_PROMPT, "default"

    return prompt_version.template, str(prompt_version.version)


# --- agent本体 -------------------------------------------------------------------
def _format_context(documents: list[Document]) -> str:
    if not documents:
        return "(該当する検索結果はありませんでした)"
    parts = []
    for d in documents:
        meta = d.metadata
        parts.append(
            f"[出典: {meta['doc_uri']} / department={meta['department']} / classification={meta['classification']}]\n{d.page_content}"
        )
    return "\n\n---\n\n".join(parts)


def _build_messages(question: str, documents: list[Document], system_prompt: str) -> list[dict]:
    context = _format_context(documents)
    return [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": f"検索結果:\n{context}\n\n質問: {question}",
        },
    ]


# --- MLflow 3 Trace Tags / Metadata -------------------------------------------------
# STEP08（MLflow 3 Tracing）の一部。Agent Evaluation・品質分析・ダッシュボード・将来の
# System Tables分析で使えるよう、Traceにコンテキストを付与する。README「Trace Tags /
# Metadata」セクションの一覧表と対応させてあるので、項目を追加・変更する場合は両方を
# 更新すること。
#
# 設計方針（Databricks/MLflow 3のベストプラクティスに準拠）:
#   - `mlflow.update_current_trace(tags=..., metadata=...)` を使う（非推奨API不使用）。
#   - Tags: 可変・検索/フィルタ用途。MLflow UI/APIから後で更新されることも想定する値。
#   - Metadata: そのTraceを生成したAgent構成の不変スナップショット。ログ後に変更しない。
#   - `predict`/`predict_stream` の先頭で一度だけ呼び出し、`_search_chunks` 等の個々の
#     ツール関数では重複してtags/metadataを設定しない（呼び出し元から必要な値を渡すだけ）。
#   - dict[str, str] のみを受け付けるAPIのため、数値は必ず文字列化する。


def _build_trace_tags(*, is_admin: bool, visible_departments: list[str], session_type: str) -> dict[str, str]:
    departments_tag = ",".join(sorted(visible_departments)) if visible_departments else _GENERAL_DEPARTMENT
    return {
        "application": _APPLICATION_NAME,
        "environment": _environment(),
        "use_case": _use_case(),
        "agent_name": _agent_name(),
        "department": departments_tag,
        "user_group": "admin" if is_admin else "standard_user",
        "retrieval_type": _RETRIEVAL_TYPE,
        "evaluation_enabled": _evaluation_enabled(),
        "session_type": session_type,
    }


def _build_trace_metadata(*, prompt_version: str) -> dict[str, str]:
    return {
        "model_version": _model_version(),
        "prompt_version": prompt_version,
        "chunking_method": _chunking_method(),
        "chunking_version": _chunking_version(),
        "embedding_model": _embedding_model(),
        "reranker": _reranker(),
        "retriever_top_k": str(RETRIEVER_TOP_K),
        "ai_search_index": _index_fullname(),
        "llm_endpoint": _llm_endpoint(),
        "pipeline_version": _pipeline_version(),
    }


class RagAgent(ResponsesAgent):
    def __init__(self):
        self.llm = ChatDatabricks(model=_llm_endpoint(), temperature=0.1)
        self._client = WorkspaceClient()

    def _question(self, request: ResponsesAgentRequest) -> str:
        return request.input[-1].content

    def _resolve_session_and_user(self, request: ResponsesAgentRequest) -> tuple[str, str | None]:
        """MLflow Trace の session_id / user を解決する。

        OpenAI Responses API互換の `request.context`（`mlflow.types.responses.ChatContext`）が
        `conversation_id` / `user_id` を持っている（実機で型を確認済み）。クライアントが
        同一の会話（複数ターン）で同じ `conversation_id` を渡せば、MLflow Experimentの
        Traces画面で「Session」単位にグルーピングして分析できる
        （`mlflow.update_current_trace(session_id=...)` が `mlflow.trace.session` という
        メタデータキーに保存する仕様。README「エージェントの実行方法」参照）。

        クライアントが `conversation_id` を渡さない単発リクエストの場合は、リクエストごとに
        新しいUUIDを採番する（1リクエスト=1セッションとして扱うフォールバック。既存の
        `session_type` タグ（single_turn/multi_turn。リクエスト内`request.input`の長さで判定）
        とは別の概念であることに注意: `session_id`は複数回のAPI呼び出しをまたいだ会話全体を
        束ねるためのもの）。
        """
        context = request.context
        conversation_id = context.conversation_id if context else None
        user_id = (context.user_id if context else None) or request.user
        if not conversation_id:
            conversation_id = str(uuid.uuid4())
        return conversation_id, user_id

    def _prepare(self, request: ResponsesAgentRequest) -> tuple[str, list[Document], str]:
        """Trace tags/metadataの一括設定 + Retriever呼び出し + メッセージ組み立てをまとめて行う。

        predict/predict_streamの両方から呼ばれる共通処理。ユーザー権限判定
        （get_user_clearance_level呼び出し）とプロンプトのバージョン解決は、ここで一度だけ
        行った結果をtags/metadataとRetriever呼び出しの両方に使い回す（重複呼び出し防止）。
        """
        question = self._question(request)
        is_admin, visible_departments = _get_user_clearance(self._client)
        session_type = "multi_turn" if len(request.input) > 1 else "single_turn"
        system_prompt, prompt_version = _load_system_prompt()
        session_id, user_id = self._resolve_session_and_user(request)

        # ★処理開始時に一括設定。以降のRetriever呼び出し（_search_chunks）では
        # tags/metadataの重複設定を行わない。
        mlflow.update_current_trace(
            tags=_build_trace_tags(
                is_admin=is_admin,
                visible_departments=visible_departments,
                session_type=session_type,
            ),
            metadata=_build_trace_metadata(prompt_version=prompt_version),
            session_id=session_id,
            user=user_id,
        )

        documents = _search_chunks(
            question,
            num_results=RETRIEVER_TOP_K,
            client=self._client,
            is_admin=is_admin,
            visible_departments=visible_departments,
        )
        messages = _build_messages(question, documents, system_prompt)
        return question, documents, messages

    def predict(self, request: ResponsesAgentRequest) -> ResponsesAgentResponse:
        _question, _documents, messages = self._prepare(request)
        answer = self.llm.invoke(messages)
        return ResponsesAgentResponse(
            output=[self.create_text_output_item(text=answer.content, id="answer")]
        )

    def predict_stream(self, request: ResponsesAgentRequest):
        _question, _documents, messages = self._prepare(request)
        for chunk in self.llm.stream(messages):
            if chunk.content:
                yield ResponsesAgentStreamEvent(
                    **self.create_text_delta(delta=chunk.content, item_id="answer")
                )
        yield ResponsesAgentStreamEvent(
            type="response.output_item.done",
            item=self.create_text_output_item(text="", id="answer"),
        )


AGENT = RagAgent()
mlflow.models.set_model(AGENT)
