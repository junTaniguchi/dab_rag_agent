"""log_model -> register_model -> agents.deploy() を実行するスクリプト。

`databricks bundle run rag_agent_deploy_job -t dev` から呼ばれる想定
（resources/rag_agent_deploy_job.job.yml）。

Free EditionのModel Serving endpoint数上限（README「事前調査で分かったこと」参照:
2026-07-24時点で19個のFMAPI系endpointが既にREADY状態。上限の具体的な数値は公式ドキュメントに
明記されていないため、実際にこのスクリプトを実行してエラーになるかどうかで確認する）に
注意しつつ実行すること。

★実機での発見（`__file__` はJobsのspark_python_taskでも使えない）:
project AのREADMEはLakeflow Declarative Pipelinesの変換ファイルで `__file__` が
未定義になる制約を報告していたが、通常のJobs（`spark_python_task`）でも同じ
`NameError: name '__file__' is not defined` が実際に発生することを確認した
（実行時のトレースが `~/.ipykernel/<id>/command--1-...` という合成ファイル名で
`exec(compile(...))` されており、Lakeflowの変換ファイルと同じ実行方式だったため）。
そのためproject Aのseed_sample_data.py等と同じパターンに倣い、自己位置ではなく
`--src_root`（job.yml側で `${workspace.file_path}/src` を渡す）を明示的な引数として
受け取る設計にしている。
"""
from __future__ import annotations

