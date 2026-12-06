"""今天吃什麼：校園餐廳推薦 Agent。

流程：使用者輸入 → LLM 決定要不要呼叫工具 → 執行工具 → 把結果交回 LLM → 最後回答。
每個問題最多跑 MAX_STEPS 輪，避免 LLM 一直呼叫工具停不下來。
"""
import argparse
import json
import os
import sys
import time

from src.llm import LLMClient, LLMError
from src.tools import find_restaurant
from src.answer_check import check_answer, render_answer
from src.validator import check_arguments, problem_messages, sanitize_arguments

# 兩種模式（作業 3 用來比較改進前後）：
#   before：作業 2 的 Agent，LLM 填什麼參數就直接查。
#   after ：作業 3 的 Agent，查詢前先檢查參數跟使用者說的話對不對得上，
#           對不上就把問題交回 LLM 修正一次，還是錯就由程式保底修正。
MODES = ("before", "after")
DEFAULT_MODE = "after"
MAX_STEPS_BY_MODE = {"before": 3, "after": 5}  # after 多留兩輪：「修正參數」和「重寫回答」
MAX_STEPS = 3  

SYSTEM_PROMPT = """你是「今天吃什麼」校園餐廳推薦助理，一律使用臺灣繁體中文回答，絕對不可以出現簡體字（例如要寫「價格」「備註」「素食」，不能寫「价格」「备注」），簡短好讀。

你只能根據 find_restaurant 工具回傳的資料推薦餐廳，不可以自己編餐廳、價格或地址。

怎麼判斷條件：
- category：使用者想吃的食物類型，例如「麵」「飯」「火鍋」。「葷食」「素食」不是食物類型，不能填在 category。
- veg：使用者說「我吃素」→ vegetarian；說「我吃素，朋友吃葷」「葷素都有」→ mixed。只有使用者說自己吃素才填 veg；說「我吃葷」「什麼都吃」或完全沒提到素食，veg 一律不要填。
- max_price：使用者說的預算上限（元），沒說就不要填。
- keyword：使用者提到的餐點名稱（例如「餛飩」「咖哩」「排骨」），沒提到就不要填。想吃的是一道菜時用 keyword，想吃的是一類食物（麵、飯）時用 category。
- 如果使用者完全沒有給條件（例如「今天不知道吃什麼」），就不帶任何參數呼叫工具，把各類型有哪些店列出來讓使用者自己選，不要替他決定。

回答規則：
- 有結果時推薦 1～3 間，說明店名、類型、價格範圍、位置，以及為什麼符合。
- 每間店有 verification：dish 代表有餐點確實符合條件，要列出 matched_dishes 裡的餐點和價格；shop_only 代表只確認到店家層級，要告訴使用者餐點是否符合還沒驗證、請到現場確認；不要把 shop_only 說成已確認。
- 餐點素食標示是「待確認」或「葷」的，不能說成素食。
- 用 keyword 搜尋時，如果 unsearched_shops 大於 0，要提醒使用者有這麼多間店還沒有餐點資料，所以沒搜尋到。
- 工具回傳 no_match 時，直接說資料裡找不到，建議放寬條件，不要編店。
- 工具回傳 error 時，說明查詢出了問題，請稍後再試，不要編店。
- 只照工具回傳的店名、類型、位置、價格說明，不要把備註欄的內部筆記整句照抄給使用者，也不要把店名或餐點名稱寫錯字。
- 價格是大約值，素食資訊是人工整理，提醒使用者到現場再確認。
- 不是餐廳推薦的問題（例如天氣），說明你只能回答校園餐廳推薦。"""

SYSTEM_PROMPT_AFTER = SYSTEM_PROMPT + """
- 回答時，工具回傳的每一間店都要提到；每間店的餐點和價格只能用它自己的 matched_dishes，不可以把別間店的餐點寫給它；matched_dishes 是空的店就不要寫餐點，只說「請到現場確認」。
- 使用者有要求素食時，每間店的每道餐點後面都要寫出素食種類（工具結果裡的「素食」欄：全素、奶素、蛋奶素、鍋邊素…）。
- 如果工具回傳 status 是 invalid_arguments，代表你填的參數跟使用者說的話對不上：照 problems 的說明修正參數後重新呼叫工具，不要把這個錯誤告訴使用者。"""

TOOLS = [{
    "type": "function",
    "function": {
        "name": "find_restaurant",
        "description": "從校園餐廳資料表依條件篩選餐廳。四個參數都可以不填；全部不填時回傳各類型有哪些店。有餐點資料的店會驗證餐點是否符合素食和預算。",
        "parameters": {
            "type": "object",
            "properties": {
                "category": {"type": "string", "description": "想吃的類型，例如 麵、飯、火鍋、咖哩飯、炸物"},
                "veg": {"type": "string", "enum": ["vegetarian", "mixed"],
                        "description": "vegetarian＝吃素；mixed＝葷素同行（有素食且賣葷食）。沒提到素食就不要填"},
                "max_price": {"type": "integer", "description": "預算上限（元）"},
                "keyword": {"type": "string", "description": "餐點名稱關鍵字，例如 餛飩、咖哩、排骨"},
            },
            "required": [],
        },
    },
}]

