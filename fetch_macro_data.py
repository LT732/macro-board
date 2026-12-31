#!/usr/bin/env python3
"""
Free Macro Quant Data Fetcher (FRED Public CSV + Yahoo Finance) — V3.2
======================================================================
สร้างไฟล์ `macro_data.json` แบบฟรี 100% ไม่ต้องใช้ API Key เพื่อใช้งานร่วมกับ
`macro_regime_board.html` (V3.2 Quant Edition)

อัปเกรดใน V3.2:
  - เพิ่มตัวชี้วัดเศรษฐกิจจริง 3 ตัวฟรีจาก FRED: PERMIT (Leading), INDPRO YoY (Coincident), RRSFS YoY (Coincident)
  - ถอด Gold ออกจากสูตรคำนวณแกน Inflation (ปรับเป็น axis="monitor", weight=0.0) เพื่อลดการหักล้างกับ Real Yield
  - คงการคำนวณ True 20D EMA (ewm span=20) สำหรับทุกจุดบนกราฟ Trajectory

วิธีติดตั้งไลบรารี (ครั้งเดียว):
  pip install pandas numpy requests yfinance

วิธีรันสร้างไฟล์ macro_data.json:
  python fetch_macro_data.py

วิธีสร้างไฟล์ GitHub Actions (.github/workflows/update_macro.yml) อัตโนมัติ:
  python fetch_macro_data.py --write-workflow
"""

import argparse
import io
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Tuple

import numpy as np
import pandas as pd
import requests

try:
    import yfinance as yf
except ImportError:
    print(
        "[ERROR] ไม่พบไลบรารี yfinance กรุณาติดตั้งด้วยคำสั่ง: pip install yfinance pandas numpy requests",
        file=sys.stderr,
    )
    sys.exit(1)

# =============================================================================
# 1. CONFIGURATION & INDICATOR METADATA (MATCHES macro_regime_board.html V3.2)
# =============================================================================
LOOKBACK_YEARS = 4  # ดึงย้อนหลัง 4 ปี เพื่อให้คำนวณ Rolling 3Y Z-Score และ YoY ได้ครบ
ZSCORE_WINDOW_DAYS = 756  # ~3 ปี (252 วันทำการ x 3)
MIN_ZSCORE_OBS = 60
HTTP_TIMEOUT = 20

TIER_MULTIPLIER = {
    "Leading": 1.0,
    "Coincident": 0.65,
    "Lagging": 0.35,
}

