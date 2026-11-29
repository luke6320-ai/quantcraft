import firebase_admin
from firebase_admin import credentials, firestore
import requests
import os
import re
from datetime import datetime
import pytz

# 1. 讀取 Firebase Service Account (免寫入實體檔案更安全，亦相容原有做法)
cert_json_str = os.environ.get("FIREBASE_SERVICE_ACCOUNT")
if not cert_json_str:
    raise ValueError("找不到 FIREBASE_SERVICE_ACCOUNT 鎖匙！")

with open("firebase_key.json", "w", encoding="utf-8") as f:
    f.write(cert_json_str)

cred = credentials.Certificate("firebase_key.json")
firebase_admin.initialize_app(cred)
db = firestore.client()

# 你的 Google Apps Script 專線 (與前端 3.0 一致)
GOOGLE_APP_SCRIPT_URL = os.environ.get(
    "GOOGLE_APP_SCRIPT_URL",
    "https://script.google.com/macros/s/AKfycbz4IywFBl6I9dGV5yL9svim2YBnv8tgrSjAw5zYMr2o9BpXL0vwNA7wk9VdcVO_M4Zv7w/exec"
)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}

def clean_ticker(raw_symbol: str) -> str:
    if not raw_symbol or not isinstance(raw_symbol, str):
        return ""
    clean = raw_symbol.split(" ")[0].strip().upper()
    if clean.startswith("HKG:"):
        clean = clean.replace("HKG:", "") + ".HK"
    if re.match(r"^\d{1,5}$", clean):
        clean = (clean.zfill(4) if len(clean) <= 4 else clean) + ".HK"
    elif re.match(r"^\d{1,5}\.HK$", clean):
        num_part = clean.replace(".HK", "")
        clean = (num_part.zfill(4) if len(num_part) <= 4 else num_part) + ".HK"
    return clean

def has_chinese(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text or ""))

def fetch_google_batch(symbols: list) -> dict:
    """主力引擎：呼叫 Google Apps Script 一次過獲取 17 項指標與匯率"""
    if not symbols or not GOOGLE_APP_SCRIPT_URL:
        return {}
    try:
        url = f"{GOOGLE_APP_SCRIPT_URL}?symbols={','.join(symbols)}"
        resp = requests.get(url, headers=HEADERS, timeout=25, allow_redirects=True)
        if resp.status_code == 200 and "<!DOCTYPE html>" not in resp.text:
            return resp.json()
    except Exception as e:
        print(f"  ⚠️ Google Apps Script 批次查詢逾時或失敗: {e}")
    return {}

def fetch_yahoo_v8(ticker: str) -> dict:
    """備援引擎：使用免 Crumb 的 Yahoo v8 chart API 補抓現價與 52 週高低"""
    candidates = [ticker]
    if ticker.endswith(".HK"):
        stripped = re.sub(r"^0+", "", ticker)
        if stripped != ".HK" and stripped not in candidates:
            candidates.append(stripped)

    for cand in candidates:
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{cand}?interval=1d&range=5d"
            resp = requests.get(url, headers=HEADERS, timeout=10)
            if resp.status_code != 200:
                continue
            data = resp.json()
            results = data.get("chart", {}).get("result")
            if results and len(results) > 0:
                meta = results[0].get("meta", {})
                price = meta.get("regularMarketPrice") or 0
                if price <= 0:
                    continue
                prev_close = meta.get("chartPreviousClose") or meta.get("previousClose") or price
                change = round(price - prev_close, 3) if prev_close else 0
                changepct = round((change / prev_close) * 100, 2) if prev_close and prev_close > 0 else 0
                return {
                    "price": round(float(price), 3),
                    "change": change,
                    "changepct": changepct,
                    "high52": round(float(meta.get("fiftyTwoWeekHigh") or 0), 3),
                    "low52": round(float(meta.get("fiftyTwoWeekLow") or 0), 3),
                    "currency": meta.get("currency") or ("HKD" if ticker.endswith(".HK") else "USD"),
                    "name": meta.get("shortName") or meta.get("longName") or "",
                    "stale": False,
                    "source": "Yahoo自動排程"
                }
        except Exception:
            continue
    return {}

# 2. 獲取香港時間
hk_tz = pytz.timezone("Asia/Hong_Kong")
now_str = datetime.now(hk_tz).strftime("%Y-%m-%d %H:%M:%S")

# 3. 掃描所有用戶並收集全局股票池（避免不同戶口重複查詢同一隻股票）
users_ref = db.collection("users")
user_docs = list(users_ref.stream())

user_symbols_map = {}
all_unique_symbols = set()

