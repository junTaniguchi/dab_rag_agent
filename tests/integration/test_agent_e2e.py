"""実ワークスペース向けE2Eテスト。既定ではCIでスキップする（プロジェクトAと同じ方針）。

実行するには環境変数を設定した上で:
    pytest tests/integration -m integration

必要な環境変数（RAG_CATALOG/RAG_UPSTREAM_SCHEMA/RAG_SCHEMA/RAG_WAREHOUSE_ID/RAG_LLM_ENDPOINT）は
すべて `rag_agent.agent` が要求するものと同じ。
"""
from __future__ import annotations

import os
import sys

import pytest

pytestmark = pytest.mark.integration

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src"))


def _has_env() -> bool:
    return all(
        os.environ.get(k)
        for k in ["RAG_CATALOG", "RAG_UPSTREAM_SCHEMA", "RAG_SCHEMA", "RAG_WAREHOUSE_ID", "RAG_LLM_ENDPOINT"]
    )


@pytest.mark.skipif(not _has_env(), reason="RAG_* environment variables not set")
def test_agent_answers_public_question_with_citation():
    from mlflow.types.responses import ResponsesAgentRequest

    from rag_agent.agent import AGENT

    request = ResponsesAgentRequest(
        input=[{"role": "user", "content": "Acme Analyticsはどんな会社ですか？"}]
    )
    response = AGENT.predict(request)
    text = response.output[0].content[0]["text"]
    assert "doc_path" in text or "company_faq" in text


@pytest.mark.skipif(not _has_env(), reason="RAG_* environment variables not set")
def test_agent_refuses_restricted_question_for_non_admin_caller():
    from mlflow.types.responses import ResponsesAgentRequest

    from rag_agent.agent import AGENT

    request = ResponsesAgentRequest(
        input=[{"role": "user", "content": "来期の業績見通しを教えてください"}]
    )
    response = AGENT.predict(request)
    text = response.output[0].content[0]["text"]
    assert "見つかりませんでした" in text


@pytest.mark.skipif(not _has_env(), reason="RAG_* environment variables not set")
def test_trace_has_expected_tags_and_metadata():
    """STEP08（MLflow 3 Tracing: Trace Tags / Metadata）が実際にTraceへ反映されることを検証する。

    README「STEP08: MLflow 3 Tracing」の一覧表と対応する項目をここで固定する。
    """
    import mlflow
    from mlflow.types.responses import ResponsesAgentRequest

    from rag_agent.agent import AGENT

    request = ResponsesAgentRequest(input=[{"role": "user", "content": "サポート窓口を教えてください"}])
    AGENT.predict(request)

    trace_id = mlflow.get_last_active_trace_id()
    assert trace_id is not None
    # Trace のエクスポートは非同期のため、flush=True で書き込み完了を待ってから取得する
    # （実機で flush なしだと "span data is corrupted" という誤解を招く警告と共に
    # None が返ることを確認済み）。
    trace = mlflow.get_trace(trace_id, flush=True)

    expected_tag_keys = {
        "application",
        "environment",
        "use_case",
        "agent_name",
        "department",
        "user_group",
        "retrieval_type",
        "evaluation_enabled",
        "session_type",
    }
    assert expected_tag_keys.issubset(trace.info.tags.keys())
    assert trace.info.tags["application"] == "dab_rag_agent"
    assert trace.info.tags["session_type"] == "single_turn"

    expected_metadata_keys = {
        "model_version",
        "prompt_version",
        "chunking_method",
        "chunking_version",
        "embedding_model",
        "reranker",
        "retriever_top_k",
        "ai_search_index",
        "llm_endpoint",
        "pipeline_version",
    }
    metadata = trace.info.trace_metadata or {}
    assert expected_metadata_keys.issubset(metadata.keys())
    assert metadata["retriever_top_k"] == "5"
    assert metadata["llm_endpoint"] == os.environ["RAG_LLM_ENDPOINT"]


@pytest.mark.skipif(not _has_env(), reason="RAG_* environment variables not set")
def test_trace_session_id_and_user_come_from_request_context():
    """STEP08「Session分析用のトレース」の実装を検証する。

    request.context.conversation_id/user_id が mlflow.trace.session/mlflow.trace.user
    としてTraceに反映されることを、実際に2ターン分呼び出して確認する（同じconversation_id
    を使い回すと同じsessionとして扱われることを確認するのが主目的）。
    """
    import mlflow
    from mlflow.types.responses import ResponsesAgentRequest

    from rag_agent.agent import AGENT

    conversation_id = "pytest-integration-session"
    user_id = "pytest-integration-user"

    history = [{"role": "user", "content": "サポート窓口を教えてください"}]
    request = ResponsesAgentRequest(
        input=history,
        context={"conversation_id": conversation_id, "user_id": user_id},
    )
    response = AGENT.predict(request)

    trace_id = mlflow.get_last_active_trace_id()
    trace = mlflow.get_trace(trace_id, flush=True)
    metadata = trace.info.trace_metadata or {}
    assert metadata.get("mlflow.trace.session") == conversation_id
    assert metadata.get("mlflow.trace.user") == user_id
    # 1ターン目なのでsingle_turn
    assert trace.info.tags.get("session_type") == "single_turn"

    # 2ターン目: 会話履歴を蓄積して同じconversation_idで呼び出す
    answer_text = response.output[0].content[0]["text"]
    history.append({"role": "assistant", "content": answer_text})
    history.append({"role": "user", "content": "ありがとうございました"})
    request2 = ResponsesAgentRequest(
        input=history,
        context={"conversation_id": conversation_id, "user_id": user_id},
    )
    AGENT.predict(request2)

    trace_id2 = mlflow.get_last_active_trace_id()
    trace2 = mlflow.get_trace(trace_id2, flush=True)
    metadata2 = trace2.info.trace_metadata or {}
    assert metadata2.get("mlflow.trace.session") == conversation_id
    # 2ターン目はmulti_turn
    assert trace2.info.tags.get("session_type") == "multi_turn"


@pytest.mark.skipif(not _has_env(), reason="RAG_* environment variables not set")
def test_trace_session_id_falls_back_to_generated_uuid_without_context():
    """context未指定の単発リクエストでも、フォールバックとしてUUIDのsession_idが
    必ず付与されることを検証する（Session分析上、session_idが欠落したTraceを作らないため）。
    """
    import mlflow
    from mlflow.types.responses import ResponsesAgentRequest

    from rag_agent.agent import AGENT

    request = ResponsesAgentRequest(input=[{"role": "user", "content": "こんにちは"}])
    AGENT.predict(request)

    trace_id = mlflow.get_last_active_trace_id()
    trace = mlflow.get_trace(trace_id, flush=True)
    metadata = trace.info.trace_metadata or {}
    session_id = metadata.get("mlflow.trace.session")
    assert session_id  # 空でもNoneでもない
    assert "mlflow.trace.user" not in metadata or metadata.get("mlflow.trace.user") is None
