"""檢查 LLM 填的查詢條件，跟使用者說的話對不對得上（作業 3 新增）。

小模型有時會亂填參數，例如使用者說「我吃葷」，卻填 veg=vegetarian。
這裡用簡單的規則比對「使用者原話」和「LLM 填的參數」，發現對不上就回報問題，
讓 Agent 把問題交回 LLM 修正，而不是直接拿錯的條件去查資料。
不呼叫 LLM，只用規則，所以不增加額外的 LLM 呼叫。
"""
import re

from src.tools import load_restaurants, CATEGORY_DISH_WORDS, norm_text

VEG_WORDS = ("素", "蔬食", "vegetarian", "vegan")
# 表示「同行的人吃葷」的詞
MIXED_WORDS = ("朋友", "同行", "一起", "同學", "同事", "家人", "有人", "葷素", "另一個", "別人")
NO_MEAT_WORDS = ("不吃葷", "不要葷", "不吃肉", "不吃有肉", "全素")
NOT_A_CATEGORY = ("葷食", "素食", "蔬食", "葷", "素", "吃素", "吃葷")
CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5,
             "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_to_int(text):
    """把簡單的中文數字（十、五十、一百、兩百、一百五）轉成整數，轉不了回傳 None。"""
    if not text:
        return None
    total, section, last_unit = 0, 0, 1
    for ch in text:
        if ch in CN_DIGITS:
            section = CN_DIGITS[ch]
        elif ch == "十":
            total += (section or 1) * 10
            section, last_unit = 0, 10
        elif ch == "百":
            total += (section or 1) * 100
            section, last_unit = 0, 100
        else:
            return None
    if section:  # 一百五 → 150；一百零五 → 105
        total += section * (last_unit // 10 if last_unit >= 100 and section < 10 and "零" not in text else 1)
    return total or None


def prices_in_text(text):
    """找出使用者話裡「明確說的預算數字」。"""
    found = set()
    for m in re.finditer(r"\d+", text):
        found.add(int(m.group()))
    for m in re.finditer(r"([零〇一二兩三四五六七八九十百]+)\s*(元|塊|以內|以下|內|左右)", text):
        n = _cn_to_int(m.group(1))
        if n:
            found.add(n)
    for m in re.finditer(r"(預算|不超過|最多|低於)\s*([零〇一二兩三四五六七八九十百]+)", text):
        n = _cn_to_int(m.group(2))
        if n:
            found.add(n)
    return found


def known_tags():
    """資料表裡每一個單獨的類型詞（麵、飯、火鍋…）。"""
    try:
        return {t.strip() for r in load_restaurants() for t in r["類型"].split("、") if t.strip()}
    except Exception:
        return set()


def known_category_text():
    """所有店的類型欄串在一起，用來檢查 category 是不是資料表裡有的類型。"""
    try:
        return "、".join(r["類型"] for r in load_restaurants())
    except Exception:  # 資料檔有問題就不在這裡檢查，交給工具回報 error
        return None


TO_CATEGORY = object()  # 保底：把填錯的 keyword 改成 category
DROP = object()
TO_KEYWORD = object()  # 保底：把填錯的 category 改成 keyword  # 保底修正：直接拿掉這個參數


def check_arguments(user_text, args):
    """回傳問題清單，每個問題是 (參數名稱, 說明, 保底修正值)。空的 list 代表沒發現問題。

    user_text : 使用者原本說的話
    args      : LLM 填的工具參數（dict）
    """
    problems = []
    text = norm_text(user_text or "")
    args = {k: norm_text(v) for k, v in args.items()}
    veg = args.get("veg")
    if veg in ("", "none"):
        veg = None

    # 1. 素食條件
    no_meat = any(w in text for w in NO_MEAT_WORDS)
    has_veg_word = no_meat or any(w in text for w in VEG_WORDS)  # 「我不吃肉」也算有說自己吃素
    has_mixed_word = any(w in text for w in MIXED_WORDS) and not no_meat
    if veg and not has_veg_word:
        problems.append(("veg", f"使用者沒有說自己吃素，不能填 veg={veg}（說「我吃葷」或沒提到素食時，veg 要留空）", DROP))
    if veg == "vegetarian" and has_veg_word and has_mixed_word:
        problems.append(("veg", "使用者說有人吃葷（葷素同行），veg 應該填 mixed，不是 vegetarian", "mixed"))
    if veg == "mixed" and has_veg_word and not has_mixed_word:
        problems.append(("veg", "使用者只說自己吃素、沒說同行的人吃葷，veg 應該填 vegetarian，不是 mixed", "vegetarian"))

    # 2. 類型
    category = args.get("category")
    if isinstance(category, str) and category.strip():
        category = category.strip()
        cats = known_category_text()
        if category in NOT_A_CATEGORY:
            problems.append(("category", f"「{category}」不是食物類型，素食／葷食要用 veg 參數，category 請留空或填食物類型（麵、飯、火鍋…）", DROP))
        elif cats is not None and category not in cats:
            problems.append(("category", f"資料表裡沒有「{category}」這個類型；想找一道菜請改用 keyword，想找一類食物請用資料表有的類型",
                             TO_KEYWORD if (not args.get("keyword") and category in text) else DROP))
        elif category not in text and isinstance(args.get("keyword"), str) and args["keyword"].strip() in text:
            problems.append(("category", f"使用者沒有說到「{category}」這個類型，他說的是餐點名稱「{args['keyword'].strip()}」，category 要留空", DROP))

    # 3. 預算
    max_price = args.get("max_price")
    if max_price not in (None, ""):
        said = prices_in_text(text)
        try:
            value = int(max_price)
        except (TypeError, ValueError):
            value = None
        if not said:
            problems.append(("max_price", "使用者沒有說明確的預算數字，max_price 要留空", DROP))
        elif value not in said:
            problems.append(("max_price", f"max_price={max_price} 跟使用者說的預算 {sorted(said)} 對不上", DROP))

    # 4. 餐點關鍵字
    keyword = args.get("keyword")
    if isinstance(keyword, str) and keyword.strip():
        keyword = keyword.strip()
        if keyword in NOT_A_CATEGORY:
            problems.append(("keyword", f"「{keyword}」不是餐點名稱，素食／葷食要用 veg 參數", DROP))
        elif keyword in CATEGORY_DISH_WORDS and keyword in known_tags() and not args.get("category") and keyword in text:
            problems.append(("keyword", f"「{keyword}」是食物類型，應該填在 category，不是 keyword", TO_CATEGORY))
        elif keyword not in text:
            problems.append(("keyword", f"keyword={keyword} 沒有出現在使用者說的話裡，keyword 要用使用者提到的餐點名稱", DROP))

    return problems


def problem_messages(problems):
    """只取說明文字（給 LLM 看、也寫進紀錄）。"""
    return [message for _, message, _ in problems]


def sanitize_arguments(args, problems):
    """LLM 修正過一次還是填錯時的保底：照規則改掉或拿掉有問題的參數，其餘條件保留。"""
    fixed = dict(args)
    for param, _, fix in problems:
        if fix is TO_CATEGORY:
            fixed["category"] = fixed.pop(param)
        elif fix is TO_KEYWORD:
            fixed["keyword"] = fixed.pop(param)
        elif fix is DROP:
            fixed.pop(param, None)
        else:
            fixed[param] = fix
    return fixed
