"""跑題組，產出比較表(最小 Agent 實驗步驟 5)。

在 backend-api/ 底下執行:
    uv run python -m experiments.agent_min.run_eval                        # 12 題，每題 3 次
    uv run python -m experiments.agent_min.run_eval --cases 1,3,8 --repeats 1
    uv run python -m experiments.agent_min.run_eval --model gemini-3.8-flash --min-interval 13 --cases 8 --repeats 5
    uv run python -m experiments.agent_min.run_eval --provider ollama --model gemma4:e4b --num-gpu 35   # 本機 Ollama(步驟 6)
    uv run python -m experiments.agent_min.run_eval --summarize <紀錄檔.jsonl>   # 只重算比較表

輸出在 experiments/agent_min/results/,不進 git:
- eval_<模型>_<時間>.jsonl:每次問答一行
- eval_<模型>_<時間>.md:比較表和人工複查表

只送假資料和測試問題給 Gemini。理由：免費方案會用送出的內容改進產品。
"""

import argparse
import asyncio
import json
import logging
import re
import sys
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

from app.config import get_settings
from app.llm_orchestrator.gemini import GeminiModel
from app.llm_orchestrator.loop import AgentResult, LoopLimits, run_agent
from app.llm_orchestrator.models import ChatModel
from app.llm_orchestrator.ollama import OllamaModel
from app.llm_orchestrator.record import append_jsonl
from app.llm_tools.fake_data import DEVICE_ID, FakeTankDataSource, make_snapshot
from app.llm_tools.registry import build_registry
from experiments.agent_min.checks import Case, load_cases, model_seconds, summarize, tool_selection_ok

HERE = Path(__file__).parent
CASES_PATH = HERE / "cases.json"
RESULTS_DIR = HERE / "results"

OnResult = Callable[[Case, int, AgentResult], None]

PROVIDERS = ("gemini", "ollama")

# Ollama 的限制(規劃稿第 3.4 節)。理由：本機跑，一次回應可能要幾十秒
OLLAMA_LIMITS = LoopLimits(max_rounds=4, call_timeout_s=120.0, total_timeout_s=300.0)


def eval_limits(min_interval_s: float) -> LoopLimits:
    """依請求間隔放寬逾時。

    協調器的逾時包含模型實作裡的等待。間隔拉長時，不放寬的話，模型能用的時間會變少。
    例如間隔 13 秒、單次逾時 30 秒，模型只剩 17 秒，會思考的模型來不及回答。
    """
    base = LoopLimits()
    return LoopLimits(
        max_rounds=base.max_rounds,
        call_timeout_s=base.call_timeout_s + min_interval_s,
        total_timeout_s=base.total_timeout_s + base.max_rounds * min_interval_s,
    )


def build_model(
    provider: str, model_id: str | None, *, min_interval_s: float | None = None, num_gpu: int | None = None
) -> tuple[ChatModel, LoopLimits]:
    """依 provider 建立模型，並回傳對應的迴圈限制。"""
    settings = get_settings()
    if provider == "ollama":
        layers = num_gpu if num_gpu is not None else settings.ollama_num_gpu
        options = {"num_gpu": layers} if layers is not None else None
        model = OllamaModel(model_id or settings.ollama_model, base_url=settings.ollama_base_url, options=options)
        return model, OLLAMA_LIMITS
    if provider != "gemini":
        raise ValueError(f"不認得的 provider:{provider}")
    if settings.gemini_api_key is None:
        sys.exit("沒有設定 GEMINI_API_KEY。請在 backend-api/.env 加上金鑰。")
    interval = min_interval_s if min_interval_s is not None else settings.gemini_min_interval_s
    model = GeminiModel(settings.gemini_api_key.get_secret_value(), model_id or settings.gemini_model, min_interval_s=interval)
    return model, eval_limits(interval)


def prepare(model: ChatModel) -> None:
    """Ollama 先載入模型。理由：第 1 題的耗時才不會包含載入時間。"""
    if isinstance(model, OllamaModel):
        print(f"載入 {model.name}…", flush=True)
        print(f"載入完成，花了 {asyncio.run(model.load()):.1f} 秒", flush=True)


def file_safe(name: str) -> str:
    """模型名稱轉成可以當檔名的字串。理由:Windows 檔名不能有冒號，例如 qwen3.5:4b"""
    return re.sub(r"[^A-Za-z0-9._-]", "-", name)