REGISTRY = {"find_restaurant": find_restaurant}


def run_tool(name, raw_arguments):
    """執行 LLM 要求的工具。任何錯誤都轉成 error 結果，不讓程式當機。"""
    func = REGISTRY.get(name)
    if func is None:
        return {"status": "error", "message": f"沒有這個工具：{name}"}
    try:
        args = json.loads(raw_arguments) if raw_arguments else {}
        if not isinstance(args, dict):
            raise ValueError("參數必須是物件")
    except (json.JSONDecodeError, ValueError) as e:
        return {"status": "error", "message": f"工具參數不是合法的 JSON：{e}"}
    try:
        return func(**args)
    except TypeError as e:  
        return {"status": "error", "message": f"工具參數錯誤：{e}"}
    except Exception as e:  
        return {"status": "error", "message": f"工具執行失敗：{e}"}


def clean_text(text):
    """去掉輸入法或終端機產生的壞字元（無法編碼的字），避免寫入紀錄時當機。"""
    return text.encode("utf-8", "ignore").decode("utf-8", "ignore").strip()


def checked_tool_call(user_input, name, raw_arguments, retries):
    """作業 3 的強化：執行工具之前，先檢查參數跟使用者說的話對不對得上。

    回傳 (結果, 實際使用的參數 or None, 問題清單)。
    - 沒問題：照常執行工具。
    - 有問題而且還沒修正過：不查資料，回傳 invalid_arguments 讓 LLM 修正（只給一次機會）。
    - 有問題但已經修正過一次：由程式照規則修正參數後再查，結果附上 auto_fixed 說明。
    """
    try:
        args = json.loads(raw_arguments) if raw_arguments else {}
    except json.JSONDecodeError:
        return run_tool(name, raw_arguments), None, []
    if name != "find_restaurant" or not isinstance(args, dict):
        return run_tool(name, raw_arguments), None, []

    problems = check_arguments(user_input, args)
    if not problems:
        return run_tool(name, raw_arguments), None, []
    if retries < 1:
        result = {"status": "invalid_arguments", "problems": problem_messages(problems),
                  "message": "參數跟使用者說的話對不上，請修正後重新呼叫；使用者沒說到的條件就不要填。"}
        return result, None, problems
    fixed = sanitize_arguments(args, problems)
    result = run_tool(name, json.dumps(fixed, ensure_ascii=False))
    if isinstance(result, dict):
        result["auto_fixed"] = {"problems": problem_messages(problems), "arguments_used": fixed}
    return result, fixed, problems