import argparse
import os
import sys


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--src_root", required=True, help="src/ ディレクトリの絶対パス（${workspace.file_path}/src）")
    parser.add_argument("--catalog", default="workspace")
    parser.add_argument("--upstream_schema", required=True)
    parser.add_argument("--schema", required=True)
    parser.add_argument("--warehouse_id", required=True)
    parser.add_argument("--llm_endpoint", required=True)
    parser.add_argument("--agent_model_name", default="rag_agent")
    # MLflow Trace tags/metadata（agent.py の _build_trace_tags / _build_trace_metadata 参照）に
    # 埋め込む値。environment/pipeline_versionはdatabricks.ymlのtarget別変数から渡される。
    parser.add_argument("--environment", default="dev")
    parser.add_argument("--pipeline_version", default="v1")
    args = parser.parse_args()

    sys.path.insert(0, args.src_root)

    import mlflow
    from databricks import agents
    from mlflow.models.resources import (
        DatabricksFunction,
        DatabricksServingEndpoint,
        DatabricksSQLWarehouse,
        DatabricksVectorSearchIndex,
    )

    agent_source = os.path.join(args.src_root, "rag_agent", "agent.py")

    # agent.py は import 時に config.* を読むため、log_model 実行プロセス自身にも
    # 同じ環境変数を設定しておく（signature推論・ローカル動作確認のため）。
    os.environ["RAG_CATALOG"] = args.catalog
    os.environ["RAG_UPSTREAM_SCHEMA"] = args.upstream_schema
    os.environ["RAG_SCHEMA"] = args.schema
    os.environ["RAG_WAREHOUSE_ID"] = args.warehouse_id
    os.environ["RAG_LLM_ENDPOINT"] = args.llm_endpoint
    os.environ["RAG_ENVIRONMENT"] = args.environment
    os.environ["RAG_PIPELINE_VERSION"] = args.pipeline_version

    mlflow.set_registry_uri("databricks-uc")
    # spark_python_task（notebookではない素のJobタスク）にはデフォルトのMLflow experimentが
    # 紐付いていないため、mlflow.start_run() が `RESOURCE_DOES_NOT_EXIST: Could not find
    # experiment with ID None.` になることを実機で確認した。明示的に設定する必要がある。
    # ネストしたパス（例: /Shared/dab_rag_agent/deploy_x）は親ディレクトリが無いと
    # `NOT_FOUND: Parent directory does not exist` になることも実機で確認したため、
    # /Shared 直下のフラットな名前にしている（/Shared自体はワークスペースに既定で存在する）。
    mlflow.set_experiment(f"/Shared/dab_rag_agent_deploy_{args.schema}")

    index_fullname = f"{args.catalog}.{args.upstream_schema}.rag_document_chunks_index"
    clearance_fn_fullname = f"{args.catalog}.{args.schema}.get_user_clearance_level"

    # 項目6 / STEP08（MLflow Prompt Registry）: システムプロンプトをUCに版管理登録し、
    # `production` エイリアスを新しいバージョンへ向ける。
    # ★登録・公開フローの順序保証: 必ず log_model / register_model / agents.deploy() より
    # 前に実行する。register_default_prompt() が失敗した場合は RuntimeError を送出し、
    # ここで deploy.py 全体を停止させる（プロンプトが未登録・エイリアス未設定のまま
    # Agentだけがデプロイされる状態を防ぐため）。
    # deploy.py は models-from-code の特殊ローダーを経由しない通常のスクリプトなので、
    # ここでの `rag_agent` パッケージimportはagent.py側の問題（agent.py冒頭のコメント参照）の
    # 影響を受けない。
    from rag_agent.prompts import register_default_prompt

    register_default_prompt(commit_message=f"rag_agent_deploy_job run (endpoint={args.schema}_{args.agent_model_name})")

    with mlflow.start_run(run_name="rag_agent_deploy"):
        logged = mlflow.pyfunc.log_model(
            name="rag_agent",
            python_model=agent_source,
            # agent.py は意図的に自己完結（sibling importなし）にしてある。
            # 理由はagent.py冒頭のコメント参照（永続ジョブ経由でのMLflow Models-from-code
            # ローディングが兄弟モジュールimportで再現性のある失敗をしたため）。
            # そのため code_paths は不要。
            pip_requirements=[
                "mlflow>=3.0",
                "databricks-sdk",
                "databricks-langchain",
                "langchain",
            ],
            # 依存リソースを宣言しておくと、agents.deploy() 後のエンドポイントに
            # 必要なUCオブジェクトへのアクセス権限（サービスプリンシパル用トークン）が
            # 自動注入される。
            resources=[
                DatabricksVectorSearchIndex(index_name=index_fullname),
                DatabricksServingEndpoint(endpoint_name=args.llm_endpoint),
                DatabricksSQLWarehouse(warehouse_id=args.warehouse_id),
                DatabricksFunction(function_name=clearance_fn_fullname),
            ],
        )

        uc_model_name = f"{args.catalog}.{args.schema}.{args.agent_model_name}"
        registered = mlflow.register_model(logged.model_uri, uc_model_name)

        # endpoint_name を明示しておくと、後続の configure_gateway.py
        # (rag_agent_deploy_job の2つ目のタスク) が同じ名前を確実に参照できる。
        # 省略した場合 agents.deploy() が自動命名するため、dev/prod 間で名前がブレる。
        endpoint_name = f"{args.schema}_{args.agent_model_name}"
        deployment = agents.deploy(
            model_name=uc_model_name,
            model_version=int(registered.version),
            endpoint_name=endpoint_name,
            environment_vars={
                "RAG_CATALOG": args.catalog,
                "RAG_UPSTREAM_SCHEMA": args.upstream_schema,
                "RAG_SCHEMA": args.schema,
                "RAG_WAREHOUSE_ID": args.warehouse_id,
                "RAG_LLM_ENDPOINT": args.llm_endpoint,
                "RAG_ENVIRONMENT": args.environment,
                "RAG_PIPELINE_VERSION": args.pipeline_version,
                "RAG_AGENT_NAME": args.agent_model_name,
                # Trace metadata の model_version（agent.py の _model_version 参照）。
                # register_model の戻り値をそのままデプロイ済みエンドポイントへ注入することで、
                # そのエンドポイントが生成するTraceを常に正しいUCモデルバージョンで
                # group byできるようにする。
                "RAG_MODEL_VERSION": str(registered.version),
            },
            scale_to_zero=True,
        )
        print(f"deployed endpoint: {deployment.endpoint_name}")


if __name__ == "__main__":
    main()
