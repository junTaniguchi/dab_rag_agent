"""Unity AI Gateway (`put_ai_gateway`) の各設定をAgent Serving Endpointに対して個別に試す。

前提1（README/依頼文）に書かれている通り、Agent Serving Endpoint（`agents.deploy()` が
作成するエンドポイント）に対して Guardrails / Rate Limits / Fallback が実際に効くかは
2026-07時点で未確定とされていたため、ここでは各設定を **個別に** `put_ai_gateway` で
試し、成功/失敗をそのまま標準出力とREADMEに記録する方針にしている
（1つの呼び出しに全部まとめると、どれが失敗要因か切り分けられなくなるため）。

再実行しやすいよう `agents.deploy()`（deploy.py）とは別スクリプトに分離している。
"""
from __future__ import annotations

import argparse
import json

from databricks.sdk import WorkspaceClient
from databricks.sdk.service.serving import (
    AiGatewayGuardrailParameters,
    AiGatewayGuardrailPiiBehavior,
    AiGatewayGuardrailPiiBehaviorBehavior,
    AiGatewayGuardrails,
    AiGatewayInferenceTableConfig,
    AiGatewayRateLimit,
    AiGatewayRateLimitKey,
    AiGatewayRateLimitRenewalPeriod,
    AiGatewayUsageTrackingConfig,
    FallbackConfig,
)


def _try(label: str, fn) -> dict:
    try:
        fn()
        print(f"[OK] {label}")
        return {"label": label, "status": "OK"}
    except Exception as e:  # noqa: BLE001 - 実測結果をそのまま記録したいため意図的に広く捕捉
        print(f"[FAILED] {label}: {e}")
        return {"label": label, "status": "FAILED", "error": str(e)}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--endpoint_name", required=True)
    parser.add_argument("--output_json", default=None, help="結果をJSONファイルにも書き出す")
    args = parser.parse_args()

    w = WorkspaceClient()
    results = []

    def guardrails():
        w.serving_endpoints.put_ai_gateway(
            name=args.endpoint_name,
            guardrails=AiGatewayGuardrails(
                input=AiGatewayGuardrailParameters(
                    pii=AiGatewayGuardrailPiiBehavior(
                        behavior=AiGatewayGuardrailPiiBehaviorBehavior.BLOCK
                    )
                ),
                output=AiGatewayGuardrailParameters(
                    pii=AiGatewayGuardrailPiiBehavior(
                        behavior=AiGatewayGuardrailPiiBehaviorBehavior.BLOCK
                    )
                ),
            ),
        )

    def rate_limits():
        w.serving_endpoints.put_ai_gateway(
            name=args.endpoint_name,
            rate_limits=[
                AiGatewayRateLimit(
                    calls=100,
                    key=AiGatewayRateLimitKey.ENDPOINT,
                    renewal_period=AiGatewayRateLimitRenewalPeriod.MINUTE,
                )
            ],
        )

    def usage_tracking():
        w.serving_endpoints.put_ai_gateway(
            name=args.endpoint_name,
            usage_tracking_config=AiGatewayUsageTrackingConfig(enabled=True),
        )

    def inference_tables():
        w.serving_endpoints.put_ai_gateway(
            name=args.endpoint_name,
            inference_table_config=AiGatewayInferenceTableConfig(
                enabled=True, catalog_name="workspace", schema_name="rag_agent_dev"
            ),
        )

    def fallback():
        # Agent Serving EndpointはFMAPIエンドポイントそのものではないため、fallback先
        # served_entity名の指定方法が通常のModel Serving Endpointと同じで通るかどうかが
        # 未確認。ここでは同一エンドポイント名をfallback候補に指定するだけの最小構成で試す
        # （実際の運用ではfallback先に別モデルを用意する）。
        w.serving_endpoints.put_ai_gateway(
            name=args.endpoint_name,
            fallback_config=FallbackConfig(enabled=True),
        )

    for label, fn in [
        ("guardrails (PII block, input/output)", guardrails),
        ("rate_limits (100 calls/min per endpoint)", rate_limits),
        ("usage_tracking_config", usage_tracking),
        ("inference_table_config", inference_tables),
        ("fallback_config", fallback),
    ]:
        results.append(_try(label, fn))

    print(json.dumps(results, ensure_ascii=False, indent=2))
    if args.output_json:
        with open(args.output_json, "w") as f:
            json.dump(results, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