# นิยามทั้ง 27 ตัวชี้วัดให้ตรงกับ schema ของหน้าเว็บ V3.2 (26 Active + 1 Monitor-only Gold)
# roc_mode: "diff" = ผลต่างตรง (เช่น % point, bps, NFCI) | "pct" = เปอร์เซ็นต์การเปลี่ยนแปลง
INDICATOR_META: Dict[str, dict] = {
    "us10y":        {"name": "US 10Y Treasury Yield",    "unit": "%",   "tier": "Coincident", "axis": "inflation", "weight": 1.4, "direction":  1, "roc_mode": "diff", "source": "Yahoo ^TNX / FRED DGS10", "dec": 2},
    "t10y3m":       {"name": "10Y-3M Yield Curve",       "unit": "%",   "tier": "Leading",    "axis": "growth",    "weight": 1.6, "direction":  1, "roc_mode": "diff", "source": "FRED T10Y3M",             "dec": 2},
    "t10y2y":       {"name": "10Y-2Y Yield Curve",       "unit": "%",   "tier": "Leading",    "axis": "growth",    "weight": 1.2, "direction":  1, "roc_mode": "diff", "source": "FRED T10Y2Y",             "dec": 2},
    "real10y":      {"name": "US 10Y Real Yield (TIPS)", "unit": "%",   "tier": "Coincident", "axis": "inflation", "weight": 1.4, "direction":  1, "roc_mode": "diff", "source": "FRED DFII10",             "dec": 2},
    "breakeven10y": {"name": "10Y Breakeven Inflation",  "unit": "%",   "tier": "Leading",    "axis": "inflation", "weight": 1.5, "direction":  1, "roc_mode": "diff", "source": "FRED T10YIE",             "dec": 2},
    "fed_net_liq":  {"name": "Fed Net Liquidity",        "unit": "$T",  "tier": "Leading",    "axis": "liquidity", "weight": 1.8, "direction":  1, "roc_mode": "pct",  "source": "FRED WALCL-TGA-RRP",      "dec": 2},
    "nfci":         {"name": "Chicago Fed NFCI",         "unit": "idx", "tier": "Leading",    "axis": "liquidity", "weight": 1.5, "direction": -1, "roc_mode": "diff", "source": "FRED NFCI",               "dec": 2},
    "wresbal":      {"name": "Bank Reserves (WRESBAL)",  "unit": "$T",  "tier": "Leading",    "axis": "liquidity", "weight": 1.2, "direction":  1, "roc_mode": "pct",  "source": "FRED WRESBAL",            "dec": 2},
    "sofr_iorb":    {"name": "SOFR - IORB Spread",       "unit": "bps", "tier": "Leading",    "axis": "liquidity", "weight": 1.4, "direction": -1, "roc_mode": "diff", "source": "FRED SOFR-IORB",          "dec": 1},
    "hy_oas":       {"name": "HY Credit Spread (OAS)",   "unit": "%",   "tier": "Leading",    "axis": "growth",    "weight": 1.8, "direction": -1, "roc_mode": "diff", "source": "FRED BAMLH0A0HYM2",       "dec": 2},
    "ic4wsa":       {"name": "Initial Jobless Claims 4W","unit": "K",   "tier": "Leading",    "axis": "growth",    "weight": 1.5, "direction": -1, "roc_mode": "pct",  "source": "FRED IC4WSA",             "dec": 1},
    "permit":       {"name": "US Building Permits",      "unit": "K",   "tier": "Leading",    "axis": "growth",    "weight": 1.4, "direction":  1, "roc_mode": "pct",  "source": "FRED PERMIT",             "dec": 0},
    "indpro_yoy":   {"name": "US Industrial Prod YoY",   "unit": "%",   "tier": "Coincident", "axis": "growth",    "weight": 1.3, "direction":  1, "roc_mode": "diff", "source": "FRED INDPRO",             "dec": 2},
    "rrsfs_yoy":    {"name": "US Real Retail Sales YoY", "unit": "%",   "tier": "Coincident", "axis": "growth",    "weight": 1.3, "direction":  1, "roc_mode": "diff", "source": "FRED RRSFS",              "dec": 2},
    "wti":          {"name": "WTI Crude Oil",            "unit": "$",   "tier": "Leading",    "axis": "inflation", "weight": 1.6, "direction":  1, "roc_mode": "pct",  "source": "Yahoo CL=F",              "dec": 2},
    "brent":        {"name": "Brent Crude Oil",          "unit": "$",   "tier": "Leading",    "axis": "inflation", "weight": 1.2, "direction":  1, "roc_mode": "pct",  "source": "Yahoo BZ=F",              "dec": 2},
    "copper":       {"name": "Copper Futures (HG)",      "unit": "$",   "tier": "Leading",    "axis": "growth",    "weight": 1.4, "direction":  1, "roc_mode": "pct",  "source": "Yahoo HG=F",              "dec": 2},
    "gold":         {"name": "Gold (XAU/USD)",           "unit": "$",   "tier": "Coincident", "axis": "monitor",   "weight": 0.0, "direction":  1, "roc_mode": "pct",  "source": "Yahoo GC=F (Monitor Only)", "dec": 0},
    "dxy":          {"name": "US Dollar Index (DXY)",    "unit": "idx", "tier": "Coincident", "axis": "liquidity", "weight": 1.3, "direction": -1, "roc_mode": "pct",  "source": "Yahoo DX-Y.NYB",          "dec": 2},
    "usdjpy":       {"name": "USD/JPY",                  "unit": "¥",   "tier": "Coincident", "axis": "liquidity", "weight": 0.8, "direction": -1, "roc_mode": "pct",  "source": "Yahoo JPY=X",             "dec": 2},
    "usdthb":       {"name": "USD/THB",                  "unit": "฿",   "tier": "Coincident", "axis": "liquidity", "weight": 0.6, "direction": -1, "roc_mode": "pct",  "source": "Yahoo THB=X",             "dec": 2},
    "vix":          {"name": "CBOE VIX Index",           "unit": "idx", "tier": "Leading",    "axis": "liquidity", "weight": 1.3, "direction": -1, "roc_mode": "pct",  "source": "Yahoo ^VIX",              "dec": 2},
    "move":         {"name": "ICE BofA MOVE Index",      "unit": "idx", "tier": "Leading",    "axis": "liquidity", "weight": 1.4, "direction": -1, "roc_mode": "pct",  "source": "Yahoo ^MOVE",             "dec": 1},
    "btc":          {"name": "Bitcoin (BTC/USD)",        "unit": "$",   "tier": "Leading",    "axis": "liquidity", "weight": 1.0, "direction":  1, "roc_mode": "pct",  "source": "Yahoo BTC-USD",           "dec": 0},
    "cpi_yoy":      {"name": "US CPI YoY",               "unit": "%",   "tier": "Lagging",    "axis": "inflation", "weight": 1.2, "direction":  1, "roc_mode": "diff", "source": "FRED CPIAUCSL",           "dec": 2},
    "core_pce_yoy": {"name": "US Core PCE YoY",          "unit": "%",   "tier": "Lagging",    "axis": "inflation", "weight": 1.2, "direction":  1, "roc_mode": "diff", "source": "FRED PCEPILFE",           "dec": 2},
    "unrate":       {"name": "US Unemployment Rate",     "unit": "%",   "tier": "Lagging",    "axis": "growth",    "weight": 1.0, "direction": -1, "roc_mode": "diff", "source": "FRED UNRATE",             "dec": 2},
}

