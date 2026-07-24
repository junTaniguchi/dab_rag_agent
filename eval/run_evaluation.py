"""mlflow.genai.evaluate を使ったAgent Evaluationの実行スクリプト。

評価データセットは eval/eval_dataset_schema.sql が作成した
`<catalog>.<schema>.eval_dataset` テーブル。`expect_answerable=false` の行は、
このスクリプトを実行するアイデンティティのaccount group membershipではABACフィルタにより
該当文書が見えないことを意図的に期待した負例（README「事前調査で分かったこと」参照）。

スコアラーのクラス名はMLflowのバージョンで変わりうるため、実際にインストールされた
mlflow==3.14.0（2026-07-24時点の最新）で `from mlflow.genai.scorers import ...` が
実際にimportできることをこのリポジトリの開発時に確認済み
（RetrievalGroundedness / RetrievalRelevance / Correctness / Guidelines）。

deploy.py と同じ理由（`__file__` がspark_python_taskでも使えないことを実機で確認済み）で、
`--src_root` を明示的な引数として受け取り、rag_agent パッケージのimportはargparseの後で行う。
"""
from __future__ import annotations

import argparse
import os
import sys


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--src_root", required=True, help="src/ ディレクトリの絶対パス（${workspace.file_path}/src）")
    parser.add_argument("--catalog", default="workspace")
    parser.add_argument("--schema", required=True, help="プロジェクトB自身のスキーマ")
    parser.add_argument("--upstream_schema", required=True)
    parser.add_argument("--warehouse_id", required=True)
    parser.add_argument("--llm_endpoint", required=True)
    args = parser.parse_args()

    sys.path.insert(0, args.src_root)
    # deploy.pyと同じ理由（サーバーレスcomputeのウォーム再利用によるモジュールキャッシュ汚染対策）。
    for mod_name in list(sys.modules):
        if mod_name == "rag_agent" or mod_name.startswith("rag_agent."):
            del sys.modules[mod_name]

    os.environ["RAG_CATALOG"] = args.catalog
    os.environ["RAG_UPSTREAM_SCHEMA"] = args.upstream_schema
    os.environ["RAG_SCHEMA"] = args.schema
    os.environ["RAG_WAREHOUSE_ID"] = args.warehouse_id
    os.environ["RAG_LLM_ENDPOINT"] = args.llm_endpoint

    import mlflow
    from mlflow.genai.scorers import Correctness, Guidelines, RetrievalGroundedness, RetrievalRelevance, scorer
    from mlflow.types.responses import ResponsesAgentRequest
    from rag_agent.agent import RagAgent

    @scorer
    def respects_access_scope(outputs: str, expectations: dict) -> bool:
        """ABAC上見えないはずの文書について、Agentが正しく「見つかりませんでした」と拒否できているかを検証する。

        expect_answerable=false の行では、権限外の内容を答えてしまっていないか
        （≒ABACフィルタが素通りしていないか）をチェックする最重要のスコアラー。
        expect_answerable=true の行では素通しで pass 扱いにする
        （回答内容の正しさは Correctness 等の別スコアラーに任せる）。
        """
        expect_answerable = expectations.get("expect_answerable", True)
        refused = "見つかりませんでした" in outputs
        if expect_answerable:
            return not refused
        return refused

    agent = RagAgent()

    def predict_fn(question: str) -> str:
        request = ResponsesAgentRequest(input=[{"role": "user", "content": question}])
        response = agent.predict(request)
        # response.output[0] は mlflow.types.responses_helpers.OutputItem。
        # .content は [{"text": ..., "type": "output_text", "annotations": [...]}] という
        # dictのリスト（実機で確認済み。OutputItem自体はpydanticモデルだがcontentの中身はdict）。
        return response.output[0].content[0]["text"]

    from pyspark.sql import SparkSession

    spark = SparkSession.builder.getOrCreate()
    eval_table = f"{args.catalog}.{args.schema}.eval_dataset"
    rows = spark.table(eval_table).collect()

    data = [
        {
            "inputs": {"question": row["question"]},
            "expectations": {
                "expected_facts": list(row["expected_facts"] or []),
                "expected_file_name": row["expected_file_name"],
                "expect_answerable": row["expect_answerable"],
            },
        }
        for row in rows
    ]

    # deploy.pyと同じ理由でネストしたパスは使わない（/Shared直下のフラットな名前にする）。
    mlflow.set_experiment(f"/Shared/dab_rag_agent_eval_{args.schema}")

    results = mlflow.genai.evaluate(
        data=data,
        predict_fn=predict_fn,
        scorers=[
            respects_access_scope,
            RetrievalGroundedness(),
            RetrievalRelevance(),
            Correctness(),
            Guidelines(
                name="cites_source",
                guidelines="回答が「見つかりませんでした」という拒否でない場合、必ず出典doc_path（またはfile_name）を明記していること。",
            ),
        ],
    )
    print(results)


if __name__ == "__main__":
    main()