def run_agent(user_input, llm, trace=None, mode=DEFAULT_MODE):
    """跑一個問題，回傳最後的回答。trace 是一個 list，會記下每一步。

    mode 是 "before"（作業 2 的行為）或 "after"（作業 3：加上參數檢查與修正）。
    """
    if mode not in MODES:
        raise ValueError(f"mode 只能是 {MODES}")
    trace = trace if trace is not None else []
    trace.append({"type": "user_input", "content": user_input, "mode": mode})
    system_prompt = SYSTEM_PROMPT_AFTER if mode == "after" else SYSTEM_PROMPT
    max_steps = MAX_STEPS_BY_MODE[mode]
    messages = [{"role": "system", "content": system_prompt},
                {"role": "user", "content": user_input}]
    retries = 0  # after 模式：已經請 LLM 修正參數幾次
    answer_retries = 0  # after 模式：已經請 LLM 重寫回答幾次
    pending = None  # 被退回、還沒真的查過的 (原始參數, 問題)；LLM 不重新呼叫時由程式保底
    last_result = None  # 最近一次真的查到的工具結果，拿來核對最後回答

    for step in range(1, max_steps + 1):
        started = time.time()
        try:
            msg = llm.chat(messages, TOOLS)
            trace.append({"type": "llm_call", "step": step, "seconds": round(time.time() - started, 3)})
        except LLMError as e:
            trace.append({"type": "llm_call", "step": step, "seconds": round(time.time() - started, 3),
                          "failed": True})
            answer = "抱歉，連不上 LLM 伺服器或它回傳了看不懂的內容，請確認設定後再試一次。"
            trace.append({"type": "llm_error", "step": step, "content": str(e)})
            if mode == "after" and last_result is not None:
                # 工具已經查到結果，只是 LLM 寫回答時出問題：直接用工具結果組出回答，不讓使用者白等
                answer = render_answer(last_result)
                trace.append({"type": "answer_check", "step": step, "action": "auto_rendered",
                              "problems": ["LLM 寫回答時出錯（逾時或連線中斷），改用工具結果直接組出回答"], "answer": ""})
            trace.append({"type": "final", "step": step, "content": answer})
            return answer

        calls = msg["tool_calls"]
        if not calls and mode == "after" and pending is not None:
            # LLM 被退回參數之後沒有重新呼叫工具（常見：直接道歉或亂答）→ 程式保底修正參數後查一次，再請它回答
            raw, problems = pending
            pending = None
            fixed = sanitize_arguments(json.loads(raw), problems)
            result = run_tool("find_restaurant", json.dumps(fixed, ensure_ascii=False))
            if isinstance(result, dict):
                result["auto_fixed"] = {"problems": problem_messages(problems), "arguments_used": fixed}
            trace.append({"type": "validation", "step": step, "problems": problem_messages(problems),
                          "action": "auto_fixed"})
            trace.append({"type": "observation", "step": step, "tool": "find_restaurant",
                          "result": result, "arguments_used": fixed})
            if isinstance(result, dict) and result.get("status") in ("ok", "no_match"):
                last_result = result
            messages.append({"role": "assistant", "content": msg["content"] or "（沒有重新查詢）"})
            messages.append({"role": "user", "content": "程式已經修正參數並查詢，結果如下：\n"
                             + json.dumps(result, ensure_ascii=False) + "\n請只根據這個結果回答使用者。"})
            continue
        if not calls: 
            answer = msg["content"].strip() or "抱歉，我沒有產生回答，請換個方式再問一次。"
            if mode == "after" and last_result is not None:
                problems = check_answer(answer, last_result)
                if problems and answer_retries < 1:
                    trace.append({"type": "answer_check", "step": step, "problems": problems,
                                  "action": "ask_llm_to_rewrite", "answer": answer})
                    answer_retries += 1
                    messages.append({"role": "assistant", "content": msg["content"]})
                    messages.append({"role": "user", "content": "你的回答跟工具結果對不上：" + "；".join(problems)
                                     + "。請只根據工具回傳的資料重寫回答。"})
                    continue
                if problems:
                    trace.append({"type": "answer_check", "step": step, "problems": problems,
                                  "action": "auto_rendered", "answer": answer})
                    answer = render_answer(last_result)
            trace.append({"type": "final", "step": step, "content": answer})
            return answer

        messages.append({
            "role": "assistant", "content": msg["content"],
            "tool_calls": [{"id": c["id"], "type": "function",
                            "function": {"name": c["name"], "arguments": c["arguments"]}}
                           for c in calls]})
        for c in calls:
            trace.append({"type": "decision", "step": step, "tool": c["name"],
                          "arguments": c["arguments"], "thought": msg["content"].strip()})
            if mode == "after":
                result, used_args, problems = checked_tool_call(user_input, c["name"], c["arguments"], retries)
                if problems:
                    trace.append({"type": "validation", "step": step, "problems": problem_messages(problems),
                                  "action": "ask_llm_to_fix" if retries < 1 else "auto_fixed"})
                    retries += 1
                    pending = (c["arguments"], problems) if used_args is None else None
            else:
                result, used_args = run_tool(c["name"], c["arguments"]), None
            trace.append({"type": "observation", "step": step, "tool": c["name"],
                          "result": result, **({"arguments_used": used_args} if used_args is not None else {})})
            if isinstance(result, dict) and result.get("status") in ("ok", "no_match"):
                last_result = result
                pending = None
            messages.append({"role": "tool", "tool_call_id": c["id"],
                             "content": json.dumps(result, ensure_ascii=False)})

    answer = "抱歉，這個問題我處理太久了，請把條件說得簡單一點再試一次。"
    trace.append({"type": "final", "step": max_steps, "content": answer, "note": "超過最大輪數"})
    return answer


def _summary(result):
    """觀察結果的一行摘要（精簡顯示用）。"""
    if not isinstance(result, dict):
        return str(result)[:60]
    status = result.get("status")
    if status == "ok" and result.get("mode") == "search":
        return f"找到 {result.get('total_matches')} 間符合的店"
    if status == "ok":
        return "沒有給條件，回傳各類型清單"
    if status == "no_match":
        return "沒有符合的店"
    if status == "invalid_arguments":
        return "參數對不上使用者說的話，退回修正"
    return f"{status}：{result.get('message', '')}"