async def run_cases(
    cases: list[Case],
    model: ChatModel,
    *,
    repeats: int,
    now: datetime,
    limits: LoopLimits,
    on_result: OnResult,
    rate_limit_wait_s: float = 65.0,
    max_rate_limit_retries: int = 2,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> bool:
    """依序跑每一題。回傳 True 表示全部跑完;False 表示碰到請求上限，中途停止。

    碰到請求上限的那次不記錄，等一下再重跑同一題。
    理由：額度用完不是模型的問題，記錄下來會讓比較結果失真。
    """
    for case in cases:
        registry = build_registry(FakeTankDataSource(make_snapshot(case.scenario, now)), DEVICE_ID, clock=lambda: now)
        for rep in range(1, repeats + 1):
            for attempt in range(max_rate_limit_retries + 1):
                result = await run_agent(case.question, model, registry, limits=limits)
                if result.fallback_reason != "rate_limited":
                    break
                if attempt < max_rate_limit_retries:
                    print(f"題 {case.id} 碰到請求上限。{rate_limit_wait_s:.0f} 秒後重跑", flush=True)
                    await sleep(rate_limit_wait_s)
            else:
                print(f"題 {case.id} 連續碰到請求上限，可能已達每日上限。停止。", flush=True)
                return False
            on_result(case, rep, result)
    return True


def main() -> None:
    # Windows 終端機預設 cp950,不改的話中文會變亂碼
    sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.WARNING)

    parser = argparse.ArgumentParser(description="跑最小 Agent 實驗的題組")
    parser.add_argument("--provider", choices=PROVIDERS, default="gemini", help="模型服務。預設 gemini")
    parser.add_argument("--model", help="模型名稱。預設讀 .env 的 GEMINI_MODEL 或 OLLAMA_MODEL")
    parser.add_argument("--repeats", type=int, default=3, help="每題跑幾次。預設 3")
    parser.add_argument("--cases", help="只跑這些題，例如 1,3,8。預設全部")
    parser.add_argument("--summarize", type=Path, help="只讀這個紀錄檔重算比較表，不呼叫模型")
    parser.add_argument(
        "--min-interval", type=float,
        help="Gemini 兩次請求的最短間隔(秒)。預設讀 .env 的 GEMINI_MIN_INTERVAL_S。3.8 Flash 每分鐘 5 次，建議 13",
    )
    parser.add_argument("--num-gpu", type=int, help="Ollama 放上顯卡的層數。預設讀 .env 的 OLLAMA_NUM_GPU")
    args = parser.parse_args()

    cases = load_cases(CASES_PATH)
    if args.summarize:
        records = [json.loads(line) for line in args.summarize.read_text(encoding="utf-8").splitlines() if line]
        out = args.summarize.with_suffix(".md")
        out.write_text(summarize(records, cases, f"比較表:{args.summarize.stem}"), encoding="utf-8")
        print(f"比較表:{out}")
        return

    if args.cases:
        wanted = {int(x) for x in args.cases.split(",")}
        cases = [c for c in cases if c.id in wanted]

    model, limits = build_model(args.provider, args.model, min_interval_s=args.min_interval, num_gpu=args.num_gpu)
    model_id = model.name
    prepare(model)
    # 速度跟放上顯卡的層數有關，所以寫進紀錄
    model_options = {"ollama_options": model.options} if isinstance(model, OllamaModel) else {}

    now = datetime.now().astimezone()
    stem = f"eval_{file_safe(model_id)}_{now:%Y%m%d_%H%M%S}"
    jsonl_path = RESULTS_DIR / f"{stem}.jsonl"
    total = len(cases) * args.repeats
    # 推估：每次問答平均約 2 次請求
    print(f"模型 {model_id},{len(cases)} 題 × {args.repeats} 次 = {total} 次問答，約 {total * 2} 次請求", flush=True)

    records: list[dict] = []
    done = 0

    def on_result(case: Case, rep: int, result: AgentResult) -> None:
        nonlocal done
        done += 1
        record = {
            **result.to_record(), "case_id": case.id, "repeat": rep, "scenario": case.scenario, "source": "eval",
            "provider": args.provider, **model_options,
        }
        append_jsonl(jsonl_path, record)
        records.append(record)
        ok = tool_selection_ok(case, record)
        tool_text = {True: "正確", False: "錯誤", None: "不評分"}[ok]
        fallback = f",改用模板({result.fallback_reason})" if result.used_fallback else ""
        print(
            f"[{done}/{total}] 題 {case.id} 第 {rep} 次：工具{tool_text},{result.rounds} 輪,"
            f"{model_seconds(record):.1f} 秒{fallback}",
            flush=True,
        )

    finished = asyncio.run(
        run_cases(cases, model, repeats=args.repeats, now=now, limits=limits, on_result=on_result)
    )

    md_path = RESULTS_DIR / f"{stem}.md"
    md_path.write_text(summarize(records, cases, f"比較表:{stem}"), encoding="utf-8")
    print(f"{'全部跑完' if finished else '中途停止'}。紀錄:{jsonl_path}", flush=True)
    print(f"比較表:{md_path}", flush=True)


if __name__ == "__main__":
    main()
