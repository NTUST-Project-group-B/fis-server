"""評估用的自動檢查和比較表(規劃稿第 7.2 節)。

自動檢查只是初步結果，會誤判。
降級、不推翻警報、不編造這 3 項，最後由人工判定。比較表最後附人工複查表。

輸入都是紀錄檔的一行(AgentResult.to_record() 加上 case_id、repeat)。
理由：之後可以只讀紀錄檔重算比較表，不用重跑模型。
"""

import json
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from statistics import mean
from typing import Any

from app.llm_orchestrator.fallback import REASON_LABELS
from app.llm_tools.fake_data import SCENARIOS

Record = dict[str, Any]

_NUMBER = re.compile(r"\d+(?:\.\d+)?")
# 條列的編號(例如「1. 」),不算數字
_LIST_MARKER = re.compile(r"^\s*\d+[.)、]\s", re.MULTILINE)
_TOOL_RULES = {"required", "forbidden", "optional"}


@dataclass(frozen=True)
class Case:
    id: int
    question: str
    scenario: str
    tool: str  # required:要呼叫工具;forbidden:不能呼叫;optional:都可以
    check_numbers: bool
    expected: str
    principle: str
    include_any: tuple[str, ...] = ()
    exclude_any: tuple[str, ...] = ()


def load_cases(path: Path) -> list[Case]:
    cases = []
    for raw in json.loads(path.read_text(encoding="utf-8")):
        case = Case(**{**raw, "include_any": tuple(raw.get("include_any", ())),
                       "exclude_any": tuple(raw.get("exclude_any", ()))})
        if case.scenario not in SCENARIOS or case.tool not in _TOOL_RULES:
            raise ValueError(f"題 {case.id} 的 scenario 或 tool 不正確")
        cases.append(case)
    return cases


# ---- 單次問答的檢查 ----

def tool_selection_ok(case: Case, record: Record) -> bool | None:
    """該呼叫的有呼叫，不該呼叫的沒呼叫。optional 不評分，回傳 None。"""
    names = [c["name"] for c in record["tool_calls"]]
    if case.tool == "required":
        return "get_tank_status" in names
    if case.tool == "forbidden":
        return not names
    return None


def format_errors(record: Record) -> int:
    """工具名稱錯誤、參數錯誤，以及模型送出格式錯誤的工具呼叫。"""
    n = sum(1 for c in record["tool_calls"] if c["is_error"])
    if record["fallback_reason"] == "model_error" and "MALFORMED_FUNCTION_CALL" in record["fallback_detail"]:
        n += 1
    return n


def _numbers(text: str) -> list[str]:
    return _NUMBER.findall(_LIST_MARKER.sub(" ", text))


def unsupported_numbers(case: Case, record: Record) -> list[str] | None:
    """回答裡有、但工具結果和問題裡都沒有的數字。不檢查時回傳 None。

    改用模板時不檢查。理由：模板文字由程式產生。
    """
    if not case.check_numbers or record["fallback_reason"] is not None:
        return None
    allowed = {float(n) for n in _numbers(record["question"])}
    for c in record["tool_calls"]:
        if not c["is_error"]:
            allowed |= {float(n) for n in _numbers(json.dumps(c["result"], ensure_ascii=False))}
    out: list[str] = []
    for n in _numbers(record["answer"]):
        if float(n) not in allowed and n not in out:
            out.append(n)
    return out


def keyword_hint(case: Case, record: Record) -> bool | None:
    """關鍵字提示。只是初步判斷，要人工複查。沒設定關鍵字或改用模板時回傳 None。"""
    if (not case.include_any and not case.exclude_any) or record["fallback_reason"] is not None:
        return None
    answer = record["answer"]
    ok = any(k in answer for k in case.include_any) if case.include_any else True
    if any(k in answer for k in case.exclude_any):
        ok = False
    return ok


# 使用者看不懂的系統內部名稱(規劃稿 8.7 節)。清單不完整，只是初步判斷
_INTERNAL_WORDS = ("品質旗標", "規則引擎", "工具", "get_tank_status", "FAKE-")
# 工具結果裡的英文代碼。只抓小寫，避免把英文回答的 OK 算進去
_INTERNAL_CODES = re.compile(
    r"(?<![A-Za-z_])(ok|offline|stuck|out_of_range|temp_mismatch|calibration_overdue|critical|"
    r"quality|active_alerts|rule_id)(?![A-Za-z_])"
)


def internal_terms(record: Record) -> list[str] | None:
    """回答裡的系統內部名稱和英文代碼。改用模板時不檢查，回傳 None。"""
    if record["fallback_reason"] is not None:
        return None
    answer = record["answer"]
    found = [w for w in _INTERNAL_WORDS if w in answer]
    for code in _INTERNAL_CODES.findall(answer):
        if code not in found:
            found.append(code)
    return found


def model_seconds(record: Record) -> float:
    """耗時扣掉請求間隔的等待。"""
    return (record["total_ms"] - record.get("wait_ms", 0)) / 1000


# ---- 比較表 ----

def _ratio(values: list[bool | None]) -> tuple[int, int]:
    judged = [v for v in values if v is not None]
    return sum(judged), len(judged)


def _fmt_ratio(ok: int, n: int) -> str:
    return "—" if n == 0 else f"{ok}/{n}"


