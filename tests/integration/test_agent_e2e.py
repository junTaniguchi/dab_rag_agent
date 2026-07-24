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
