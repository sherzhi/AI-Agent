"""作業 3 的第二個強化：答案核對（證據核對）。

LLM 寫最後回答時，常常把工具結果搬錯：把 A 店的餐點寫到 B 店、漏掉符合的店、
或提到工具根本沒回傳的店。這裡用規則把回答跟工具結果比對，不另外呼叫 LLM。

check_answer(answer, result)  -> 問題清單（空的代表回答跟證據對得上）
render_answer(result)         -> 保底：直接用工具結果組出回答
"""
import re

from src.tools import load_restaurants, load_dishes, norm_text


def _core(name):
    """店名的核心（拿掉括號和英文補充），例如「吉購吉 GI GO GI」→「吉購吉」。"""
    return re.split(r"[（(\s]", name.strip())[0]


def _known():
    shops = [r["店名"] for r in load_restaurants()]
    dishes = load_dishes()
    return shops, dishes


def check_answer(answer, result):
    """result 是 find_restaurant 的回傳。只核對 status 是 ok（search 模式）或 no_match 的結果。"""
    if not isinstance(result, dict) or result.get("status") not in ("ok", "no_match"):
        return []
    if result.get("status") == "ok" and result.get("mode") != "search":
        return []
    try:
        all_shops, dishes_by_shop = _known()
    except Exception:  # 資料檔有問題時不擋回答
        return []
    answer = norm_text(answer)
    results = result.get("results", [])
    in_result = {r["店名"]: r for r in results}
    global_dishes = {d["餐點"] for ds in dishes_by_shop.values() for d in ds if len(d["餐點"]) >= 2}
    max_price = (result.get("conditions") or {}).get("max_price")
    problems = []

    # 每間店在回答裡出現的位置（包含工具沒回傳的店）
    marks = []
    for name in all_shops:
        core = _core(name)
        if len(core) >= 2:
            i = answer.find(core)
            if i >= 0:
                marks.append((i, name))
    marks.sort()

    # 1. 提到工具沒有回傳的店
    for _, name in marks:
        if name not in in_result:
            problems.append(f"回答提到「{_core(name)}」，但工具結果裡沒有這間店")

    # 2. 符合的店沒被提到（工具最多回 5 間，每間都要交代）
    mentioned = {name for _, name in marks}
    for name in in_result:
        if name not in mentioned:
            problems.append(f"工具回傳的「{_core(name)}」沒有出現在回答裡")

    # 3. 每間店各自那一段：餐點、價格要是這間店的證據
    for idx, (pos, name) in enumerate(marks):
        if name not in in_result:
            continue
        end = marks[idx + 1][0] if idx + 1 < len(marks) else len(answer)
        seg = answer[pos:end]
        shop = in_result[name]
        own = {d["餐點"] for d in dishes_by_shop.get(name, [])}
        matched = shop.get("matched_dishes", [])
        allowed_prices = {d["價格"] for d in matched} | {shop.get("最低價"), shop.get("最高價"), max_price}
        rest = seg
        for d in sorted(own, key=len, reverse=True):
            rest = rest.replace(d, "")
        for d in sorted(global_dishes - own, key=len, reverse=True):
            if d in rest:
                problems.append(f"「{_core(name)}」那一段寫了「{d}」，但這道餐點不是它的證據（工具回傳的餐點："
                                f"{'、'.join(x['餐點'] for x in matched) or '沒有'}）")
                rest = rest.replace(d, "")
        # 有素食條件時，每間店要寫出素食種類（全素、鍋邊素…）
        if (result.get("conditions") or {}).get("veg"):
            labels = {d["素食"] for d in matched} - {"素食"}
            if labels and not any(l in seg for l in labels):
                problems.append(f"「{_core(name)}」那一段沒有寫出素食種類（工具結果：{'、'.join(sorted(labels))}）")
        for p in re.findall(r"(\d+)\s*元", seg):
            if int(p) not in allowed_prices:
                problems.append(f"「{_core(name)}」那一段寫了 {p} 元，工具結果裡沒有這個價格")
    return problems


def render_answer(result):
    """保底：LLM 重寫兩次還是對不上證據時，直接用工具結果組出回答。"""
    if not isinstance(result, dict) or result.get("status") == "error":
        return "抱歉，查詢時出了問題，請換個方式再問一次。"
    if result.get("status") == "no_match":
        return "資料表裡沒有符合這些條件的店，換個條件再試試看。"
    veg = (result.get("conditions") or {}).get("veg")
    shown = result.get("results", [])
    total = result.get("total_matches", len(shown))
    lines = [f"符合條件的店共 {total} 間" + (f"，以下列出前 {len(shown)} 間：" if total > len(shown) else "：")]
    for i, r in enumerate(result.get("results", []), 1):
        dishes = r.get("matched_dishes", [])
        if dishes:
            tag = (lambda d: f"（{d['素食']}）" if veg and d.get("素食") else "")
            detail = "、".join(f"{d['餐點']} {d['價格']} 元{tag(d)}" for d in dishes)
        else:
            detail = "只確認到店家層級，餐點還沒驗證，請到現場確認"
            if veg and r.get("素食類型"):
                detail += f"（店家標示：{r['素食類型']}）"
        lines.append(f"{i}. {r['店名']}（{r['位置']}）：{detail}")
    lines.append("價格是大約值，點餐前請到現場確認。")
    return "\n".join(lines)
