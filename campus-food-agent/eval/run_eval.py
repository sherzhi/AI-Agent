"""作業 3 實驗：同一份測試集，分別跑 before（作業 2）和 after（作業 3）並比較。

用法（在專案根目錄；LLM_BASE_URL / LLM_MODEL 跟平常跑 Agent 一樣）：
    python -m eval.run_eval                 # 真的 LLM，兩種模式都跑
    python -m eval.run_eval --runs 3        # 每題跑 3 次取平均（LLM 有隨機性時比較準）
    python -m eval.run_eval --simulate      # 不用 LLM：用假 LLM 驗證評測程式本身（結果不代表真實模型）
    python -m eval.run_eval --out eval/results.md
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.tools import load_restaurants  # noqa: E402
from src.agent import run_agent, MODES  # noqa: E402
from src.answer_check import check_answer, render_answer  # noqa: E402
from src.llm import LLMClient  # noqa: E402

TESTSET = os.path.join(os.path.dirname(os.path.abspath(__file__)), "testset.json")


class SimulatedLLM:
    """假 LLM：第一次用 simulated_first_try（模擬常見錯誤），收到 invalid_arguments 後改成正確參數。
    只用來測評測程式，不是真的模型。"""
    def __init__(self, case, repeat_mistake=False):
        self.case, self.repeat, self.n = case, repeat_mistake, 0

    def chat(self, messages, tools):
        self.n += 1
        last = messages[-1]
        if last["role"] == "user" and "對不上" in last["content"]:  # 被要求重寫回答
            return {"content": self._bad_answer() if self.repeat else render_answer(self.result), "tool_calls": []}
        if last["role"] == "tool":
            if '"invalid_arguments"' in last["content"]:
                bad = self.case.get("simulated_first_try", self.case["expected"])
                return self._call(bad if self.repeat else self.case["expected"])
            self.result = json.loads(last["content"])
            self.result.pop("auto_fixed", None)
            return {"content": self._bad_answer() if self.case.get("answer_trap") else render_answer(self.result),
                    "tool_calls": []}
        if not self.case["expect_tool"]:
            return {"content": "我只能回答校園餐廳推薦", "tool_calls": []}
        return self._call(self.case.get("simulated_first_try", self.case["expected"]))

    def _bad_answer(self):
        """模擬張冠李戴：正確的回答再夾帶一間工具沒回傳的店。"""
        names = {r["店名"] for r in self.result.get("results", [])}
        foreign = next(r["店名"] for r in load_restaurants() if r["店名"] not in names)
        return render_answer(self.result) + f"\n另外{foreign.split('（')[0].split(' ')[0]}也很不錯。"

    def _call(self, args):
        return {"content": "", "tool_calls": [{"id": f"c{self.n}", "name": "find_restaurant",
                                               "arguments": json.dumps(args, ensure_ascii=False)}]}


def norm(args):
    return {k: v for k, v in (args or {}).items() if v not in (None, "", [])}


def evaluate_case(case, llm, mode):
    trace = []
    t0 = time.time()
    answer = run_agent(case["question"], llm, trace, mode=mode)
    seconds = time.time() - t0
    err = next((t["content"] for t in trace if t["type"] == "llm_error"), None)
    if err:  # LLM 連不上或回傳壞掉：不要把它當成 Agent 答錯，直接停下來
        sys.exit(f"題目 {case['id']} 連不上 LLM 或它回傳了看不懂的內容，實驗中止（不會產生數字）：{err}")
    decisions = [t for t in trace if t["type"] == "decision"]
    obs = [t for t in trace if t["type"] == "observation"]

    def parse(raw):
        try:
            return norm(json.loads(raw))
        except (json.JSONDecodeError, TypeError):
            return None

    first = parse(decisions[0]["arguments"]) if decisions else None
    if obs and "arguments_used" in obs[-1]:
        final = norm(obs[-1]["arguments_used"])
    else:  # 沒被保底修正：最後一次真的拿去查的參數
        executed = [d for d, o in zip(decisions, obs) if o["result"].get("status") != "invalid_arguments"]
        final = parse(executed[-1]["arguments"]) if executed else None
    results = [o["result"] for o in obs if o["result"].get("status") in ("ok", "no_match")]
    answer_ok = (not check_answer(answer, results[-1])) if results else True
    if case["expect_tool"]:
        first_ok = first == case["expected"]
        final_ok = final == case["expected"]
        statuses = [o["result"].get("status") for o in obs]
        tool_ok = bool(statuses) and statuses[-1] in ("ok", "no_match")
    else:  # 不該呼叫工具
        first_ok = final_ok = not decisions
        tool_ok = True
    return {"id": case["id"], "first_ok": first_ok, "final_ok": final_ok, "tool_ok": tool_ok, "answer_ok": answer_ok,
            "llm_calls": sum(t["type"] == "llm_call" for t in trace), "seconds": seconds,
            "first": first, "final": final, "answer": answer}


def run(cases, mode, make_llm, runs):
    rows = []
    for i, case in enumerate(cases, 1):
        for _ in range(runs):
            rows.append(evaluate_case(case, make_llm(case), mode))
        print(f"[{mode}] 第 {i}/{len(cases)} 題完成", file=sys.stderr, flush=True)
    return rows


def summarize(rows):
    n = len(rows)
    pct = lambda k: 100 * sum(r[k] for r in rows) / n
    return {"n": n, "first_acc": pct("first_ok"), "final_acc": pct("final_ok"), "tool_ok": pct("tool_ok"), "answer_ok": pct("answer_ok"),
            "calls": sum(r["llm_calls"] for r in rows) / n, "latency": sum(r["seconds"] for r in rows) / n}


def table(results, simulated):
    lines = []
    if simulated:
        lines.append("> ⚠️ 這是 --simulate（假 LLM）的結果，只用來驗證評測程式，**不是**真實模型的表現。\n")
    lines += ["| 指標 | before（作業 2） | after（作業 3） |", "|---|---|---|"]
    b, a = results["before"], results["after"]
    for label, key, fmt in [("第一次參數正確率", "first_acc", "{:.0f}%"), ("最終參數正確率", "final_acc", "{:.0f}%"),
                            ("工具執行成功率", "tool_ok", "{:.0f}%"), ("回答有證據率（回答跟工具結果對得上）", "answer_ok", "{:.0f}%"), ("平均 LLM 呼叫次數", "calls", "{:.2f}"),
                            ("平均延遲（秒）", "latency", "{:.2f}")]:
        lines.append(f"| {label} | {fmt.format(b[key])} | {fmt.format(a[key])} |")
    lines.append(f"\n測試題數：{b['n']}（每種模式）")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", type=int, default=1, help="每題重複幾次")
    ap.add_argument("--simulate", action="store_true", help="用假 LLM（驗證評測程式用）")
    ap.add_argument("--simulate-stubborn", action="store_true", help="假 LLM 被提醒後還是重複同樣的錯（測保底修正）")
    ap.add_argument("--out", help="把表格另存成檔案")
    ap.add_argument("--detail", action="store_true", help="列出每題的細節")
    args = ap.parse_args()
    cases = json.load(open(TESTSET, encoding="utf-8"))["cases"]
    simulate = args.simulate or args.simulate_stubborn
    if simulate:
        make_llm = lambda c: SimulatedLLM(c, repeat_mistake=args.simulate_stubborn)
    else:
        base_url, model = os.environ.get("LLM_BASE_URL"), os.environ.get("LLM_MODEL")
        if not base_url or not model:
            sys.exit("請先設定環境變數 LLM_BASE_URL 和 LLM_MODEL（跟跑 Agent 時一樣），見 README。")
        client = LLMClient(base_url, model, os.environ.get("LLM_API_KEY", "not-needed"))
        make_llm = lambda c: client
    results, detail = {}, {}
    for mode in MODES:
        rows = run(cases, mode, make_llm, args.runs)
        results[mode], detail[mode] = summarize(rows), rows
    text = table(results, simulate)
    if args.detail:
        text += "\n\n逐題結果（✓＝跟預期一樣）\n"
        for b, a in zip(detail["before"], detail["after"]):
            text += f"{b['id']}: before 最終{'✓' if b['final_ok'] else '✗'} {b['final']} | after 最終{'✓' if a['final_ok'] else '✗'} {a['final']}\n"
    print(text)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text + "\n")


if __name__ == "__main__":
    main()
