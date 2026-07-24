"""Managed MCP Server の URL パターン（実機確認済み）。

`search_chunks` 相当の実装（AI Search Indexへの類似検索 + ABAC filters組み立て）は
src/rag_agent/agent.py に自己完結の形でインライン実装している（agent.py冒頭のコメント参照:
`mlflow.pyfunc.log_model` が永続ジョブ経由でsibling importに失敗する実機問題を回避するため）。
このファイルにはMCPサーバー接続用のURL組み立てだけを残す。

★実機での発見（README「Managed MCPで判明した制約」参照）:
Managed MCP の vector-search ツール（`tools/list` で実機確認）の inputSchema は
`query` 文字列のみを受け付け、`filters` を渡す手段が無い
(`{"type":"object","required":["query"],"properties":{"query":{...}}}`)。
そのためMCP経由のツール呼び出しだけでは department/classification によるABAC絞り込みを
実現できず、Retriever本体（agent.py）は `WorkspaceClient().vector_search_indexes.query_index`
を直接呼ぶ方式を主経路にしている。ここで組み立てるMCP URLは、MCP対応のツール呼び出し
クライアント（Databricks Playground等）向けの補助経路として使う。
"""
from __future__ import annotations

import os

from databricks.sdk import WorkspaceClient


def mcp_server_urls() -> dict[str, str]:
    """このワークスペースで実機確認済みのManaged MCP Server URLパターン。"""
    w = WorkspaceClient()
    host = w.config.host.rstrip("/")
    catalog = os.environ.get("RAG_CATALOG", "workspace")
    upstream_schema = os.environ["RAG_UPSTREAM_SCHEMA"]
    own_schema = os.environ["RAG_SCHEMA"]
    return {
        "vector_search": f"{host}/api/2.0/mcp/vector-search/{catalog}/{upstream_schema}",
        "functions": f"{host}/api/2.0/mcp/functions/{catalog}/{own_schema}",
    }
