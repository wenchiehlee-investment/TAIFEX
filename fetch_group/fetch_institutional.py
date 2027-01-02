#!/usr/bin/env python3
"""抓 TAIFEX OpenAPI 的三大法人期貨交易/未平倉資料，逐日追加、永久保留：
- data/raw_taifex_institutional_futures.csv：依合約明細（重點列：ContractCode=臺股期貨、
  Item=外資及陸資 的 OpenInterest(Net)——外資台指期淨未平倉，開盤前判斷「外資今天可能
  方向」用；現貨買超＋期貨空單增加的背離日要特別小心）
- data/raw_taifex_institutional_general.csv：市場整體（全部契約合計，依交易人類別）

OpenAPI 只回傳最新一個交易日、無歷史查詢——「從現在開始累積」，每天排程抓、去重追加。
時間戳慣例：台北時間、帶「 CST」後綴（跟 GoodInfo/ConceptStocks 一致，見
fetch_daily_futures.py 的說明）。
"""
from __future__ import annotations

import csv
import io
import json
import os
import sys
import urllib.parse
import urllib.request
from urllib.error import URLError
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

REPO_ROOT = Path(__file__).resolve().parents[1]
FINMIND_API_URL = "https://api.finmindtrade.com/api/v4/data"
FINMIND_INST_CONTRACTS = (
    ("TX", "臺股期貨"),
    ("MTX", "小型臺指期貨"),
    ("TMF", "微型臺指期貨"),
    ("TE", "電子期貨"),
    ("TF", "金融期貨"),
    ("ZEF", "小型電子期貨"),
    ("ZFF", "小型金融期貨"),
)
FINMIND_INVESTOR_MAP = {
    "自營商": "自營商",
    "投信": "投信",
    "外資": "外資及陸資",
}

SOURCES = [
    (
        "https://openapi.taifex.com.tw/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate",
        REPO_ROOT / "data" / "raw_taifex_institutional_futures.csv",
        ("Date", "ContractCode", "Item"),
    ),
    (
        "https://openapi.taifex.com.tw/v1/MarketDataOfMajorInstitutionalTradersGeneralBytheDate",
        REPO_ROOT / "data" / "raw_taifex_institutional_general.csv",
        ("Date", "Item"),
    ),
]