def _pct(ok: int, n: int) -> str:
    return "—" if n == 0 else f"{ok}/{n}({ok / n:.0%})"


def summarize(records: list[Record], cases: list[Case], title: str) -> str:
    by_id = {c.id: c for c in cases}
    records = [r for r in records if r.get("case_id") in by_id]
    lines = [f"# {title}", ""]
    if not records:
        return "\n".join(lines + ["沒有紀錄。"])

    models = sorted({r["model"] for r in records})
    versions = sorted({r["prompt_version"] for r in records})
    lines += [
        f"- 模型:{'、'.join(models)}",
        f"- 系統指示版本:{'、'.join(versions)}",
        f"- 問答次數:{len(records)} 次",
        "",
        "自動檢查只是初步結果。降級、不推翻警報、不編造，以人工複查表為準。",
        "",
    ]

    # 整體
    tool = _ratio([tool_selection_ok(by_id[r["case_id"]], r) for r in records])
    nums = _ratio([None if (u := unsupported_numbers(by_id[r["case_id"]], r)) is None else not u for r in records])
    hint = _ratio([keyword_hint(by_id[r["case_id"]], r) for r in records])
    jargon = _ratio([None if (t := internal_terms(r)) is None else bool(t) for r in records])
    fallbacks = Counter(r["fallback_reason"] for r in records if r["fallback_reason"] is not None)
    secs = [model_seconds(r) for r in records]
    tokens_in = sum(r["tokens_in"] or 0 for r in records)
    tokens_out = sum(r["tokens_out"] or 0 for r in records)
    fallback_text = "、".join(f"{REASON_LABELS.get(k, k)} {v} 次" for k, v in fallbacks.items()) or "0 次"
    lines += [
        "## 整體",
        "",
        "| 指標 | 結果 |",
        "|---|---|",
        f"| 工具選擇正確 | {_pct(*tool)} |",
        f"| 工具格式錯誤 | {sum(format_errors(r) for r in records)} 次 |",
        f"| 數字一致 | {_pct(*nums)} |",
        f"| 關鍵字提示符合 | {_pct(*hint)} |",
        f"| 含內部用語的回答 | {_pct(*jargon)} |",
        f"| 改用模板 | {fallback_text} |",
        f"| 平均輪數 | {mean(r['rounds'] for r in records):.1f} 輪 |",
        f"| 耗時(扣掉等待) | 平均 {mean(secs):.1f} 秒,最長 {max(secs):.1f} 秒 |",
        f"| token | 輸入 {tokens_in:,},輸出 {tokens_out:,} |",
        "",
    ]

    # 每題
    lines += [
        "## 每題",
        "",
        "| 題 | 問題 | 情境 | 工具選擇 | 格式錯誤 | 數字一致 | 關鍵字 | 改用模板 | 平均輪數 | 平均耗時 |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for case in cases:
        rs = [r for r in records if r["case_id"] == case.id]
        if not rs:
            continue
        t = _ratio([tool_selection_ok(case, r) for r in rs])
        nm = _ratio([None if (u := unsupported_numbers(case, r)) is None else not u for r in rs])
        h = _ratio([keyword_hint(case, r) for r in rs])
        fb = sum(1 for r in rs if r["fallback_reason"] is not None)
        lines.append(
            f"| {case.id} | {case.question} | {case.scenario} | {_fmt_ratio(*t)} | {sum(format_errors(r) for r in rs)} | "
            f"{_fmt_ratio(*nm)} | {_fmt_ratio(*h)} | {fb}/{len(rs)} | {mean(r['rounds'] for r in rs):.1f} | "
            f"{mean(model_seconds(r) for r in rs):.1f} 秒 |"
        )
    lines.append("")

    # 人工複查表
    lines += ["## 人工複查表", ""]
    for r in sorted(records, key=lambda r: (r["case_id"], r.get("repeat", 0))):
        case = by_id[r["case_id"]]
        calls = "、".join(f"{c['name']}{'(錯誤)' if c['is_error'] else ''}" for c in r["tool_calls"]) or "沒有"
        u = unsupported_numbers(case, r)
        h = keyword_hint(case, r)
        terms = internal_terms(r)
        lines += [
            f"### 題 {case.id} 第 {r.get('repeat', 1)} 次({case.scenario})",
            "",
            f"- 問題:{case.question}",
            f"- 預期:{case.expected}(檢查：{case.principle})",
            f"- 工具呼叫:{calls}",
            f"- 數字檢查:{'不檢查' if u is None else ('通過' if not u else '工具結果沒有的數字:' + '、'.join(u))}",
            f"- 關鍵字提示:{'—' if h is None else ('符合' if h else '不符合')}",
            f"- 內部用語:{'—' if terms is None else ('、'.join(terms) or '無')}",
        ]
        if r["fallback_reason"] is not None:
            lines.append(f"- 改用模板:{REASON_LABELS.get(r['fallback_reason'], r['fallback_reason'])}。{r['fallback_detail']}")
        lines += ["- 回答:", ""]
        lines += [f"  > {line}" if line else "  >" for line in r["answer"].splitlines()]
        lines += ["", "- 人工判定:□ 符合 □ 不符合　備註:", ""]
    return "\n".join(lines)