for doc in user_docs:
    user_data = doc.to_dict() or {}
    market_prices = user_data.get("marketPrices") if isinstance(user_data.get("marketPrices"), dict) else {}

    # 同時掃描 transactions 子集合，確保新買入未查價的股票也會被自動更新
    txn_docs = doc.reference.collection("transactions").stream()
    sym_set = {clean_ticker(k) for k in market_prices.keys() if clean_ticker(k)}
    for t_doc in txn_docs:
        t_data = t_doc.to_dict() or {}
        t_sym = clean_ticker(t_data.get("symbol", ""))
        if t_sym:
            sym_set.add(t_sym)

    if sym_set:
        user_symbols_map[doc.id] = (doc, user_data, sorted(sym_set))
        all_unique_symbols.update(sym_set)

print(f"📊 共發現 {len(user_symbols_map)} 位活躍持倉用戶，合計 {len(all_unique_symbols)} 隻不重複股票。")

# 4. 先用 Google 大腦批次抓一次，失敗的再用 Yahoo v8 逐隻補漏
global_quotes = {}
usd_hkd_rate = 7.8

if all_unique_symbols:
    google_data = fetch_google_batch(sorted(all_unique_symbols))
    if "_meta" in google_data and google_data["_meta"].get("usdhkd"):
        usd_hkd_rate = google_data["_meta"]["usdhkd"]

    for sym in sorted(all_unique_symbols):
        g_item = google_data.get(sym)
        if isinstance(g_item, dict) and g_item.get("price", 0) > 0:
            g_item["stale"] = False
            g_item["source"] = "Google自動排程"
            global_quotes[sym] = g_item
            print(f"  ✅ [Google] {sym}: ${g_item['price']}")
        else:
            y_item = fetch_yahoo_v8(sym)
            if y_item and y_item.get("price", 0) > 0:
                global_quotes[sym] = y_item
                print(f"  ⚡ [Yahoo補漏] {sym}: ${y_item['price']}")
            else:
                print(f"  ⚠️ [無公開報價/保留舊價] {sym}")

# 5. 安全寫回每位用戶的 Firebase (保護中文名稱與手動鎖價)
for uid, (doc, user_data, sym_list) in user_symbols_map.items():
    old_prices = user_data.get("marketPrices") if isinstance(user_data.get("marketPrices"), dict) else {}
    old_names = user_data.get("stockNames") if isinstance(user_data.get("stockNames"), dict) else {}
    old_details = user_data.get("stockDetails") if isinstance(user_data.get("stockDetails"), dict) else {}

    new_prices = {clean_ticker(k): v for k, v in old_prices.items() if clean_ticker(k)}
    new_names = old_names.copy()
    new_details = old_details.copy()
    updated_count = 0

    for sym in sym_list:
        prev_detail = new_details.get(sym, {})
        # 若用戶在前端設定了「手動鎖價」且公開市場無報價，絕不胡亂覆蓋
        quote = global_quotes.get(sym)
        if quote and quote.get("price", 0) > 0:
            new_prices[sym] = round(float(quote["price"]), 3)
            merged_detail = {**prev_detail, **quote}
            # 若 Yahoo 補漏沒有 PE/市值，保留上次 Google 抓到的基本面數據
            for keep_key in ["pe", "eps", "marketcap", "high52", "low52"]:
                if not merged_detail.get(keep_key) and prev_detail.get(keep_key):
                    merged_detail[keep_key] = prev_detail[keep_key]
            new_details[sym] = merged_detail

            # 🌟 保護中文名：只有當雲端完全沒有名稱，且新名稱非空時才寫入；絕不用英文覆蓋已有中文名！
            fetched_name = (quote.get("name") or "").strip()
            existing_name = (new_names.get(sym) or "").strip()
            if fetched_name and (not existing_name or (not has_chinese(existing_name) and has_chinese(fetched_name))):
                new_names[sym] = fetched_name

            updated_count += 1
        else:
            # 防歸零保護：保留舊價，只標記 stale
            if sym in new_details and isinstance(new_details[sym], dict):
                if new_details[sym].get("source") != "手動鎖價":
                    new_details[sym]["stale"] = True
            else:
                new_details[sym] = {"stale": True}

    doc.reference.set({
        "marketPrices": new_prices,
        "stockNames": new_names,
        "stockDetails": new_details,
        "usdToHkdRate": usd_hkd_rate,
        "lastUpdatedTime": f"{now_str} (自動更新 USD:{usd_hkd_rate})"
    }, merge=True)

    print(f"🎉 用戶 {uid} 同步完成：成功更新 {updated_count}/{len(sym_list)} 隻股票。")