REGIME_NAMES = {
    "GOLDILOCKS": "Goldilocks",
    "REFLATION": "Reflation / Tightening",
    "STAGFLATION": "Stagflation",
    "DEFLATION": "Deflation / Risk-Off",
}

GITHUB_WORKFLOW_YAML = """name: Update Macro Data Daily (Free)

on:
  schedule:
    # รันอัตโนมัติวันจันทร์-ศุกร์ เวลา 07:30 และ 21:30 น. (เวลาไทย UTC+7)
    - cron: '30 0 * * 1-5'
    - cron: '30 14 * * 1-5'
  workflow_dispatch: # กดสั่งรันเองได้ทุกเมื่อจากแท็บ Actions

permissions:
  contents: write

jobs:
  update-macro-json:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: '3.11'

      - name: Install free Python packages
        run: pip install --no-cache-dir pandas numpy requests yfinance

      - name: Fetch FRED & Yahoo Finance data
        run: python fetch_macro_data.py --output macro_data.json

      - name: Commit and push macro_data.json
        run: |
          git config --local user.name "github-actions[bot]"
          git config --local user.email "41898282+github-actions[bot]@users.noreply.github.com"
          git add macro_data.json
          git diff --staged --quiet || git commit -m "chore: auto-update macro_data.json"
          git push
"""


# =============================================================================
# 2. DATA FETCHERS (100% FREE, NO API KEYS)
# =============================================================================
def fetch_fred_series(series_id: str, start_date: str) -> pd.Series:
    """
    ดึงข้อมูลอนุกรมเวลาจากลิงก์ CSV สาธารณะของ FRED โดยตรง (ไม่ต้องใช้ API Key)
    รองรับทั้งหัวคอลัมน์แบบเก่า (DATE) และแบบใหม่ (observation_date)
    """
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={start_date}"
    try:
        resp = requests.get(
            url,
            timeout=HTTP_TIMEOUT,
            headers={"User-Agent": "MacroQuantBoard/3.2 (Free FRED CSV Fetcher)"},
        )
        resp.raise_for_status()
        df = pd.read_csv(io.StringIO(resp.text))
        if df.shape[1] < 2:
            raise ValueError("Unexpected CSV structure")

        date_col = df.columns[0]
        val_col = df.columns[1]
        df[date_col] = pd.to_datetime(df[date_col], errors="coerce")
        df[val_col] = pd.to_numeric(df[val_col], errors="coerce")
        df = df.dropna(subset=[date_col, val_col]).sort_values(date_col)
        series = pd.Series(df[val_col].values, index=df[date_col], name=series_id)
        series = series[~series.index.duplicated(keep="last")]
        print(f"  [OK] FRED  {series_id:<14} -> {len(series):>4} rows (last: {series.index[-1].strftime('%Y-%m-%d')} = {series.iloc[-1]:.4g})")
        return series
    except Exception as exc:
        print(f"  [WARN] FRED {series_id} failed: {exc}", file=sys.stderr)
        return pd.Series(dtype=float, name=series_id)


def fetch_yahoo_closes(tickers: List[str], start_date: str) -> Dict[str, pd.Series]:
    """
    ดึงราคาปิดย้อนหลังจาก Yahoo Finance แบบ batch เดียว พร้อมจัดการ MultiIndex และ fallback รายตัว
    """
    result: Dict[str, pd.Series] = {}
    try:
        raw = yf.download(
            tickers=tickers,
            start=start_date,
            interval="1d",
            auto_adjust=True,
            progress=False,
            group_by="ticker",
            threads=True,
        )
    except Exception as exc:
        print(f"  [WARN] Yahoo batch download failed: {exc}", file=sys.stderr)
        raw = pd.DataFrame()

    for sym in tickers:
        series = pd.Series(dtype=float, name=sym)
        try:
            if isinstance(raw.columns, pd.MultiIndex):
                if sym in raw.columns.get_level_values(0):
                    sub = raw[sym]
                    col = "Close" if "Close" in sub.columns else sub.columns[0]
                    col_data = sub[col].squeeze()
                    if isinstance(col_data, pd.Series):
                        series = pd.to_numeric(col_data, errors="coerce").dropna()
            elif not raw.empty and "Close" in raw.columns and len(tickers) == 1:
                col_data = raw["Close"].squeeze()
                if isinstance(col_data, pd.Series):
                    series = pd.to_numeric(col_data, errors="coerce").dropna()
        except Exception:
            series = pd.Series(dtype=float, name=sym)

        # Fallback: ดึงรายตัวหาก batch พลาด
        if series.empty:
            try:
                hist = yf.Ticker(sym).history(start=start_date, auto_adjust=True)
                if not hist.empty and "Close" in hist.columns:
                    series = pd.to_numeric(hist["Close"], errors="coerce").dropna()
            except Exception as exc:
                print(f"  [WARN] Yahoo {sym} failed: {exc}", file=sys.stderr)

        if not series.empty:
            if getattr(series.index, "tz", None) is not None:
                series.index = series.index.tz_localize(None)
            series = series[~series.index.duplicated(keep="last")].sort_index()
            print(f"  [OK] Yahoo {sym:<14} -> {len(series):>4} rows (last: {series.index[-1].strftime('%Y-%m-%d')} = {series.iloc[-1]:.4g})")
        else:
            print(f"  [WARN] Yahoo {sym:<14} -> empty", file=sys.stderr)
        result[sym] = series

    return result


