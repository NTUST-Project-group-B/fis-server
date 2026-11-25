"""命令列提問(最小 Agent 實驗步驟 4)。

在 backend-api/ 底下執行:
    uv run python -m experiments.agent_min.ask "魚缸現在正常嗎?" --scenario temp_high

- --scenario:假魚缸狀態。可用 normal、temp_high、ph_stuck、offline,預設 normal。
- --model:Gemini 模型 ID。預設讀 .env 的 GEMINI_MODEL。
- 每次問答寫一行紀錄到 experiments/agent_min/results/。這個資料夾不進 git。

只送假資料和測試問題給 Gemini。理由：免費方案會用送出的內容改進產品。
"""

import argparse
import asyncio
import json
import logging
import sys
from datetime import datetime
from pathlib import Path

from app.config import get_settings
from app.llm_orchestrator.fallback import REASON_LABELS
from app.llm_orchestrator.gemini import GeminiModel
from app.llm_orchestrator.loop import AgentResult, run_agent
from app.llm_orchestrator.record import append_jsonl
from app.llm_tools.fake_data import DEVICE_ID, SCENARIOS, FakeTankDataSource, make_snapshot
from app.llm_tools.registry import build_registry
from experiments.agent_min.run_eval import eval_limits

RESULTS_DIR = Path(__file__).parent / "results"


def main() -> None:
    # Windows 終端機預設 cp950,不改的話中文會變亂碼
    sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.WARNING)

    parser = argparse.ArgumentParser(description="對假魚缸提問")
    parser.add_argument("question")
    parser.add_argument("--scenario", choices=list(SCENARIOS), default="normal")
    parser.add_argument("--model", help="Gemini 模型 ID。預設讀 .env 的 GEMINI_MODEL")
    args = parser.parse_args()

    settings = get_settings()
    if settings.gemini_api_key is None:
        sys.exit("沒有設定 GEMINI_API_KEY。請在 backend-api/.env 加上金鑰。")
    model = GeminiModel(
        settings.gemini_api_key.get_secret_value(),
        args.model or settings.gemini_model,
        min_interval_s=settings.gemini_min_interval_s,
    )

    # 現在時間固定成程式啟動的時間。假資料的「幾分鐘前」才會跟情境一致
    now = datetime.now().astimezone()
    registry = build_registry(FakeTankDataSource(make_snapshot(args.scenario, now)), DEVICE_ID, clock=lambda: now)

    log_path = RESULTS_DIR / f"ask_{now:%Y%m%d}.jsonl"

    def record(result: AgentResult) -> None:
        append_jsonl(log_path, {**result.to_record(), "scenario": args.scenario, "source": "ask"})

    limits = eval_limits(settings.gemini_min_interval_s)
    result = asyncio.run(run_agent(args.question, model, registry, limits=limits, recorder=record))
    print_result(result, args.scenario, log_path)


def print_result(r: AgentResult, scenario: str, log_path: Path) -> None:
    print(f"問題:{r.question}")
    print(f"情境:{scenario}  模型:{r.model}")
    print("--- 工具呼叫 ---")
    if not r.tool_calls:
        print("(沒有呼叫工具)")
    for i, c in enumerate(r.tool_calls, 1):
        status = "錯誤" if c.is_error else "成功"
        print(f"{i}. {c.name} 參數:{json.dumps(c.arguments, ensure_ascii=False)} {status} {c.ms} 毫秒")
        result = c.result if isinstance(c.result, str) else json.dumps(c.result, ensure_ascii=False)
        print(f"   結果:{result[:200]}{'…' if len(result) > 200 else ''}")
    print("--- 回答 ---")
    print(r.answer)
    print("--- 統計 ---")
    print(
        f"輪數 {r.rounds},耗時 {r.total_ms / 1000:.1f} 秒(其中等待 {r.wait_ms / 1000:.1f} 秒),"
        f"token 輸入 {r.tokens_in} / 輸出 {r.tokens_out}"
    )
    if r.used_fallback:
        print(f"改用模板：是。原因:{REASON_LABELS.get(r.fallback_reason, r.fallback_reason)}。細節:{r.fallback_detail}")
    else:
        print("改用模板：否")
    print(f"紀錄:{log_path}")


if __name__ == "__main__":
    main()
