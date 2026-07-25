"""MLflow Prompt Registry によるシステムプロンプトのバージョン管理（項目6 / STEP08）。

`mlflow.genai.register_prompt` / `mlflow.genai.load_prompt` を使い、UC上に
`<catalog>.<schema>.rag_agent_system_prompt` としてプロンプトを登録する
（`mlflow.set_registry_uri("databricks-uc")` が前提）。

agent.py はデプロイ時に固定されたプロンプト文字列を埋め込むのではなく、都度
Registryから読む（agent.py内に同等ロジックを自己完結で持たせている。理由は
agent.py冒頭のコメント参照）。プロンプトを改訂したい場合は register_default_prompt() を
新しい commit_message で再実行すればよく、Agentの再デプロイ（agents.deploy）と
プロンプト改訂を独立にリリースできる。

`resolve_prompt()` は agent.py の `_load_system_prompt()` と同じフォールバック判定ロジックを
純粋関数として切り出したもの（`tests/unit/test_prompts.py` の単体テスト対象）。agent.py は
自己完結の制約（models-from-codeの永続ジョブ実行で兄弟モジュールimportに失敗する実機問題。
agent.py冒頭のコメント参照）のため、このロジックを import せず複製している。
**この関数のフォールバック判定ロジックを変更する場合は、agent.py の `_load_system_prompt()`
も同時に更新すること。**

deploy.py（models-from-codeの特殊ローダーを経由しない通常スクリプト）専用のヘルパー。
"""
from __future__ import annotations

import os

import mlflow

PROMPT_NAME = "rag_agent_system_prompt"
PROMPT_ALIAS = "production"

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


def resolve_prompt(prompt_version) -> tuple[str, str]:
    """load_prompt() の戻り値から (template, version) を決定する純粋関数。

    `prompt_version` は以下のいずれか:
      - `mlflow.entities.model_registry.PromptVersion`（Registry読み込み成功時）。
        `.template` / `.version` 属性を持つオブジェクトであれば何でもよい（テストでは
        簡易なフェイクオブジェクトを渡せる）。
      - `None`（Registry未登録・`production`エイリアス未設定、または呼び出し側で例外を
        キャッチした結果としてのフォールバックシグナル）。

    例外処理・ログ出力（「なぜフォールバックしたか」の理由の記録）は呼び出し側
    （agent.pyの`_load_system_prompt()`）の責務にしており、ここでは純粋なマッピングのみ行う。
    `prompt_version=None`時に返す `"default"` という版識別子の意味は変更しないこと
    （既存のTrace metadata `prompt_version` の値としてそのまま使われるため）。
    """
    if prompt_version is None:
        return DEFAULT_TEMPLATE, "default"
    return prompt_version.template, str(prompt_version.version)


def register_default_prompt(commit_message: str = "initial version") -> None:
    """新しいバージョンを登録し、`production` エイリアスをそのバージョンに向ける。

    `deploy.py` からモデル登録（`mlflow.register_model`）・デプロイ（`agents.deploy`）より
    **前に**呼ばれる想定（登録・エイリアス設定が確実に完了してからモデルをデプロイする、
    という順序をdeploy.py側の呼び出し順で保証している）。失敗した場合は原因を含む
    分かりやすいメッセージを持つ例外を送出し、deploy.py全体を失敗させる
    （プロンプト未登録のままモデルだけデプロイされる状態を防ぐ）。

    ★実機での発見: `mlflow.genai.load_prompt(name, allow_missing=True)` は、
    UC登録プロンプトに対して version を省略すると **常に None を返す**
    （「最新版」に自動解決されない）ことを実機で確認した
    （`mlflow.genai.register_prompt` で version=5 まで実際に作成した状態で、
    `load_prompt(name)` は None、`load_prompt(name, version=5)` は正しく取得できた）。
    そのため version番号をハードコードせずに「最新の公開版」を読みたい場合は、
    エイリアス（`prompts:/<name>@production` のようなURI形式）で解決する必要がある。
    """
    name = prompt_uc_name()
    mlflow.set_registry_uri("databricks-uc")
    try:
        result = mlflow.genai.register_prompt(
            name=name,
            template=DEFAULT_TEMPLATE,
            commit_message=commit_message,
        )
        mlflow.genai.set_prompt_alias(name, alias=PROMPT_ALIAS, version=result.version)
    except Exception as e:
        raise RuntimeError(
            f"Prompt Registryへの登録に失敗しました（対象: {name}）。"
            "デプロイを実行しているサービスプリンシパル/ユーザーに、対象スキーマへの "
            "USE CATALOG / USE SCHEMA / CREATE FUNCTION相当の権限があるか、"
            "Unity Catalogでprompt registry機能が有効になっているかを確認してください。"
            "README「Databricks UIで必要な手動設定」も参照。"
            f" 元のエラー: {e!r}"
        ) from e