def fetch_sp500_forward_pe(default_pe: float = 22.5) -> float:
    """พยายามดึง Forward P/E ของ SPY จาก Yahoo Finance (ถ้าไม่ได้ให้ใช้ค่า default)"""
    try:
        info = yf.Ticker("SPY").info or {}
        for key in ("forwardPE", "trailingPE"):
            val = info.get(key)
            if val is not None and 5.0 <= float(val) <= 60.0:
                return round(float(val), 2)
    except Exception:
        pass
    return default_pe


# =============================================================================
# 3. QUANT MATH: RESAMPLING, RoC, Z-SCORE & 20D EMA REGIME ENGINE
# =============================================================================
def clamp(v: float, lo: float = -100.0, hi: float = 100.0) -> float:
    if v is None or math.isnan(v) or math.isinf(v):
        return 0.0
    return max(lo, min(hi, float(v)))


def safe_round(v: float, dec: int = 2) -> float:
    if v is None or math.isnan(v) or math.isinf(v):
        return 0.0
    val = round(float(v), dec)
    return 0.0 if val == -0.0 else val


def align_business_days(series: pd.Series, bdays: pd.DatetimeIndex) -> pd.Series:
    """จัดเรียงอนุกรมเวลาให้อยู่บนปฏิทินวันทำการ (Business Days) พร้อม forward-fill"""
    if series.empty:
        return pd.Series(index=bdays, dtype=float)
    s = series.copy()
    if getattr(s.index, "tz", None) is not None:
        s.index = s.index.tz_localize(None)
    s = s[~s.index.duplicated(keep="last")].sort_index()
    combined_idx = bdays.union(s.index)
    return s.reindex(combined_idx).ffill().reindex(bdays)


def compute_roc_series(s: pd.Series, periods: int, mode: str) -> pd.Series:
    if mode == "diff":
        return s - s.shift(periods)
    prev = s.shift(periods).replace(0, np.nan)
    return ((s / prev) - 1.0) * 100.0


def compute_zscore_series(s: pd.Series) -> pd.Series:
    mean = s.rolling(ZSCORE_WINDOW_DAYS, min_periods=MIN_ZSCORE_OBS).mean()
    std = s.rolling(ZSCORE_WINDOW_DAYS, min_periods=MIN_ZSCORE_OBS).std().replace(0, np.nan)
    return ((s - mean) / std).clip(-3.0, 3.0)


def get_roc_scales(key: str, unit: str) -> Tuple[float, float]:
    """เกณฑ์สเกล RoC 1M และ 3M (ตรงกับ getRocScales ใน macro_regime_board.html)"""
    if key == "nfci":
        return (0.30, 0.50)
    if key == "permit":
        return (6.0, 12.0)
    if key in ("indpro_yoy", "rrsfs_yoy"):
        return (1.0, 2.0)
    if key == "dxy":
        return (3.0, 6.0)
    if key in ("vix", "move"):
        return (22.0, 40.0)
    if unit == "%":
        return (0.45, 0.90)
    if unit == "$T":
        return (3.0, 6.0)
    if unit == "bps":
        return (8.0, 14.0)
    return (8.0, 16.0)


def classify_regime(g_ema: float, i_ema: float) -> str:
    if g_ema >= 0 and i_ema < 0:
        return "GOLDILOCKS"
    if g_ema >= 0 and i_ema >= 0:
        return "REFLATION"
    if g_ema < 0 and i_ema >= 0:
        return "STAGFLATION"
    return "DEFLATION"


def first_valid_series(*candidates: pd.Series) -> pd.Series:
    for s in candidates:
        if s is not None and not s.empty:
            return s
    return pd.Series(dtype=float)