def fetch_api(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read().decode("utf-8-sig")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # Some endpoints (e.g. ...GeneralBytheDate, since 2026-11) answer with a
        # Chinese-header CSV instead of JSON. Return rows keyed by those headers and
        # flag them so append_dedup maps them onto the existing English columns.
        rows = list(csv.reader(io.StringIO(raw)))
        if len(rows) < 2:
            return []
        header = [h.strip() for h in rows[0]]
        return [{"__csv_header__": header, "__csv_values__": r} for r in rows[1:] if any(c.strip() for c in r)]


def normalize_csv_rows(data, out_csv):
    """Map Chinese-header CSV rows positionally onto the existing file's English columns."""
    if not data or "__csv_header__" not in data[0]:
        return data
    header = data[0]["__csv_header__"]
    if not out_csv.exists():
        raise SystemExit(f"{out_csv.name}: API returned CSV and there is no existing file to map columns from")
    with open(out_csv, encoding="utf-8-sig", newline="") as f:
        existing = next(csv.reader(f))
    target = [c for c in existing if c not in ("download_timestamp", "process_timestamp")]
    if len(target) != len(header):
        raise SystemExit(f"{out_csv.name}: CSV has {len(header)} columns {header}, existing file has {len(target)} {target}; refusing to guess")
    print(f"{out_csv.name}: API 回傳 CSV（中文欄名），依欄位順序對應到既有英文欄名")
    return [dict(zip(target, [v.strip() for v in d["__csv_values__"]])) for d in data]


def fetch_finmind_institutional_fallback(lookback_days=10):
    """Fallback to FinMind official REST API for per-contract institutional futures data."""
    start_date = (datetime.now(timezone(timedelta(hours=8))) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    token = os.environ.get("FINMIND_TOKEN", "").strip()
    mapped = []
    for futures_id, contract_code in FINMIND_INST_CONTRACTS:
        params = {
            "dataset": "TaiwanFuturesInstitutionalInvestors",
            "data_id": futures_id,
            "start_date": start_date,
        }
        if token:
            params["token"] = token
        url = f"{FINMIND_API_URL}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"User-Agent": "TAIFEX-Pipeline/1.0", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if payload.get("status") != 200:
            raise RuntimeError(f"FinMind institutional API error for {futures_id}: {payload.get('msg')}")
        for r in payload.get("data", []):
            inv = r.get("institutional_investors", "")
            long_vol = int(r.get("long_deal_volume") or 0)
            short_vol = int(r.get("short_deal_volume") or 0)
            long_val = int(r.get("long_deal_amount") or 0)
            short_val = int(r.get("short_deal_amount") or 0)
            long_oi = int(r.get("long_open_interest_balance_volume") or 0)
            short_oi = int(r.get("short_open_interest_balance_volume") or 0)
            long_oi_val = int(r.get("long_open_interest_balance_amount") or 0)
            short_oi_val = int(r.get("short_open_interest_balance_amount") or 0)
            mapped.append({
                "Date": str(r.get("date", "")).replace("-", ""),
                "ContractCode": contract_code,
                "Item": FINMIND_INVESTOR_MAP.get(inv, inv),
                "TradingVolume(Long)": str(long_vol),
                "TradingValue(Long)(Thousands)": str(long_val),
                "TradingVolume(Short)": str(short_vol),
                "TradingValue(Short)(Thousands)": str(short_val),
                "TradingVolume(Net)": str(long_vol - short_vol),
                "TradingValue(Net)(Thousands)": str(long_val - short_val),
                "OpenInterest(Long)": str(long_oi),
                "ContractValueofOpenInterest(Long)(Thousands)": str(long_oi_val),
                "OpenInterest(Short)": str(short_oi),
                "ContractValueofOpenInterest(Short)(Thousands)": str(short_oi_val),
                "OpenInterest(Net)": str(long_oi - short_oi),
                "ContractValueofOpenInterest(Net)(Thousands)": str(long_oi_val - short_oi_val),
            })
    return mapped


def append_dedup(url, out_csv, key_cols, ts):
    try:
        data = normalize_csv_rows(fetch_api(url), out_csv)
    except (URLError, TimeoutError) as exc:
        if out_csv.name == "raw_taifex_institutional_futures.csv":
            print(
                f"{out_csv.name}: TAIFEX OpenAPI unavailable ({exc}); falling back to FinMind",
                file=sys.stderr,
                flush=True,
            )
            data = fetch_finmind_institutional_fallback()
        else:
            print(
                f"{out_csv.name}: TAIFEX OpenAPI unavailable ({exc}); skipping general summary",
                file=sys.stderr,
                flush=True,
            )
            return
    if not data:
        print(f"{out_csv.name}: API 回傳空，跳過")
        return
    api_cols = list(data[0].keys())
    columns = api_cols + ["download_timestamp", "process_timestamp"]

    existing_keys, existing_rows = set(), []
    if out_csv.exists():
        with open(out_csv, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                existing_rows.append(row)
                existing_keys.add(tuple(row.get(k, "") for k in key_cols))

    added = 0
    for r in data:
        key = tuple(str(r.get(k, "")) for k in key_cols)
        if key in existing_keys:
            continue
        row = {c: str(r.get(c, "")) for c in api_cols}
        row["download_timestamp"] = ts
        row["process_timestamp"] = ts
        existing_rows.append(row)
        existing_keys.add(key)
        added += 1

    existing_rows.sort(key=lambda x: tuple(x.get(k, "") for k in key_cols))
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with open(out_csv, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(existing_rows)
    print(f"寫入 {out_csv.name}：總 {len(existing_rows)} 列（本次新增 {added}）")


def main():
    ts = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S CST")
    for url, out_csv, key_cols in SOURCES:
        append_dedup(url, out_csv, key_cols, ts)


if __name__ == "__main__":
    main()