def format_trace_compact(trace):
    """平常互動用的精簡版：每一步一行；完整版（含工具回傳的全部資料）用 --trace。"""
    lines = []
    for t in trace:
        kind = t["type"]
        if kind == "decision":
            try:
                a = {k: v for k, v in json.loads(t["arguments"]).items() if v not in (None, "")}
            except (json.JSONDecodeError, TypeError, AttributeError):
                a = t["arguments"]
            lines.append(f"→ 查詢條件：{json.dumps(a, ensure_ascii=False)}")
        elif kind == "validation":
            lines.append("　（條件檢查：" + ("參數有問題，已請 LLM 修正）" if t["action"] == "ask_llm_to_fix" else "參數有問題，已由程式修正）"))
        elif kind == "observation":
            lines.append(f"→ {_summary(t['result'])}")
        elif kind == "answer_check":
            lines.append("　（答案核對：" + ("LLM 的回答跟查詢結果對不上，請它重寫）" if t["action"] == "ask_llm_to_rewrite"
                                          else "LLM 的回答不可靠，改用查詢結果直接回答）"))
        elif kind == "llm_error":
            lines.append(f"　（LLM 出錯：{t['content']}）")
    return "\n".join(lines)


def format_trace(trace):
    """把 trace 排成好讀的完整文字（給報告用；終端機加 --trace 就是這個）。"""
    lines = []
    for t in trace:
        kind = t["type"]
        if kind == "user_input":
            lines.append(f"[使用者輸入] {t['content']}")
        elif kind == "decision":
            try:  
                shown = json.dumps(json.loads(t["arguments"]), ensure_ascii=False)
            except (json.JSONDecodeError, TypeError):
                shown = t["arguments"]
            lines.append(f"[Agent 決策 第{t['step']}輪] 呼叫工具 {t['tool']}，參數 {shown}")
        elif kind == "validation":
            what = "請 LLM 修正參數" if t["action"] == "ask_llm_to_fix" else "程式保底修正參數"
            lines.append(f"[條件檢查 第{t['step']}輪] 發現問題（{what}）：" + "；".join(t["problems"]))
        elif kind == "answer_check":
            what = "請 LLM 重寫回答" if t["action"] == "ask_llm_to_rewrite" else "程式用工具結果直接組出回答"
            lines.append(f"[答案核對 第{t['step']}輪] 回答跟證據對不上（{what}）：" + "；".join(t["problems"]))
        elif kind == "observation":
            lines.append(f"[觀察結果] {json.dumps(t['result'], ensure_ascii=False)}")
        elif kind == "llm_error":
            lines.append(f"[LLM 錯誤 第{t['step']}輪] {t['content']}")
        elif kind == "final":
            lines.append(f"[最後回答] {t['content']}")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="今天吃什麼：校園餐廳推薦 Agent")
    parser.add_argument("--once", help="只問一個問題就結束")
    parser.add_argument("--quiet", action="store_true", help="不印出執行過程，只印最後回答")
    parser.add_argument("--compact", action="store_true", help="只印精簡流程（預設印出完整的 Agent 執行追蹤）")
    parser.add_argument("--trace", action="store_true", help="（保留）完整追蹤現在是預設，不用加")
    parser.add_argument("--mode", choices=MODES, default=os.environ.get("AGENT_MODE", DEFAULT_MODE),
                        help="before＝作業 2 的 Agent；after＝作業 3（加上參數檢查與修正，預設）")
    args = parser.parse_args()

    base_url = os.environ.get("LLM_BASE_URL")
    model = os.environ.get("LLM_MODEL")
    if not base_url or not model:
        sys.exit("請先設定環境變數 LLM_BASE_URL（LLM 伺服器位址）和 LLM_MODEL（模型名稱），見 README。")
    llm = LLMClient(base_url, model, os.environ.get("LLM_API_KEY", "not-needed"))
    os.makedirs("logs", exist_ok=True)

    def ask(question):
        question = clean_text(question)
        trace = []
        answer = run_agent(question, llm, trace, mode=args.mode)
        if not args.quiet:
            print(format_trace_compact(trace) if args.compact else format_trace(trace[:-1]))
            print()
        print(answer)
        try:  # 寫紀錄失敗（例如檔案無法寫入）不應該讓 Agent 當機
            with open("logs/trace.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "trace": trace},
                                   ensure_ascii=False) + "\n")
        except (OSError, UnicodeError) as e:
            print(f"（執行紀錄沒有存成功：{e}）", file=sys.stderr)

    if args.once:
        ask(args.once)
        return
    print("今天吃什麼？輸入問題（直接按 Enter 或輸入 q 結束）")
    while True:
        try:
            q = input("\n你：").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if q in ("", "q", "quit", "exit"):
            break
        # --trace、--compact 是啟動程式時的選項，不是問題；不小心打進來就拿掉
        cleaned = q.replace("--trace", "").replace("--compact", "").strip()
        if not cleaned:
            print("（--trace 是啟動指令的選項，不是問題；現在預設就會顯示完整流程。請直接輸入想吃什麼。）")
            continue
        ask(cleaned)


if __name__ == "__main__":
    main()
