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
import os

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
def _search_chunks(query: str, num_results: int, client: WorkspaceClient) -> list[Document]:
    is_admin, visible_departments = _get_user_clearance(client)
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

_DEFAULT_SYSTEM_PROMPT = """あなたはAcme Analyticsの社内向けRAGアシスタントです。
以下の制約を必ず守って回答してください。
1. 提供された検索結果（コンテキスト）に書かれている内容のみに基づいて回答すること。
   コンテキストに答えがない場合は、推測せずに「関連する社内文書が見つかりませんでした」と答える。
2. 回答の末尾に、根拠にした文書の出典を doc_path（または file_name）で必ず明記すること。
3. 検索結果はあなたが閲覧権限を持つ範囲に既に絞り込まれている。フィルタされて見えていない
   情報について尋ねられた場合も、権限外の内容を推測して補完しないこと。
"""


def _load_system_prompt() -> str:
    # ★実機での発見: UC登録プロンプトは version を省略すると load_prompt が常に None を
    # 返す（「最新版」に自動解決されない）。`prompts:/<name>@production` というエイリアスURIで
    # 解決する必要がある（prompts.py の register_default_prompt が production エイリアスを
    # 更新する）。
    try:
        mlflow.set_registry_uri("databricks-uc")
        prompt_uc_name = f"{_catalog()}.{_own_schema()}.{_PROMPT_NAME}"
        prompt_version = mlflow.genai.load_prompt(f"prompts:/{prompt_uc_name}@production", allow_missing=True)
        if prompt_version is not None:
            return prompt_version.template
    except Exception:
        pass
    return _DEFAULT_SYSTEM_PROMPT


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


def _build_messages(question: str, documents: list[Document]) -> list[dict]:
    context = _format_context(documents)
    return [
        {"role": "system", "content": _load_system_prompt()},
        {
            "role": "user",
            "content": f"検索結果:\n{context}\n\n質問: {question}",
        },
    ]


class RagAgent(ResponsesAgent):
    def __init__(self):
        self.llm = ChatDatabricks(model=_llm_endpoint(), temperature=0.1)
        self._client = WorkspaceClient()

    def _question(self, request: ResponsesAgentRequest) -> str:
        return request.input[-1].content

    def predict(self, request: ResponsesAgentRequest) -> ResponsesAgentResponse:
        question = self._question(request)
        documents = _search_chunks(question, num_results=5, client=self._client)
        messages = _build_messages(question, documents)
        answer = self.llm.invoke(messages)
        return ResponsesAgentResponse(
            output=[self.create_text_output_item(text=answer.content, id="answer")]
        )

    def predict_stream(self, request: ResponsesAgentRequest):
        question = self._question(request)
        documents = _search_chunks(question, num_results=5, client=self._client)
        messages = _build_messages(question, documents)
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
