#!/usr/bin/env python3
"""抓 TAIFEX OpenAPI 的期貨每日行情（含一般/盤後兩時段），逐日追加到
data/raw_taifex_daily_futures.csv，永久保留。

重點消費者：GoogleSheet.Banks/fugle_stock_advisor.py --pre-market 開盤前簡報——
臺股期貨（TX）「盤後（夜盤）收盤 vs 一般（日盤）收盤」是開盤前最重要的單一指標
（很多法人依夜盤價格掛隔日的單）。

OpenAPI（https://openapi.taifex.com.tw）只回傳最新一個交易日、無歷史查詢——所以這支
是「從現在開始累積」的管線：每天排程抓一次、依 (Date, Contract, ContractMonth(Week),
TradingSession) 去重後追加，舊列永不改寫。歷史回填要另外爬官網查詢表單，列為後續增強。

時間戳慣例：台北時間、帶「 CST」後綴（跟 GoodInfo/ConceptStocks 一致）——
GoogleSheet.Banks 與 biztrends.TW 的新鮮度檢查都認得 CST 後綴；無後綴的舊列
GoogleSheet.Banks 當 UTC、biztrends.TW 當 CST，會差 8 小時，所以新列一律標明。
"""
from __future__ import annotations

import csv
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from urllib.error import URLError
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

REPO_ROOT = Path(__file__).resolve().parents[1]
OUT_CSV = REPO_ROOT / "data" / "raw_taifex_daily_futures.csv"
API_URL = "https://openapi.taifex.com.tw/v1/DailyMarketReportFut"
FINMIND_API_URL = "https://api.finmindtrade.com/api/v4/data"
FINMIND_CONTRACTS = ("TX", "MTX", "TMF", "TE", "TF", "ZEF", "ZFF")

# OpenAPI 回傳的原始欄位（原樣保留）＋我們附加的兩個時間戳
API_COLUMNS = [
    "Date", "Contract", "ContractMonth(Week)", "Open", "High", "Low", "Last",
    "Change", "%", "Volume", "SettlementPrice", "OpenInterest", "BestBid",
    "BestAsk", "HistoricalHigh", "HistoricalLow", "TradingHalt", "TradingSession",
    "Volume(ExecutionsAmongSpreadOrderAndSingleOrderOnly)",
]
COLUMNS = API_COLUMNS + ["download_timestamp", "process_timestamp"]
KEY_COLS = ("Date", "Contract", "ContractMonth(Week)", "TradingSession")