# =============================================================================
# 4. MAIN PIPELINE: BUILD macro_data.json
# =============================================================================
def build_macro_data() -> dict:
    now_utc = datetime.now(timezone.utc)
    now_ict = now_utc.astimezone(timezone(timedelta(hours=7)))
    start_date = (now_utc - timedelta(days=365 * LOOKBACK_YEARS + 60)).strftime("%Y-%m-%d")

    print(f"=== Fetching Macro Data (Start: {start_date}) ===")

    # 1) Fetch FRED Series (100% Free Public CSV)
    fred_ids = [
        "DGS10", "T10Y3M", "T10Y2Y", "DFII10", "T10YIE",
        "WALCL", "WTREGEN", "RRPONTSYD", "NFCI", "WRESBAL",
        "SOFR", "IORB", "BAMLH0A0HYM2", "IC4WSA",
        "PERMIT", "INDPRO", "RRSFS",
        "CPIAUCSL", "PCEPILFE", "UNRATE",
        "DCOILWTICO", "DCOILBRENTEU", "DEXJPUS", "DEXTHUS", "VIXCLS",
    ]
    fred: Dict[str, pd.Series] = {}
    for fid in fred_ids:
        fred[fid] = fetch_fred_series(fid, start_date)

    # 2) Fetch Yahoo Finance Series (100% Free)
    yf_tickers = [
        "^TNX", "CL=F", "BZ=F", "HG=F", "GC=F",
        "DX-Y.NYB", "JPY=X", "THB=X", "^VIX", "^MOVE", "BTC-USD",
        "XLY", "XLP", "HYG", "IEF", "RSP", "SPY", "TLT",
    ]
    yfd = fetch_yahoo_closes(yf_tickers, start_date)

    # Business-day master calendar up to today
    bdays = pd.bdate_range(start=start_date, end=now_utc.strftime("%Y-%m-%d"))

    # 3) Assemble Derived & Fallback Series for all 27 Indicators
    raw_map: Dict[str, pd.Series] = {}
    raw_map["us10y"] = first_valid_series(yfd["^TNX"], fred["DGS10"])
    raw_map["t10y3m"] = fred["T10Y3M"]
    raw_map["t10y2y"] = fred["T10Y2Y"]
    raw_map["real10y"] = fred["DFII10"]
    raw_map["breakeven10y"] = fred["T10YIE"]

    # Fed Net Liquidity ($T) = WALCL ($M -> $T) - WTREGEN ($M -> $T) - RRPONTSYD ($B -> $T)
    if not fred["WALCL"].empty and not fred["WTREGEN"].empty and not fred["RRPONTSYD"].empty:
        walcl_t = align_business_days(fred["WALCL"], bdays) / 1_000_000.0
        tga_t = align_business_days(fred["WTREGEN"], bdays) / 1_000_000.0
        rrp_t = align_business_days(fred["RRPONTSYD"], bdays) / 1_000.0
        raw_map["fed_net_liq"] = (walcl_t - tga_t - rrp_t).dropna()
    else:
        raw_map["fed_net_liq"] = pd.Series(dtype=float)

    raw_map["nfci"] = fred["NFCI"]

    # Bank Reserves WRESBAL ($T) — FRED reports WRESBAL in Billions of Dollars (sanity-check unit)
    if not fred["WRESBAL"].empty:
        w_med = float(fred["WRESBAL"].median())
        divisor = 1_000_000.0 if w_med > 50_000 else 1_000.0
        raw_map["wresbal"] = fred["WRESBAL"] / divisor
    else:
        raw_map["wresbal"] = pd.Series(dtype=float)

    # SOFR - IORB Spread (bps)
    if not fred["SOFR"].empty and not fred["IORB"].empty:
        sofr_b = align_business_days(fred["SOFR"], bdays)
        iorb_b = align_business_days(fred["IORB"], bdays)
        raw_map["sofr_iorb"] = ((sofr_b - iorb_b) * 100.0).dropna()
    else:
        raw_map["sofr_iorb"] = pd.Series(dtype=float)

    raw_map["hy_oas"] = fred["BAMLH0A0HYM2"]

    # IC4WSA in Thousands (K)
    if not fred["IC4WSA"].empty:
        ic_med = float(fred["IC4WSA"].median())
        raw_map["ic4wsa"] = fred["IC4WSA"] / (1000.0 if ic_med > 10_000 else 1.0)
    else:
        raw_map["ic4wsa"] = pd.Series(dtype=float)

    # Hard Activity Data (PERMIT in K SAAR, INDPRO YoY %, RRSFS YoY %)
    raw_map["permit"] = fred["PERMIT"]
    raw_map["indpro_yoy"] = (fred["INDPRO"].pct_change(12) * 100.0).dropna() if not fred["INDPRO"].empty else pd.Series(dtype=float)
    raw_map["rrsfs_yoy"] = (fred["RRSFS"].pct_change(12) * 100.0).dropna() if not fred["RRSFS"].empty else pd.Series(dtype=float)

    raw_map["wti"] = first_valid_series(yfd["CL=F"], fred["DCOILWTICO"])
    raw_map["brent"] = first_valid_series(yfd["BZ=F"], fred["DCOILBRENTEU"])
    raw_map["copper"] = yfd["HG=F"]
    raw_map["gold"] = yfd["GC=F"]
    raw_map["dxy"] = yfd["DX-Y.NYB"]
    raw_map["usdjpy"] = first_valid_series(yfd["JPY=X"], fred["DEXJPUS"])
    raw_map["usdthb"] = first_valid_series(yfd["THB=X"], fred["DEXTHUS"])
    raw_map["vix"] = first_valid_series(yfd["^VIX"], fred["VIXCLS"])
    raw_map["move"] = yfd["^MOVE"]
    raw_map["btc"] = yfd["BTC-USD"]

    # Monthly Inflation YoY (%)
    raw_map["cpi_yoy"] = (fred["CPIAUCSL"].pct_change(12) * 100.0).dropna() if not fred["CPIAUCSL"].empty else pd.Series(dtype=float)
    raw_map["core_pce_yoy"] = (fred["PCEPILFE"].pct_change(12) * 100.0).dropna() if not fred["PCEPILFE"].empty else pd.Series(dtype=float)
    raw_map["unrate"] = fred["UNRATE"]

    # 4) Compute Aligned Business-Day Metrics (Value, 1M RoC, 3M RoC, 3Y Z-Score)
    aligned_vals: Dict[str, pd.Series] = {}
    roc1m_map: Dict[str, pd.Series] = {}
    roc3m_map: Dict[str, pd.Series] = {}
    zscore_map: Dict[str, pd.Series] = {}
    indicators_out: Dict[str, dict] = {}

    for key, meta in INDICATOR_META.items():
        orig = raw_map.get(key, pd.Series(dtype=float))
        as_of = orig.index[-1].strftime("%Y-%m-%d") if not orig.empty else now_utc.strftime("%Y-%m-%d")

        s_b = align_business_days(orig, bdays)
        r1 = compute_roc_series(s_b, 21, meta["roc_mode"])
        r3 = compute_roc_series(s_b, 63, meta["roc_mode"])
        zs = compute_zscore_series(s_b)

        aligned_vals[key] = s_b
        roc1m_map[key] = r1
        roc3m_map[key] = r3
        zscore_map[key] = zs

        last_val = float(s_b.dropna().iloc[-1]) if not s_b.dropna().empty else 0.0
        last_r1 = float(r1.dropna().iloc[-1]) if not r1.dropna().empty else 0.0
        last_r3 = float(r3.dropna().iloc[-1]) if not r3.dropna().empty else 0.0
        last_z = float(zs.dropna().iloc[-1]) if not zs.dropna().empty else 0.0

        indicators_out[key] = {
            "name": meta["name"],
            "unit": meta["unit"],
            "tier": meta["tier"],
            "axis": meta["axis"],
            "weight": meta["weight"],
            "direction": meta["direction"],
            "value": safe_round(last_val, meta["dec"]),
            "roc_1m": safe_round(last_r1, 2),
            "roc_3m": safe_round(last_r3, 2),
            "z_score": safe_round(last_z, 2),
            "as_of": as_of,
            "source": meta["source"],
        }

    # 5) Compute Daily Axis Scores History & 20D EMA (for Trajectory + Days-in-Regime)
    score_df = pd.DataFrame(index=bdays, columns=["growth_raw", "inflation_raw", "liquidity_raw"], dtype=float)
    for ax_name in ("growth", "inflation", "liquidity"):
        num = pd.Series(0.0, index=bdays)
        den = pd.Series(0.0, index=bdays)
        for key, meta in INDICATOR_META.items():
            if meta["axis"] != ax_name:
                continue
            s1, s3 = get_roc_scales(key, meta["unit"])
            r1_n = (roc1m_map[key] / s1).clip(-1.5, 1.5) / 1.5
            r3_n = (roc3m_map[key] / s3).clip(-1.5, 1.5) / 1.5
            roc_norm = 0.45 * r1_n + 0.55 * r3_n
            z_norm = (zscore_map[key] / 2.2).clip(-1.0, 1.0)
            ind_score = (0.60 * roc_norm + 0.40 * z_norm) * meta["direction"] * 100.0
            eff_w = meta["weight"] * TIER_MULTIPLIER[meta["tier"]]

            valid_mask = ind_score.notna()
            num = num + ind_score.fillna(0.0) * eff_w
            den = den + valid_mask.astype(float) * eff_w

        score_df[f"{ax_name}_raw"] = (num / den.replace(0, np.nan)).clip(-100.0, 100.0).fillna(0.0)

    score_df["growth_ema20"] = score_df["growth_raw"].ewm(span=20, adjust=False).mean().clip(-100.0, 100.0)
    score_df["inflation_ema20"] = score_df["inflation_raw"].ewm(span=20, adjust=False).mean().clip(-100.0, 100.0)
    score_df["liquidity_ema20"] = score_df["liquidity_raw"].ewm(span=20, adjust=False).mean().clip(-100.0, 100.0)

    # Calculate consecutive days in current EMA20 regime
    latest_row = score_df.iloc[-1]
    curr_code = classify_regime(float(latest_row["growth_ema20"]), float(latest_row["inflation_ema20"]))
    days_in_regime = 0
    for idx in range(len(score_df) - 1, -1, -1):
        row = score_df.iloc[idx]
        if classify_regime(float(row["growth_ema20"]), float(row["inflation_ema20"])) == curr_code:
            days_in_regime += 1
        else:
            break

    # Extract 4 Trajectory Points (3M -> 1M -> 1W -> Now)
    def traj_point(offset_back: int, label: str) -> dict:
        pos = max(0, len(score_df) - 1 - offset_back)
        r = score_df.iloc[pos]
        return {
            "label": label,
            "date": score_df.index[pos].strftime("%Y-%m-%d"),
            "growth": safe_round(r["growth_ema20"], 1),
            "inflation": safe_round(r["inflation_ema20"], 1),
            "liquidity": safe_round(r["liquidity_ema20"], 1),
        }

    trajectory = [
        traj_point(63, "3M Ago"),
        traj_point(21, "1M Ago"),
        traj_point(5, "1W Ago"),
        traj_point(0, "Now (EMA20)"),
    ]

    # 6) Cross-Asset Ratios & 60D Rolling SPY-TLT Correlation
    def ratio_stats(
        num_sym: str,
        den_sym: str,
        name: str,
        pair: str,
        dec: int,
        pos_sig: str,
        neg_sig: str,
        pos_desc: str,
        neg_desc: str,
    ) -> dict:
        s_num = align_business_days(yfd[num_sym], bdays)
        s_den = align_business_days(yfd[den_sym], bdays).replace(0, np.nan)
        rat = (s_num / s_den).dropna()
        if rat.empty:
            return {"name": name, "pair": pair, "value": 0.0, "roc_1m": 0.0, "roc_3m": 0.0, "z_score": 0.0, "signal": "N/A", "desc": "ไม่มีข้อมูล"}
        r1 = compute_roc_series(rat, 21, "pct").dropna()
        r3 = compute_roc_series(rat, 63, "pct").dropna()
        zs = compute_zscore_series(rat).dropna()
        val = float(rat.iloc[-1])
        v_r1 = float(r1.iloc[-1]) if not r1.empty else 0.0
        v_r3 = float(r3.iloc[-1]) if not r3.empty else 0.0
        v_z = float(zs.iloc[-1]) if not zs.empty else 0.0
        is_pos = v_r1 >= 0
        return {
            "name": name,
            "pair": pair,
            "value": safe_round(val, dec),
            "roc_1m": safe_round(v_r1, 2),
            "roc_3m": safe_round(v_r3, 2),
            "z_score": safe_round(v_z, 2),
            "signal": pos_sig if is_pos else neg_sig,
            "desc": pos_desc if is_pos else neg_desc,
        }

    # 60D Rolling SPY vs TLT Correlation
    spy_ret = align_business_days(yfd["SPY"], bdays).pct_change()
    tlt_ret = align_business_days(yfd["TLT"], bdays).pct_change()
    corr60 = spy_ret.rolling(60, min_periods=30).corr(tlt_ret).dropna()
    if not corr60.empty:
        c_val = float(corr60.iloc[-1])
        c_r1 = float((corr60 - corr60.shift(21)).dropna().iloc[-1]) if len(corr60) > 22 else 0.0
        c_r3 = float((corr60 - corr60.shift(63)).dropna().iloc[-1]) if len(corr60) > 64 else 0.0
        c_z = float(compute_zscore_series(corr60).dropna().iloc[-1]) if len(corr60) > MIN_ZSCORE_OBS else 0.0
    else:
        c_val, c_r1, c_r3, c_z = 0.0, 0.0, 0.0, 0.0

    if c_val >= 0.30:
        corr_sig, corr_desc = "Impaired Hedge", "ความสัมพันธ์เป็นบวก (หุ้นและบอนด์เคลื่อนไหวทางเดียวกัน) บอนด์ลดประสิทธิภาพการ Hedge"
    elif c_val <= -0.10:
        corr_sig, corr_desc = "Hedge Works", "ความสัมพันธ์เป็นลบ พันธบัตรรัฐบาลช่วยป้องกันความเสี่ยงให้พอร์ตหุ้นได้ดี"
    else:
        corr_sig, corr_desc = "Neutral Hedge", "ความสัมพันธ์ใกล้ศูนย์ ประสิทธิภาพการกระจายความเสี่ยงของบอนด์อยู่ในระดับกลาง"

    cross_asset_out = {
        "copper_gold": ratio_stats(
            "HG=F", "GC=F", "Copper / Gold", "HG=F / GC=F", 5,
            "Reflation / Growth", "Defensive / Slowdown",
            "ทองแดงแข็งกว่าทองคำ สะท้อนอุปสงค์เศรษฐกิจจริงยังยืนได้",
            "ทองคำแข็งกว่าทองแดง สะท้อนความต้องการสินทรัพย์ปลอดภัยและการชะลอตัว",
        ),
        "xly_xlp": ratio_stats(
            "XLY", "XLP", "Cyclicals / Defensives", "XLY / XLP", 2,
            "Risk-On Rotation", "Defensive Rotation",
            "เม็ดเงินในตลาดหุ้นยังเลือกกลุ่มฟุ่มเฟือยมากกว่ากลุ่มตั้งรับ",
            "เม็ดเงินในตลาดหุ้นหมุนเข้ากลุ่มสินค้าจำเป็นเชิงรับ (Risk-Off)",
        ),
        "hyg_ief": ratio_stats(
            "HYG", "IEF", "Credit Appetite", "HYG / IEF", 3,
            "Credit Healthy", "Credit Caution",
            "หุ้นกู้ High Yield แกร่งกว่าพันธบัตรรัฐบาล ไม่พบสัญญาณ Credit Stress",
            "พันธบัตรรัฐบาลแกร่งกว่าหุ้นกู้ High Yield ตลาดเริ่มระวังความเสี่ยงสินเชื่อ",
        ),
        "rsp_spy": ratio_stats(
            "RSP", "SPY", "Market Breadth", "RSP / SPY", 3,
            "Broad Breadth", "Narrow Breadth",
            "การปรับตัวของตลาดหุ้นกระจายตัวดีในหุ้นขนาดกลาง-เล็ก",
            "ดัชนีพึ่งพาหุ้นขนาดใหญ่ (Mega-Cap) มากกว่าการขึ้นกระจายทั้งตลาด",
        ),
        "spy_tlt_corr60": {
            "name": "60D Stock-Bond Corr",
            "pair": "SPY vs TLT",
            "value": safe_round(c_val, 2),
            "roc_1m": safe_round(c_r1, 2),
            "roc_3m": safe_round(c_r3, 2),
            "z_score": safe_round(c_z, 2),
            "signal": corr_sig,
            "desc": corr_desc,
        },
    }

    # 7) Valuation & Discount Rate Bridge
    fwd_pe = fetch_sp500_forward_pe(default_pe=22.5)
    sp500_ey = safe_round(100.0 / fwd_pe, 2)
    us10y_val = indicators_out["us10y"]["value"]
    real10y_val = indicators_out["real10y"]["value"]
    hy_oas_val = indicators_out["hy_oas"]["value"]

    g_ema = safe_round(latest_row["growth_ema20"], 1)
    i_ema = safe_round(latest_row["inflation_ema20"], 1)
    l_ema = safe_round(latest_row["liquidity_ema20"], 1)

    confidence_pct = int(min(98, max(15, round((math.hypot(g_ema, i_ema) / 75.0) * 100.0))))
    is_transitional = abs(g_ema) < 15.0 and abs(i_ema) < 15.0

    # Assemble Final JSON
    payload = {
        "meta": {
            "generated_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "generated_at_ict": now_ict.strftime("%Y-%m-%d %H:%M ICT"),
            "version": "3.2-quant-python",
            "data_sources": ["FRED Public CSV", "Yahoo Finance (yfinance)"],
        },
        "regime": {
            "current": REGIME_NAMES[curr_code],
            "code": curr_code,
            "confirmed": days_in_regime >= 5 and not is_transitional,
            "days_in_regime": days_in_regime,
            "confidence_pct": confidence_pct,
            "is_transitional": is_transitional,
            "scores": {
                "growth_raw": safe_round(latest_row["growth_raw"], 1),
                "inflation_raw": safe_round(latest_row["inflation_raw"], 1),
                "liquidity_raw": safe_round(latest_row["liquidity_raw"], 1),
                "growth_ema20": g_ema,
                "inflation_ema20": i_ema,
                "liquidity_ema20": l_ema,
            },
            "trajectory": trajectory,
            "tail_risk_alerts": [],
        },
        "indicators": indicators_out,
        "cross_asset": cross_asset_out,
        "valuation_bridge": {
            "sp500_fwd_pe": fwd_pe,
            "sp500_ey": sp500_ey,
            "us10y": us10y_val,
            "equity_yield_gap": safe_round(sp500_ey - us10y_val, 2),
            "real_rate_10y": real10y_val,
            "hy_oas": hy_oas_val,
        },
    }
    return payload


