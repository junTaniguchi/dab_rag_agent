"""MLflow Prompt Registry によるシステムプロンプトのバージョン管理（項目6）。

`mlflow.genai.register_prompt` / `mlflow.genai.load_prompt` を使い、UC上に
`<catalog>.<schema>.rag_agent_system_prompt` としてプロンプトを登録する
（`mlflow.set_registry_uri("databricks-uc")` が前提）。

agent.py はデプロイ時に固定されたプロンプト文字列を埋め込むのではなく、都度
Registryから読む（agent.py内に同等ロジックを自己完結で持たせている。理由は
agent.py冒頭のコメント参照）。プロンプトを改訂したい場合は register_default_prompt() を
新しい commit_message で再実行すればよく、Agentの再デプロイ（agents.deploy）と
プロンプト改訂を独立にリリースできる。

deploy.py（models-from-codeの特殊ローダーを経由しない通常スクリプト）専用のヘルパー。
"""
from __future__ import annotations

import os

import mlflow

PROMPT_NAME = "rag_agent_system_prompt"

DEFAULT_TEMPLATE = """あなたはAcme Analyticsの社内向けRAGアシスタントです。
以下の制約を必ず守って回答してください。
1. 提供された検索結果（コンテキスト）に書かれている内容のみに基づいて回答すること。
   コンテキストに答えがない場合は、推測せずに「関連する社内文書が見つかりませんでした」と答える。
2. 回答の末尾に、根拠にした文書の出典を doc_path（または file_name）で必ず明記すること。
3. 検索結果はあなたが閲覧権限を持つ範囲に既に絞り込まれている。フィルタされて見えていない
   情報について尋ねられた場合も、権限外の内容を推測して補完しないこと。
"""


def prompt_uc_name() -> str:
    catalog = os.environ.get("RAG_CATALOG", "workspace")
    schema = os.environ["RAG_SCHEMA"]
    return f"{catalog}.{schema}.{PROMPT_NAME}"


def register_default_prompt(commit_message: str = "initial version") -> None:
    """新しいバージョンを登録し、`production` エイリアスをそのバージョンに向ける。

    ★実機での発見: `mlflow.genai.load_prompt(name, allow_missing=True)` は、
    UC登録プロンプトに対して version を省略すると **常に None を返す**
    （「最新版」に自動解決されない）ことを実機で確認した
    （`mlflow.genai.register_prompt` で version=5 まで実際に作成した状態で、
    `load_prompt(name)` は None、`load_prompt(name, version=5)` は正しく取得できた）。
    そのため version番号をハードコードせずに「最新の公開版」を読みたい場合は、
    エイリアス（`prompts:/<name>@production` のようなURI形式）で解決する必要がある。
    """
    mlflow.set_registry_uri("databricks-uc")
    result = mlflow.genai.register_prompt(
        name=prompt_uc_name(),
        template=DEFAULT_TEMPLATE,
        commit_message=commit_message,
    )
    mlflow.genai.set_prompt_alias(prompt_uc_name(), alias="production", version=result.version)