def fetch_api(url, attempts=3):
    last_error = None
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
                if not raw.strip():
                    raise ValueError(f"TAIFEX API returned an empty body (HTTP {resp.status})")
                try:
                    data = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    content_type = resp.headers.get("Content-Type", "unknown")
                    preview = raw[:200].decode("utf-8", "replace").replace("\n", " ")
                    raise ValueError(
                        f"TAIFEX API returned non-JSON content (HTTP {resp.status}, "
                        f"Content-Type {content_type}, body prefix {preview!r})"
                    ) from exc
                if not isinstance(data, list):
                    raise ValueError(f"TAIFEX API returned {type(data).__name__}; expected a JSON list")
                return data
        except (URLError, TimeoutError, ValueError) as exc:
            last_error = exc
            if attempt == attempts:
                break
            delay = 5 * attempt
            print(
                f"TAIFEX API attempt {attempt}/{attempts} failed: {exc}; "
                f"retrying in {delay}s",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(delay)
    raise RuntimeError(f"TAIFEX API request failed after {attempts} attempts: {last_error}") from last_error


def _fmt_num(val):
    if val is None or val == "":
        return "-"
    try:
        f = float(val)
    except (TypeError, ValueError):
        return str(val)
    if f.is_integer():
        return str(int(f))
    return f"{f:g}"


def fetch_finmind_fallback(lookback_days=10):
    """Fallback to FinMind official REST API when TAIFEX OpenAPI is unavailable (e.g. HTTP 403)."""
    start_date = (datetime.now(timezone(timedelta(hours=8))) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    token = os.environ.get("FINMIND_TOKEN", "").strip()
    session_map = {"position": "一般", "after_market": "盤後"}
    mapped_rows = []
    for contract in FINMIND_CONTRACTS:
        params = {
            "dataset": "TaiwanFuturesDaily",
            "data_id": contract,
            "start_date": start_date,
        }
        if token:
            params["token"] = token
        url = f"{FINMIND_API_URL}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"User-Agent": "TAIFEX-Pipeline/1.0", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if payload.get("status") != 200:
            raise RuntimeError(f"FinMind API error for {contract}: {payload.get('msg')}")
        raw_rows = payload.get("data", [])
        # Match TAIFEX OpenAPI semantics: only include trading dates whose regular day
        # session ('position') has closed, so downstream consumers never see an incomplete
        # future date with only an after-hours row.
        completed_dates = {r.get("date") for r in raw_rows if r.get("trading_session") == "position"}
        for r in raw_rows:
            if r.get("date") not in completed_dates:
                continue
            tsess = r.get("trading_session", "")
            vol = int(r.get("volume") or 0)
            no_trade = vol == 0 and float(r.get("open") or 0) == 0 and float(r.get("close") or 0) == 0
            spread_per = r.get("spread_per")
            pct_str = "-" if (no_trade or spread_per is None) else f"{float(spread_per):.2f}%"
            if tsess == "after_market":
                settle_str = "NULL"
                oi_str = "-"
            else:
                sp = float(r.get("settlement_price") or 0)
                settle_str = "-" if sp == 0 else _fmt_num(sp)
                oi_str = str(int(r.get("open_interest") or 0))
            bid = float(r.get("best_bid") or 0)
            ask = float(r.get("best_ask") or 0)
            mapped_rows.append({
                "Date": str(r.get("date", "")).replace("-", ""),
                "Contract": str(r.get("futures_id", contract)),
                "ContractMonth(Week)": str(r.get("contract_date", "")).strip(),
                "Open": "-" if no_trade else _fmt_num(r.get("open")),
                "High": "-" if no_trade else _fmt_num(r.get("max")),
                "Low": "-" if no_trade else _fmt_num(r.get("min")),
                "Last": "-" if no_trade else _fmt_num(r.get("close")),
                "Change": "-" if no_trade else _fmt_num(r.get("spread")),
                "%": pct_str,
                "Volume": str(vol),
                "SettlementPrice": settle_str,
                "OpenInterest": oi_str,
                "BestBid": "-" if bid == 0 else _fmt_num(bid),
                "BestAsk": "-" if ask == 0 else _fmt_num(ask),
                "HistoricalHigh": "",
                "HistoricalLow": "",
                "TradingHalt": "",
                "TradingSession": session_map.get(tsess, tsess),
                "Volume(ExecutionsAmongSpreadOrderAndSingleOrderOnly)": "",
            })
    if not mapped_rows:
        raise RuntimeError("FinMind fallback returned 0 completed futures rows")
    return mapped_rows


def main():
    ts = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S CST")
    source_label = "OpenAPI"
    try:
        data = fetch_api(API_URL)
    except RuntimeError as exc:
        print(
            f"TAIFEX OpenAPI unavailable ({exc}); falling back to FinMind TaiwanFuturesDaily",
            file=sys.stderr,
            flush=True,
        )
        data = fetch_finmind_fallback()
        source_label = "FinMind fallback"
    print(f"{source_label} 回傳 {len(data)} 列（日期 {sorted({r.get('Date') for r in data})}）")

    existing_keys = set()
    existing_rows = []
    if OUT_CSV.exists():
        with open(OUT_CSV, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                existing_rows.append(row)
                existing_keys.add(tuple(row.get(k, "") for k in KEY_COLS))

    added = 0
    for r in data:
        key = tuple(str(r.get(k, "")) for k in KEY_COLS)
        if key in existing_keys:
            continue
        row = {c: str(r.get(c, "")) for c in API_COLUMNS}
        row["download_timestamp"] = ts
        row["process_timestamp"] = ts
        existing_rows.append(row)
        existing_keys.add(key)
        added += 1

    existing_rows.sort(key=lambda x: (x.get("Date", ""), x.get("Contract", ""),
                                      x.get("ContractMonth(Week)", ""), x.get("TradingSession", "")))
    OUT_CSV.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT_CSV, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(existing_rows)
    print(f"寫入 {OUT_CSV}：總 {len(existing_rows)} 列（本次新增 {added}）")


if __name__ == "__main__":
    main()