def write_github_workflow() -> None:
    wf_dir = os.path.join(".github", "workflows")
    os.makedirs(wf_dir, exist_ok=True)
    wf_path = os.path.join(wf_dir, "update_macro.yml")
    with open(wf_path, "w", encoding="utf-8") as f:
        f.write(GITHUB_WORKFLOW_YAML)
    print(f"[DONE] สร้างไฟล์ GitHub Actions Workflow เรียบร้อยที่: {wf_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Free Macro Quant Data Fetcher (FRED + Yahoo Finance)")
    parser.add_argument("--output", default="macro_data.json", help="Path ของไฟล์ JSON ปลายทาง (default: macro_data.json)")
    parser.add_argument("--write-workflow", action="store_true", help="สร้างไฟล์ .github/workflows/update_macro.yml สำหรับรันฟรีอัตโนมัติบน GitHub Actions")
    args = parser.parse_args()

    if args.write_workflow:
        write_github_workflow()
        return

    data = build_macro_data()
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)

    reg = data["regime"]
    sc = reg["scores"]
    print("\n========================================================")
    print(f"[SUCCESS] บันทึกไฟล์เรียบร้อยที่: {args.output}")
    print(f"Regime  : {reg['current']} ({reg['confidence_pct']}% | {reg['days_in_regime']}D)")
    print(f"EMA20   : Growth {sc['growth_ema20']:+.1f} | Inflation {sc['inflation_ema20']:+.1f} | Liquidity {sc['liquidity_ema20']:+.1f}")
    print("========================================================")


if __name__ == "__main__":
    main()