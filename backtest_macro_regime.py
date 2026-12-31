#!/usr/bin/env python3
"""
Macro Quant Regime Historical Backtest (10–15 Years Real Data) — V3.2.5
=======================================================================
สคริปต์ทดสอบย้อนหลัง (Historical Backtest) ด้วยข้อมูลจริงจาก FRED
และ Yahoo Finance (ฟรี 100%) โดยใช้สูตรโมเดลเดียวกับ
`fetch_macro_data.py` และ `macro_regime_board.html` (V3.2.2 Quant Edition)

อัปเกรดใน V3.2.5 (แก้ปัญหา FRED Read timed out แบบเบ็ดเสร็จ):
  - ใช้ `requests.get` + User-Agent แบบเดียวกับ `fetch_macro_data.py` (ไม่ใช้ Chrome UA ปลอม)
  - ขยาย Read Timeout เป็น 45 วินาที สำหรับไฟล์ประวัติย้อนหลัง 20 ปี
  - เพิ่มระบบ Auto-Fallback ไปใช้ `curl` (HTTP/2) อัตโนมัติทันที หาก `requests` ติด Timeout
  - พิมพ์ป้ายเวอร์ชัน `[VERSION] V3.2.5` บรรทัดแรกสุดของ Log เพื่อยืนยันว่าอัปเดตไฟล์ทับแล้ว
  - รองรับ Official Free FRED API (`--fred-api-key` หรือตัวแปร `FRED_API_KEY`)

หลักการป้องกันอคติทางสถิติ (Anti-Look-Ahead Bias Safeguards):
  1. Publication Lag Adjustment: เลื่อนตัวเลขรายเดือน/รายสัปดาห์ตามรอบประกาศจริง
  2. Strict T+1 Execution Lag: ใช้สัญญาณ Regime สิ้นวัน t รับผลตอบแทนในวัน t+1 เสมอ
  3. 3-Year Rolling Z-Score Warm-up: ดึงข้อมูลเผื่อก่อนวันเริ่ม Backtest 4 ปี
  4. Total Return (Dividend-Adjusted): ใช้ราคาปรับปันผล + ดอกเบี้ย 3M T-Bill (DGS3MO)

ตัวอย่างคำสั่งรัน:
  python -u backtest_macro_regime.py --years 15 --confirm-days 5
  python -u backtest_macro_regime.py --years 15 --confirm-days 5 --fred-api-key YOUR_FREE_KEY
  python -u backtest_macro_regime.py --write-workflow
"""

import argparse
import io
import json
import math
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests

try:
    import yfinance as yf
except ImportError:
    print(
        "[ERROR] ไม่พบไลบรารี yfinance กรุณาติดตั้งด้วยคำสั่ง:\n"
        "  pip install pandas numpy requests yfinance matplotlib",
        file=sys.stderr,
        flush=True,
    )
    sys.exit(1)

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    HAS_MPL = True
except ImportError:
    HAS_MPL = False


# =============================================================================
# 1. MODEL SPECIFICATION (EXACT MATCH WITH V3.2.2 QUANT ENGINE)
# =============================================================================
SCRIPT_VERSION = "V3.2.5"
ZSCORE_WINDOW_DAYS = 756   # ~3 ปี (252 วันทำการ x 3)
MIN_ZSCORE_OBS = 60
TRANSITIONAL_BAND = 15.0   # โซนรอยต่อ |Growth| < 15 และ |Inflation| < 15
CONNECT_TIMEOUT = 15
READ_TIMEOUT = 45

# ใช้ User-Agent แบบเดียวกับ fetch_macro_data.py (ผ่าน FRED WAF บน GitHub Actions ได้ปกติ)
CLEAN_HEADERS = {
    "User-Agent": "MacroQuantBoard/3.2 (Free FRED CSV Fetcher)",
}

TIER_MULTIPLIER = {
    "Leading": 1.00,
    "Coincident": 0.65,
    "Lagging": 0.35,
}

# ระยะเวลาหน่วงการประกาศข้อมูลจริงโดยประมาณ (หน่วย: วันทำการ) เพื่อป้องกัน Look-Ahead Bias
PUB_LAG_BDAYS: Dict[str, int] = {
    "us10y": 0, "t10y3m": 0, "t10y2y": 0, "real10y": 0, "breakeven10y": 0,
    "sofr_iorb": 1, "hy_oas": 1, "wti": 0, "brent": 0, "copper": 0,
    "gold": 0, "dxy": 0, "usdjpy": 0, "usdthb": 0, "vix": 0, "move": 0, "btc": 0,
    "fed_net_liq": 5, "nfci": 5, "wresbal": 5, "ic4wsa": 5,
    "unrate": 25,
    "cpi_yoy": 30,
    "indpro_yoy": 32,
    "rrsfs_yoy": 32,
    "permit": 33,
    "core_pce_yoy": 42,
}

INDICATOR_META: Dict[str, dict] = {
    "us10y":        {"name": "US 10Y Treasury Yield",    "unit": "%",   "tier": "Coincident", "axis": "inflation", "weight": 1.4, "direction":  1, "roc_mode": "diff"},
    "t10y3m":       {"name": "10Y-3M Yield Curve",       "unit": "%",   "tier": "Leading",    "axis": "growth",    "weight": 1.6, "direction":  1, "roc_mode": "diff"},
    "t10y2y":       {"name": "10Y-2Y Yield Curve",       "unit": "%",   "tier": "Leading",    "axis": "growth",    "weight": 1.2, "direction":  1, "roc_mode": "diff"},
    "real10y":      {"name": "US 10Y Real Yield (TIPS)", "unit": "%",   "tier": "Coincident", "axis": "inflation", "weight": 1.4, "direction":  1, "roc_mode": "diff"},
    "breakeven10y": {"name": "10Y Breakeven Inflation",  "unit": "%",   "tier": "Leading",    "axis": "inflation", "weight": 1.5, "direction":  1, "roc_mode": "diff"},
    "fed_net_liq":  {"name": "Fed Net Liquidity",        "unit": "$T",  "tier": "Leading",    "axis": "liquidity", "weight": 1.8, "direction":  1, "roc_mode": "pct"},
    "nfci":         {"name": "Chicago Fed NFCI",         "unit": "idx", "tier": "Leading",    "axis": "liquidity", "weight": 1.5, "direction": -1, "roc_mode": "diff"},
    "wresbal":      {"name": "Bank Reserves (WRESBAL)",  "unit": "$T",  "tier": "Leading",    "axis": "liquidity", "weight": 1.2, "direction":  1, "roc_mode": "pct"},
    "sofr_iorb":    {"name": "SOFR - IORB Spread",       "unit": "bps", "tier": "Leading",    "axis": "liquidity", "weight": 1.4, "direction": -1, "roc_mode": "diff"},
    "hy_oas":       {"name": "HY Credit Spread (OAS)",   "unit": "%",   "tier": "Leading",    "axis": "growth",    "weight": 1.8, "direction": -1, "roc_mode": "diff"},
    "ic4wsa":       {"name": "Initial Jobless Claims 4W","unit": "K",   "tier": "Leading",    "axis": "growth",    "weight": 1.5, "direction": -1, "roc_mode": "pct"},
    "permit":       {"name": "US Building Permits",      "unit": "K",   "tier": "Leading",    "axis": "growth",    "weight": 1.4, "direction":  1, "roc_mode": "pct"},
    "indpro_yoy":   {"name": "US Industrial Prod YoY",   "unit": "%",   "tier": "Coincident", "axis": "growth",    "weight": 1.3, "direction":  1, "roc_mode": "diff"},
    "rrsfs_yoy":    {"name": "US Real Retail Sales YoY", "unit": "%",   "tier": "Coincident", "axis": "growth",    "weight": 1.3, "direction":  1, "roc_mode": "diff"},
    "wti":          {"name": "WTI Crude Oil",            "unit": "$",   "tier": "Leading",    "axis": "inflation", "weight": 1.6, "direction":  1, "roc_mode": "pct"},
    "brent":        {"name": "Brent Crude Oil",          "unit": "$",   "tier": "Leading",    "axis": "inflation", "weight": 1.2, "direction":  1, "roc_mode": "pct"},
    "copper":       {"name": "Copper Futures (HG)",      "unit": "$",   "tier": "Leading",    "axis": "growth",    "weight": 1.4, "direction":  1, "roc_mode": "pct"},
    "gold":         {"name": "Gold (XAU/USD)",           "unit": "$",   "tier": "Coincident", "axis": "monitor",   "weight": 0.0, "direction":  1, "roc_mode": "pct"},
    "dxy":          {"name": "US Dollar Index (DXY)",    "unit": "idx", "tier": "Coincident", "axis": "liquidity", "weight": 1.3, "direction": -1, "roc_mode": "pct"},
    "usdjpy":       {"name": "USD/JPY",                  "unit": "¥",   "tier": "Coincident", "axis": "liquidity", "weight": 0.8, "direction": -1, "roc_mode": "pct"},
    "usdthb":       {"name": "USD/THB",                  "unit": "฿",   "tier": "Coincident", "axis": "liquidity", "weight": 0.6, "direction": -1, "roc_mode": "pct"},
    "vix":          {"name": "CBOE VIX Index",           "unit": "idx", "tier": "Leading",    "axis": "liquidity", "weight": 1.3, "direction": -1, "roc_mode": "pct"},
    "move":         {"name": "ICE BofA MOVE Index",      "unit": "idx", "tier": "Leading",    "axis": "liquidity", "weight": 1.4, "direction": -1, "roc_mode": "pct"},
    "btc":          {"name": "Bitcoin (BTC/USD)",        "unit": "$",   "tier": "Leading",    "axis": "liquidity", "weight": 1.0, "direction":  1, "roc_mode": "pct"},
    "cpi_yoy":      {"name": "US CPI YoY",               "unit": "%",   "tier": "Lagging",    "axis": "inflation", "weight": 1.2, "direction":  1, "roc_mode": "diff"},
    "core_pce_yoy": {"name": "US Core PCE YoY",          "unit": "%",   "tier": "Lagging",    "axis": "inflation", "weight": 1.2, "direction":  1, "roc_mode": "diff"},
    "unrate":       {"name": "US Unemployment Rate",     "unit": "%",   "tier": "Lagging",    "axis": "growth",    "weight": 1.0, "direction": -1, "roc_mode": "diff"},
}

ASSETS_TO_TEST = ["SPY", "QQQ", "TLT", "GLD", "DBC", "BTC-USD"]
REGIME_ORDER_5 = ["GOLDILOCKS", "REFLATION", "STAGFLATION", "DEFLATION", "TRANSITIONAL"]
REGIME_ORDER_4 = ["GOLDILOCKS", "REFLATION", "STAGFLATION", "DEFLATION"]

REGIME_COLORS = {
    "GOLDILOCKS":   "#10b981",
    "REFLATION":    "#f59e0b",
    "STAGFLATION":  "#f43f5e",
    "DEFLATION":    "#38bdf8",
    "TRANSITIONAL": "#94a3b8",
}

PLAYBOOK_WEIGHTS: Dict[str, Dict[str, float]] = {
    "GOLDILOCKS":   {"QQQ": 0.45, "SPY": 0.35, "GLD": 0.10, "TLT": 0.10, "DBC": 0.00, "CASH": 0.00},
    "REFLATION":    {"QQQ": 0.00, "SPY": 0.40, "GLD": 0.15, "TLT": 0.00, "DBC": 0.30, "CASH": 0.15},
    "STAGFLATION":  {"QQQ": 0.00, "SPY": 0.00, "GLD": 0.40, "TLT": 0.00, "DBC": 0.30, "CASH": 0.30},
    "DEFLATION":    {"QQQ": 0.00, "SPY": 0.00, "GLD": 0.30, "TLT": 0.50, "DBC": 0.00, "CASH": 0.20},
    "TRANSITIONAL": {"QQQ": 0.00, "SPY": 0.35, "GLD": 0.20, "TLT": 0.20, "DBC": 0.00, "CASH": 0.25},
}

GITHUB_BACKTEST_WORKFLOW_YAML = """name: Run Macro Historical Backtest (15Y)

on:
  workflow_dispatch:
    inputs:
      years:
        description: 'จำนวนปีย้อนหลัง (เช่น 15 หรือ 10)'
        required: true
        default: '15'
      confirm_days:
        description: 'จำนวนวันทำการยืนยัน Regime (แนะนำ 5)'
        required: true
        default: '5'
      fred_api_key:
        description: 'Optional: Free FRED API Key (ปล่อยว่างได้ จะดึง CSV/curl อัตโนมัติ)'
        required: false
        default: ''

permissions:
  contents: write

jobs:
  run-backtest:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: '3.11'

      - name: Install Python packages
        run: pip install --no-cache-dir pandas numpy requests yfinance matplotlib

      - name: Execute Historical Backtest
        env:
          FRED_API_KEY: ${{ github.event.inputs.fred_api_key }}
        run: |
          SCRIPT=$(ls backtest_macro_regime*.py 2>/dev/null | head -n 1 || true)
          if [ -z "$SCRIPT" ]; then
            echo "[ERROR] ไม่พบไฟล์ backtest_macro_regime.py ในกล่อง repository! รายชื่อไฟล์ที่มีอยู่:"
            ls -la
            exit 1
          fi
          echo "Running script: $SCRIPT"
          python -u "$SCRIPT" --years "${{ github.event.inputs.years || '15' }}" --confirm-days "${{ github.event.inputs.confirm_days || '5' }}"

      - name: Upload Backtest Artifacts (Charts & CSV)
        uses: actions/upload-artifact@v4
        with:
          name: backtest-results
          path: backtest_output/

      - name: Commit summary & chart to repository
        run: |
          git config --local user.name "github-actions[bot]"
          git config --local user.email "41898282+github-actions[bot]@users.noreply.github.com"
          git add backtest_output/backtest_summary.md backtest_output/backtest_charts.png backtest_output/backtest_metrics_5state.csv backtest_output/backtest_playbook_summary.csv
          git diff --staged --quiet || git commit -m "chore: update 15Y macro regime backtest results"
          git push
"""


# =============================================================================
# 2. DATA FETCHERS (FRED API + PUBLIC CSV + CURL HTTP/2 FALLBACK + YAHOO)
# =============================================================================
def _parse_fred_csv(text: str, series_id: str) -> pd.Series:
    cleaned = text.lstrip()
    if cleaned.startswith("<!DOCTYPE") or cleaned.startswith("<html"):
        raise ValueError("FRED returned HTML page instead of CSV")
    df = pd.read_csv(io.StringIO(cleaned))
    if df.shape[1] < 2:
        raise ValueError("Invalid FRED CSV format")
    d_col, v_col = df.columns[0], df.columns[1]
    df[d_col] = pd.to_datetime(df[d_col], errors="coerce")
    df[v_col] = pd.to_numeric(df[v_col], errors="coerce")
    df = df.dropna(subset=[d_col, v_col]).sort_values(d_col)
    s = pd.Series(df[v_col].values, index=df[d_col], name=series_id)
    return s[~s.index.duplicated(keep="last")].sort_index()


def fetch_fred_series(
    series_id: str,
    start_date: str,
    fred_api_key: Optional[str] = None,
    use_curl: bool = False,
    retries: int = 2,
) -> pd.Series:
    """
    ดึงข้อมูลอนุกรมเวลาย้อนหลังจาก FRED รองรับ 3 โหมด:
      1) Official FRED JSON API (เมื่อระบุ --fred-api-key)
      2) System curl (HTTP/2 native TLS stack — ใช้เป็น Auto-Fallback หาก requests ติด Timeout)
      3) Plain requests.get ด้วย User-Agent เดียวกับ fetch_macro_data.py
    """
    last_err: Optional[Exception] = None
    csv_url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={start_date}"

    for attempt in range(1, retries + 1):
        try:
            if fred_api_key:
                url = "https://api.stlouisfed.org/fred/series/observations"
                params = {
                    "series_id": series_id,
                    "api_key": fred_api_key.strip(),
                    "file_type": "json",
                    "observation_start": start_date,
                }
                resp = requests.get(
                    url,
                    params=params,
                    headers=CLEAN_HEADERS,
                    timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
                )
                resp.raise_for_status()
                payload = resp.json()
                obs = payload.get("observations", [])
                if not obs:
                    raise ValueError(payload.get("error_message", "Empty FRED API observations"))
                dates = [o["date"] for o in obs if o.get("value") not in (None, "", ".")]
                vals = [float(o["value"]) for o in obs if o.get("value") not in (None, "", ".")]
                s = pd.Series(vals, index=pd.to_datetime(dates), name=series_id)
                s = s[~s.index.duplicated(keep="last")].sort_index()
                mode_tag = "FRED-API"
            elif use_curl:
                proc = subprocess.run(
                    [
                        "curl", "-fsSL",
                        "--connect-timeout", str(CONNECT_TIMEOUT),
                        "--max-time", str(READ_TIMEOUT),
                        csv_url,
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode != 0:
                    err_msg = (proc.stderr or f"curl exit {proc.returncode}").strip()
                    raise ValueError(err_msg)
                s = _parse_fred_csv(proc.stdout, series_id)
                mode_tag = "FRED-CURL"
            else:
                resp = requests.get(
                    csv_url,
                    headers=CLEAN_HEADERS,
                    timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
                )
                if resp.status_code != 200:
                    raise ValueError(f"HTTP {resp.status_code}: {resp.text[:120].strip()}")
                s = _parse_fred_csv(resp.text, series_id)
                mode_tag = "FRED-CSV"

            if s.empty:
                raise ValueError("No valid numeric observations")
            print(
                f"  [OK] {mode_tag:<9} {series_id:<14} | {len(s):>5} rows | "
                f"{s.index[0].strftime('%Y-%m-%d')} -> {s.index[-1].strftime('%Y-%m-%d')}",
                flush=True,
            )
            return s
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(1.5 * attempt)

    print(f"  [WARN] FRED {series_id} failed: {last_err}", file=sys.stderr, flush=True)
    return pd.Series(dtype=float, name=series_id)


def fetch_yahoo_closes(tickers: List[str], start_date: str) -> Dict[str, pd.Series]:
    """ดึงราคาปิดปรับปันผลย้อนหลัง (Total Return Proxy) จาก Yahoo Finance"""
    out: Dict[str, pd.Series] = {}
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
        print(f"  [WARN] Yahoo batch download failed: {exc}", file=sys.stderr, flush=True)
        raw = pd.DataFrame()

    for sym in tickers:
        s = pd.Series(dtype=float, name=sym)
        try:
            if isinstance(raw.columns, pd.MultiIndex) and sym in raw.columns.get_level_values(0):
                sub = raw[sym]
                col = "Close" if "Close" in sub.columns else sub.columns[0]
                sq = sub[col].squeeze()
                if isinstance(sq, pd.Series):
                    s = pd.to_numeric(sq, errors="coerce").dropna()
            elif not raw.empty and "Close" in raw.columns and len(tickers) == 1:
                sq = raw["Close"].squeeze()
                if isinstance(sq, pd.Series):
                    s = pd.to_numeric(sq, errors="coerce").dropna()
        except Exception:
            s = pd.Series(dtype=float, name=sym)

        if s.empty:
            try:
                hist = yf.Ticker(sym).history(start=start_date, auto_adjust=True)
                if not hist.empty and "Close" in hist.columns:
                    s = pd.to_numeric(hist["Close"], errors="coerce").dropna()
            except Exception as exc:
                print(f"  [WARN] Yahoo {sym} failed: {exc}", file=sys.stderr, flush=True)

        if not s.empty:
            if getattr(s.index, "tz", None) is not None:
                s.index = s.index.tz_localize(None)
            s = s[~s.index.duplicated(keep="last")].sort_index()
            print(
                f"  [OK] Yahoo     {sym:<14} | {len(s):>5} rows | "
                f"{s.index[0].strftime('%Y-%m-%d')} -> {s.index[-1].strftime('%Y-%m-%d')}",
                flush=True,
            )
        else:
            print(f"  [WARN] Yahoo     {sym:<14} | empty", file=sys.stderr, flush=True)
        out[sym] = s
    return out


# =============================================================================
# 3. QUANT ENGINE HELPERS (IDENTICAL TO V3.2.2)
# =============================================================================
def align_business_days(series: pd.Series, bdays: pd.DatetimeIndex) -> pd.Series:
    if series is None or series.empty:
        return pd.Series(index=bdays, dtype=float)
    s = series.copy()
    if getattr(s.index, "tz", None) is not None:
        s.index = s.index.tz_localize(None)
    s = s[~s.index.duplicated(keep="last")].sort_index()
    combined = bdays.union(s.index)
    return s.reindex(combined).ffill().reindex(bdays)


def merge_prefer_first(primary: pd.Series, fallback: pd.Series) -> pd.Series:
    if primary is None or primary.empty:
        return fallback if fallback is not None else pd.Series(dtype=float)
    if fallback is None or fallback.empty:
        return primary
    return primary.combine_first(fallback).sort_index()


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


def classify_quadrant(g: float, i: float) -> str:
    if g >= 0 and i < 0:
        return "GOLDILOCKS"
    if g >= 0 and i >= 0:
        return "REFLATION"
    if g < 0 and i >= 0:
        return "STAGFLATION"
    return "DEFLATION"


def classify_5state(g: float, i: float) -> str:
    if abs(g) < TRANSITIONAL_BAND and abs(i) < TRANSITIONAL_BAND:
        return "TRANSITIONAL"
    return classify_quadrant(g, i)


def apply_confirmation_filter(regime_series: pd.Series, confirm_days: int) -> pd.Series:
    if confirm_days <= 1 or regime_series.empty:
        return regime_series.copy()

    vals = regime_series.values
    out = [vals[0]]
    current = vals[0]
    pending = None
    streak = 0

    for idx in range(1, len(vals)):
        v = vals[idx]
        if v == current:
            pending = None
            streak = 0
            out.append(current)
        else:
            if v == pending:
                streak += 1
            else:
                pending = v
                streak = 1
            if streak >= confirm_days:
                current = v
                pending = None
                streak = 0
            out.append(current)

    return pd.Series(out, index=regime_series.index, name=regime_series.name)


# =============================================================================
# 4. BUILD HISTORICAL REGIME SERIES (WITH POINT-IN-TIME PUBLICATION LAG)
# =============================================================================
def build_historical_dataset(
    fetch_start: str,
    end_date: str,
    use_pub_lag: bool = True,
    confirm_days: int = 1,
    fred_api_key: Optional[str] = None,
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.Series]:
    mode_label = "Official FRED API" if fred_api_key else f"FRED Public CSV (Timeout={READ_TIMEOUT}s)"
    print(f"[VERSION] backtest_macro_regime.py {SCRIPT_VERSION}", flush=True)
    print(f"=== 1) Downloading Historical Data ({fetch_start} -> {end_date}) [{mode_label}] ===", flush=True)

    fred_ids = [
        "DGS10", "DGS3MO", "T10Y3M", "T10Y2Y", "DFII10", "T10YIE",
        "WALCL", "WTREGEN", "RRPONTSYD", "NFCI", "WRESBAL",
        "SOFR", "IORB", "IOER", "BAMLH0A0HYM2", "IC4WSA",
        "PERMIT", "INDPRO", "RRSFS",
        "CPIAUCSL", "PCEPILFE", "UNRATE",
        "DCOILWTICO", "DCOILBRENTEU", "DEXJPUS", "DEXTHUS", "VIXCLS",
    ]

    fred: Dict[str, pd.Series] = {}
    use_curl = False

    # Pre-flight Probe บนตัวแรก (DGS10) พร้อม Auto-Fallback ไป curl หาก requests ติด Timeout
    first_id = fred_ids[0]
    fred[first_id] = fetch_fred_series(first_id, fetch_start, fred_api_key=fred_api_key, use_curl=False, retries=1)

    if fred[first_id].empty and not fred_api_key and shutil.which("curl"):
        print("  [INFO] FRED CSV ผ่าน Python requests ไม่ตอบสนอง — กำลังสลับทดสอบผ่าน curl (HTTP/2)...", flush=True)
        fred[first_id] = fetch_fred_series(first_id, fetch_start, fred_api_key=None, use_curl=True, retries=1)
        if not fred[first_id].empty:
            use_curl = True
            print("  [INFO] เชื่อมต่อ FRED ผ่าน curl (HTTP/2) สำเร็จ! จะใช้ curl สำหรับชุดข้อมูลที่เหลือ", flush=True)

    # ทดสอบตัวที่สอง (DGS3MO)
    second_id = fred_ids[1]
    fred[second_id] = fetch_fred_series(second_id, fetch_start, fred_api_key=fred_api_key, use_curl=use_curl, retries=2)

    if fred[first_id].empty and fred[second_id].empty:
        print(
            "\n" + "!" * 82 + "\n"
            f"[ABORT] ({SCRIPT_VERSION}) ไม่สามารถเชื่อมต่อ FRED ได้ทั้งผ่าน requests และ curl\n"
            "        สาเหตุ: เซิร์ฟเวอร์ fred.stlouisfed.org กำลังหน่วงเวลาหรือบล็อกกลุ่ม IP Cloud ชั่วคราว\n\n"
            "วิธีแก้ที่ชัวร์ 100% (ใช้ Free FRED API Key ผ่าน api.stlouisfed.org ซึ่งไม่โดนบล็อก):\n"
            "  1) สมัครรับ API Key ฟรี (1 นาที): https://fred.stlouisfed.org/docs/api/api_key.html\n"
            "  2) บน GitHub Actions: กด Run workflow แล้ววาง API Key ในช่อง 'fred_api_key'\n"
            "  3) บน Google Colab: รันด้วย --fred-api-key YOUR_FREE_KEY\n"
            + "!" * 82,
            file=sys.stderr,
            flush=True,
        )
        sys.exit(2)

    for fid in fred_ids[2:]:
        fred[fid] = fetch_fred_series(fid, fetch_start, fred_api_key=fred_api_key, use_curl=use_curl, retries=2)

    fred_ok = sum(1 for s in fred.values() if not s.empty)
    if fred_ok < 15:
        print(
            f"\n[ABORT] ดึงข้อมูลจาก FRED สำเร็จเพียง {fred_ok}/{len(fred_ids)} ตัว (ต่ำกว่าเกณฑ์ขั้นต่ำ 15 ตัว)\n"
            "        กรุณารันใหม่โดยใส่ Free FRED API Key ครับ",
            file=sys.stderr,
            flush=True,
        )
        sys.exit(2)

    yf_macro_tickers = ["^TNX", "CL=F", "BZ=F", "HG=F", "GC=F", "DX-Y.NYB", "JPY=X", "THB=X", "^VIX", "^MOVE"]
    all_yf_tickers = list(dict.fromkeys(yf_macro_tickers + ASSETS_TO_TEST))
    yfd = fetch_yahoo_closes(all_yf_tickers, fetch_start)

    bdays = pd.bdate_range(start=fetch_start, end=end_date)

    raw_map: Dict[str, pd.Series] = {}
    raw_map["us10y"] = merge_prefer_first(fred["DGS10"], yfd["^TNX"])
    raw_map["t10y3m"] = fred["T10Y3M"]
    raw_map["t10y2y"] = fred["T10Y2Y"]
    raw_map["real10y"] = fred["DFII10"]
    raw_map["breakeven10y"] = fred["T10YIE"]

    if not fred["WALCL"].empty and not fred["WTREGEN"].empty:
        walcl_t = align_business_days(fred["WALCL"], bdays) / 1_000_000.0
        tga_t = align_business_days(fred["WTREGEN"], bdays) / 1_000_000.0
        rrp_t = align_business_days(fred["RRPONTSYD"], bdays).fillna(0.0) / 1_000.0
        raw_map["fed_net_liq"] = (walcl_t - tga_t - rrp_t).dropna()
    else:
        raw_map["fed_net_liq"] = pd.Series(dtype=float)

    raw_map["nfci"] = fred["NFCI"]

    if not fred["WRESBAL"].empty:
        w_med = float(fred["WRESBAL"].median())
        divisor = 1_000_000.0 if w_med > 50_000 else 1_000.0
        raw_map["wresbal"] = fred["WRESBAL"] / divisor
    else:
        raw_map["wresbal"] = pd.Series(dtype=float)

    iorb_full = merge_prefer_first(fred["IORB"], fred["IOER"])
    if not fred["SOFR"].empty and not iorb_full.empty:
        sofr_b = align_business_days(fred["SOFR"], bdays)
        iorb_b = align_business_days(iorb_full, bdays)
        raw_map["sofr_iorb"] = ((sofr_b - iorb_b) * 100.0).dropna()
    else:
        raw_map["sofr_iorb"] = pd.Series(dtype=float)

    raw_map["hy_oas"] = fred["BAMLH0A0HYM2"]
    if not fred["IC4WSA"].empty:
        ic_med = float(fred["IC4WSA"].median())
        raw_map["ic4wsa"] = fred["IC4WSA"] / (1000.0 if ic_med > 10_000 else 1.0)
    else:
        raw_map["ic4wsa"] = pd.Series(dtype=float)

    raw_map["permit"] = fred["PERMIT"]
    raw_map["indpro_yoy"] = (fred["INDPRO"].pct_change(12, fill_method=None) * 100.0).dropna() if not fred["INDPRO"].empty else pd.Series(dtype=float)
    raw_map["rrsfs_yoy"] = (fred["RRSFS"].pct_change(12, fill_method=None) * 100.0).dropna() if not fred["RRSFS"].empty else pd.Series(dtype=float)

    raw_map["wti"] = merge_prefer_first(yfd["CL=F"], fred["DCOILWTICO"])
    raw_map["brent"] = merge_prefer_first(yfd["BZ=F"], fred["DCOILBRENTEU"])
    raw_map["copper"] = yfd["HG=F"]
    raw_map["gold"] = yfd["GC=F"]
    raw_map["dxy"] = yfd["DX-Y.NYB"]
    raw_map["usdjpy"] = merge_prefer_first(yfd["JPY=X"], fred["DEXJPUS"])
    raw_map["usdthb"] = merge_prefer_first(yfd["THB=X"], fred["DEXTHUS"])
    raw_map["vix"] = merge_prefer_first(yfd["^VIX"], fred["VIXCLS"])
    raw_map["move"] = yfd["^MOVE"]
    raw_map["btc"] = yfd["BTC-USD"]

    raw_map["cpi_yoy"] = (fred["CPIAUCSL"].pct_change(12, fill_method=None) * 100.0).dropna() if not fred["CPIAUCSL"].empty else pd.Series(dtype=float)
    raw_map["core_pce_yoy"] = (fred["PCEPILFE"].pct_change(12, fill_method=None) * 100.0).dropna() if not fred["PCEPILFE"].empty else pd.Series(dtype=float)
    raw_map["unrate"] = fred["UNRATE"]

    print(f"\n=== 2) Computing Daily Quant Scores (Pub-Lag: {'ON' if use_pub_lag else 'OFF'} | Confirm: {confirm_days}D) ===", flush=True)
    roc1m_map: Dict[str, pd.Series] = {}
    roc3m_map: Dict[str, pd.Series] = {}
    zscore_map: Dict[str, pd.Series] = {}

    for key, meta in INDICATOR_META.items():
        s_b = align_business_days(raw_map.get(key, pd.Series(dtype=float)), bdays)
        if use_pub_lag:
            lag = PUB_LAG_BDAYS.get(key, 0)
            if lag > 0:
                s_b = s_b.shift(lag)
        roc1m_map[key] = compute_roc_series(s_b, 21, meta["roc_mode"])
        roc3m_map[key] = compute_roc_series(s_b, 63, meta["roc_mode"])
        zscore_map[key] = compute_zscore_series(s_b)

    score_df = pd.DataFrame(index=bdays)
    for ax_name in ("growth", "inflation", "liquidity"):
        num = pd.Series(0.0, index=bdays)
        den = pd.Series(0.0, index=bdays)
        for key, meta in INDICATOR_META.items():
            if meta["axis"] != ax_name or meta["weight"] <= 0:
                continue
            s1, s3 = get_roc_scales(key, meta["unit"])
            r1_n = (roc1m_map[key] / s1).clip(-1.5, 1.5) / 1.5
            r3_n = (roc3m_map[key] / s3).clip(-1.5, 1.5) / 1.5
            roc_norm = 0.45 * r1_n + 0.55 * r3_n
            z_norm = (zscore_map[key] / 2.2).clip(-1.0, 1.0)
            ind_score = (0.60 * roc_norm + 0.40 * z_norm) * meta["direction"] * 100.0
            eff_w = meta["weight"] * TIER_MULTIPLIER[meta["tier"]]

            valid = ind_score.notna()
            num = num + ind_score.fillna(0.0) * eff_w
            den = den + valid.astype(float) * eff_w

        score_df[f"{ax_name}_raw"] = (num / den.replace(0, np.nan)).clip(-100.0, 100.0).fillna(0.0)
        score_df[f"{ax_name}_ema20"] = score_df[f"{ax_name}_raw"].ewm(span=20, adjust=False).mean().clip(-100.0, 100.0)

    raw_5 = pd.Series(
        [classify_5state(g, i) for g, i in zip(score_df["growth_ema20"], score_df["inflation_ema20"])],
        index=bdays,
        name="regime_5state",
    )
    raw_4 = pd.Series(
        [classify_quadrant(g, i) for g, i in zip(score_df["growth_ema20"], score_df["inflation_ema20"])],
        index=bdays,
        name="regime_4quad",
    )

    score_df["regime_5state"] = apply_confirmation_filter(raw_5, confirm_days)
    score_df["regime_4quad"] = apply_confirmation_filter(raw_4, confirm_days)

    spy_dates = yfd["SPY"].index
    asset_prices = pd.DataFrame(index=spy_dates)
    for sym in ASSETS_TO_TEST:
        s = yfd.get(sym, pd.Series(dtype=float))
        if s.empty:
            asset_prices[sym] = np.nan
        else:
            asset_prices[sym] = s.reindex(spy_dates.union(s.index)).ffill().reindex(spy_dates)

    asset_returns = asset_prices.pct_change(fill_method=None)

    tbill_ann = align_business_days(fred["DGS3MO"], bdays).reindex(spy_dates).ffill().fillna(0.0) / 100.0
    cash_daily_ret = (1.0 + tbill_ann).pow(1.0 / 252.0) - 1.0
    cash_daily_ret.name = "CASH"

    regime_on_mkt = score_df.reindex(spy_dates.union(score_df.index)).ffill().reindex(spy_dates)
    return regime_on_mkt, asset_returns, cash_daily_ret


# =============================================================================
# 5. BACKTEST METRICS & CONDITIONAL PERFORMANCE ANALYSIS
# =============================================================================
def compute_max_drawdown(ret: pd.Series) -> float:
    r = ret.dropna()
    if r.empty:
        return 0.0
    eq = (1.0 + r).cumprod()
    peak = eq.cummax()
    dd = (eq / peak) - 1.0
    return float(dd.min()) * 100.0


def compute_episode_metrics(
    ret: pd.Series,
    regime_signal: pd.Series,
    target_regime: str,
    min_days: int = 5,
) -> Tuple[int, float, float]:
    df = pd.DataFrame({"r": ret, "reg": regime_signal}).dropna()
    if df.empty:
        return (0, 0.0, 0.0)

    is_target = df["reg"] == target_regime
    group_id = (is_target != is_target.shift(1)).cumsum()

    ep_rets: List[float] = []
    ep_dds: List[float] = []
    for _, grp in df[is_target].groupby(group_id[is_target]):
        if len(grp) < min_days:
            continue
        tot_r = (float((1.0 + grp["r"]).prod()) - 1.0) * 100.0
        dd = compute_max_drawdown(grp["r"])
        ep_rets.append(tot_r)
        ep_dds.append(dd)

    if not ep_rets:
        return (0, 0.0, 0.0)
    return (len(ep_rets), float(np.mean(ep_rets)), float(np.min(ep_dds)))


def analyze_conditional_performance(
    regime_signal: pd.Series,
    asset_returns: pd.DataFrame,
    cash_daily_ret: pd.Series,
    regime_order: List[str],
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    total_days = int(regime_signal.notna().sum())
    reg_rows = []
    metric_rows = []

    for reg in regime_order:
        mask = regime_signal == reg
        days = int(mask.sum())
        pct_time = (days / total_days * 100.0) if total_days > 0 else 0.0
        entries = int((mask & (~mask.shift(1, fill_value=False))).sum())
        avg_stay = (days / entries) if entries > 0 else 0.0
        reg_rows.append({
            "Regime": reg,
            "Days": days,
            "Pct_Time": round(pct_time, 1),
            "Episodes": entries,
            "Avg_Stay_Days": round(avg_stay, 1),
        })

        for sym in ASSETS_TO_TEST:
            sub = pd.DataFrame({
                "r": asset_returns[sym],
                "rf": cash_daily_ret,
                "reg": regime_signal,
            }).dropna(subset=["r", "reg"])

            sub_reg = sub[sub["reg"] == reg]
            n = len(sub_reg)
            if n < 5:
                metric_rows.append({
                    "Regime": reg, "Asset": sym, "Days": n,
                    "Ann_Ret_Geom": np.nan, "Ann_Ret_Arith": np.nan,
                    "Ann_Vol": np.nan, "Sharpe": np.nan, "Hit_Rate": np.nan,
                    "Cond_MaxDD": np.nan, "Worst_Ep_DD": np.nan, "Episodes_5D+": 0,
                })
                continue

            r = sub_reg["r"]
            rf = sub_reg["rf"].fillna(0.0)
            cum_mult = float((1.0 + r).prod())
            ann_geom = ((cum_mult ** (252.0 / n)) - 1.0) * 100.0 if cum_mult > 0 else -100.0
            ann_arith = float(r.mean()) * 252.0 * 100.0
            ann_vol = float(r.std(ddof=1)) * math.sqrt(252.0) * 100.0
            excess = r - rf
            sharpe = (float(excess.mean()) / float(excess.std(ddof=1)) * math.sqrt(252.0)) if float(excess.std(ddof=1)) > 1e-12 else 0.0
            hit_rate = float((r > 0).mean()) * 100.0
            cond_maxdd = compute_max_drawdown(r)
            ep_cnt, _, worst_ep_dd = compute_episode_metrics(sub["r"], sub["reg"], reg, min_days=5)

            metric_rows.append({
                "Regime": reg,
                "Asset": sym,
                "Days": n,
                "Ann_Ret_Geom": round(ann_geom, 2),
                "Ann_Ret_Arith": round(ann_arith, 2),
                "Ann_Vol": round(ann_vol, 2),
                "Sharpe": round(sharpe, 2),
                "Hit_Rate": round(hit_rate, 1),
                "Cond_MaxDD": round(cond_maxdd, 2),
                "Worst_Ep_DD": round(worst_ep_dd, 2),
                "Episodes_5D+": ep_cnt,
            })

    return pd.DataFrame(reg_rows), pd.DataFrame(metric_rows)


def compute_portfolio_stats(
    ret: pd.Series,
    rf: pd.Series,
    name: str,
    switches: int = 0,
    ann_turnover_pct: float = 0.0,
) -> dict:
    df = pd.DataFrame({"r": ret, "rf": rf}).dropna()
    r, rf_s = df["r"], df["rf"]
    n = len(r)
    if n < 20:
        return {"Strategy": name}

    years = n / 252.0
    total_mult = float((1.0 + r).prod())
    cagr = ((total_mult ** (1.0 / years)) - 1.0) * 100.0
    ann_vol = float(r.std(ddof=1)) * math.sqrt(252.0) * 100.0
    excess = r - rf_s
    sharpe = (float(excess.mean()) / float(excess.std(ddof=1)) * math.sqrt(252.0)) if float(excess.std(ddof=1)) > 1e-12 else 0.0
    downside = excess[excess < 0]
    down_std = float(downside.std(ddof=1)) * math.sqrt(252.0) if len(downside) > 2 else np.nan
    sortino = (float(excess.mean()) * 252.0 / down_std) if (down_std and down_std > 1e-12) else 0.0
    max_dd = compute_max_drawdown(r)
    calmar = (cagr / abs(max_dd)) if abs(max_dd) > 1e-9 else 0.0

    return {
        "Strategy": name,
        "Total_Ret_%": round((total_mult - 1.0) * 100.0, 1),
        "CAGR_%": round(cagr, 2),
        "Ann_Vol_%": round(ann_vol, 2),
        "Sharpe": round(sharpe, 2),
        "Sortino": round(sortino, 2),
        "MaxDD_%": round(max_dd, 2),
        "Calmar": round(calmar, 2),
        "Switches": switches,
        "Ann_Turnover_%": round(ann_turnover_pct, 1),
    }


def run_playbook_backtest(
    regime_signal: pd.Series,
    asset_returns: pd.DataFrame,
    cash_daily_ret: pd.Series,
    tc_bps: float = 10.0,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    cols = ["SPY", "QQQ", "TLT", "GLD", "DBC"]
    df_r = asset_returns[cols].copy()
    df_r["CASH"] = cash_daily_ret
    df_r = df_r.dropna()
    sig = regime_signal.reindex(df_r.index).ffill().dropna()
    df_r = df_r.loc[sig.index]

    weight_df = pd.DataFrame(
        [PLAYBOOK_WEIGHTS.get(r, PLAYBOOK_WEIGHTS["TRANSITIONAL"]) for r in sig],
        index=sig.index,
    )[["SPY", "QQQ", "TLT", "GLD", "DBC", "CASH"]]

    turnover = weight_df.diff().abs().sum(axis=1).fillna(0.0) / 2.0
    tc_cost = turnover * (tc_bps / 10_000.0) * 2.0
    switches = int((sig != sig.shift(1)).sum()) - 1
    ann_turnover = float(turnover.sum()) / (len(df_r) / 252.0) * 100.0

    playbook_ret = (weight_df * df_r).sum(axis=1) - tc_cost
    spy_ret = df_r["SPY"]
    ret_6040 = 0.60 * df_r["SPY"] + 0.40 * df_r["TLT"]
    ret_eqw = 0.25 * df_r["SPY"] + 0.25 * df_r["TLT"] + 0.25 * df_r["GLD"] + 0.25 * df_r["DBC"]

    rf = df_r["CASH"]
    summary = pd.DataFrame([
        compute_portfolio_stats(playbook_ret, rf, f"Macro Playbook ({tc_bps:.0f}bps TC)", max(0, switches), ann_turnover),
        compute_portfolio_stats(spy_ret, rf, "SPY Buy & Hold", 0, 0.0),
        compute_portfolio_stats(ret_6040, rf, "60/40 (SPY/TLT)", 0, 0.0),
        compute_portfolio_stats(ret_eqw, rf, "Equal Weight (SPY/TLT/GLD/DBC)", 0, 0.0),
    ])

    equity_df = pd.DataFrame({
        "Macro_Playbook": (1.0 + playbook_ret).cumprod() * 10_000.0,
        "SPY_BuyHold": (1.0 + spy_ret).cumprod() * 10_000.0,
        "Portfolio_60_40": (1.0 + ret_6040).cumprod() * 10_000.0,
        "Equal_Weight": (1.0 + ret_eqw).cumprod() * 10_000.0,
    })
    return summary, equity_df


# =============================================================================
# 6. FORMATTING, MARKDOWN REPORT & CHARTS
# =============================================================================
def pivot_matrix(metrics_df: pd.DataFrame, col: str, regime_order: List[str]) -> pd.DataFrame:
    piv = metrics_df.pivot(index="Regime", columns="Asset", values=col)
    return piv.reindex(index=regime_order, columns=ASSETS_TO_TEST)


def format_table_str(df: pd.DataFrame, title: str, suffix: str = "") -> str:
    lines = [f"\n--- {title} ---"]
    df_str = df.copy()
    for c in df_str.columns:
        if pd.api.types.is_numeric_dtype(df_str[c]):
            df_str[c] = df_str[c].apply(
                lambda v: "N/A"
                if pd.isna(v)
                else (f"{v:+.2f}{suffix}" if suffix == "%" and "MaxDD" not in title and "Vol" not in title else f"{v:.2f}{suffix}")
            )
    lines.append(df_str.to_string())
    return "\n".join(lines)


def save_markdown_report(
    out_path: str,
    meta_info: dict,
    reg_sum_5: pd.DataFrame,
    metrics_5: pd.DataFrame,
    reg_sum_4: pd.DataFrame,
    metrics_4: pd.DataFrame,
    playbook_df: pd.DataFrame,
) -> None:
    def df_to_md(df: pd.DataFrame, include_index: bool = False) -> str:
        d = df.reset_index() if include_index else df.copy()
        headers = [str(c) for c in d.columns]
        out = [
            "| " + " | ".join(headers) + " |",
            "| " + " | ".join(["---"] * len(headers)) + " |",
        ]
        for _, row in d.iterrows():
            vals = []
            for v in row:
                if pd.isna(v):
                    vals.append("N/A")
                elif isinstance(v, float):
                    vals.append(f"{v:.2f}")
                else:
                    vals.append(str(v))
            out.append("| " + " | ".join(vals) + " |")
        return "\n".join(out)

    p5_ret = pivot_matrix(metrics_5, "Ann_Ret_Geom", REGIME_ORDER_5)
    p5_dd = pivot_matrix(metrics_5, "Cond_MaxDD", REGIME_ORDER_5)
    p5_epdd = pivot_matrix(metrics_5, "Worst_Ep_DD", REGIME_ORDER_5)
    p5_sh = pivot_matrix(metrics_5, "Sharpe", REGIME_ORDER_5)
    p4_ret = pivot_matrix(metrics_4, "Ann_Ret_Geom", REGIME_ORDER_4)
    p4_dd = pivot_matrix(metrics_4, "Cond_MaxDD", REGIME_ORDER_4)

    md = [
        f"# Macro Quant Regime Historical Backtest Report ({SCRIPT_VERSION})",
        "",
        f"- **Test Window:** `{meta_info['start_date']}` ถึง `{meta_info['end_date']}` ({meta_info['trading_days']} วันทำการ / {meta_info['years']:.1f} ปี)",
        f"- **BTC-USD Coverage:** `{meta_info['btc_start']}` ถึง `{meta_info['end_date']}` ({meta_info['btc_days']} วันทำการ)",
        f"- **Anti-Look-Ahead Controls:** Publication Lag = `{meta_info['pub_lag']}` | Signal Execution = `T+1` | Confirmation Filter = `{meta_info['confirm_days']}D`",
        "- **Asset Returns:** Dividend-adjusted Total Return (`yfinance auto_adjust=True`) + Cash Return from FRED `DGS3MO`",
        "",
        "## 1. Regime Distribution (5-State with Transitional ±15)",
        df_to_md(reg_sum_5),
        "",
        "## 2. Annualized Geometric Return (%) by Regime (5-State)",
        df_to_md(p5_ret, include_index=True),
        "",
        "## 3. Conditional Max Drawdown (%) by Regime (5-State)",
        df_to_md(p5_dd, include_index=True),
        "",
        "## 4. Worst Single-Episode Drawdown (%) (Stays ≥ 5 Days)",
        df_to_md(p5_epdd, include_index=True),
        "",
        "## 5. Conditional Sharpe Ratio (Excess over 3M T-Bill) by Regime (5-State)",
        df_to_md(p5_sh, include_index=True),
        "",
        "## 6. Pure 4-Quadrant Comparison (No Transitional Filter)",
        df_to_md(reg_sum_4),
        "",
        "### 4-Quadrant Annualized Return (%)",
        df_to_md(p4_ret, include_index=True),
        "",
        "### 4-Quadrant Conditional Max Drawdown (%)",
        df_to_md(p4_dd, include_index=True),
        "",
        "## 7. Playbook Rotation Strategy vs Benchmarks (Full Period)",
        df_to_md(playbook_df),
        "",
    ]
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(md))


def plot_backtest_charts(
    out_png: str,
    spy_price: pd.Series,
    regime_5: pd.Series,
    metrics_5: pd.DataFrame,
    equity_df: pd.DataFrame,
    meta_info: dict,
) -> None:
    if not HAS_MPL:
        print("  [INFO] ไม่พบ matplotlib — ข้ามการสร้างไฟล์รูปกราฟ", flush=True)
        return

    plt.style.use("dark_background")
    fig, axes = plt.subplots(2, 2, figsize=(16, 10), facecolor="#020617")
    fig.suptitle(
        f"Macro Quant Regime Historical Backtest ({meta_info['start_date']} to {meta_info['end_date']} | Confirm: {meta_info['confirm_days']}D)",
        fontsize=14,
        fontweight="bold",
        color="#f8fafc",
        y=0.98,
    )

    ax1 = axes[0, 0]
    ax1.set_facecolor("#0f172a")
    common_idx = spy_price.index.intersection(regime_5.index)
    sp = spy_price.loc[common_idx]
    rg = regime_5.loc[common_idx]
    ax1.plot(sp.index, sp.values, color="#f8fafc", linewidth=1.3, label="SPY (Total Return)")
    ax1.set_yscale("log")

    grp_id = (rg != rg.shift(1)).cumsum()
    seen = set()
    for _, seg in rg.groupby(grp_id):
        reg_name = seg.iloc[0]
        lbl = reg_name if reg_name not in seen else None
        seen.add(reg_name)
        ax1.axvspan(seg.index[0], seg.index[-1], color=REGIME_COLORS.get(reg_name, "#64748b"), alpha=0.22, label=lbl)

    ax1.set_title("1. Historical Market Regimes Overlay on SPY (Log Scale)", fontsize=11, color="#e2e8f0")
    ax1.legend(loc="upper left", fontsize=7.5, ncol=2, framealpha=0.6)
    ax1.grid(True, alpha=0.18)
    ax1.xaxis.set_major_locator(mdates.YearLocator(2))
    ax1.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))

    ax2 = axes[0, 1]
    ax2.set_facecolor("#0f172a")
    piv_ret = pivot_matrix(metrics_5, "Ann_Ret_Geom", REGIME_ORDER_5)
    vals_r = piv_ret.values.astype(float)
    im2 = ax2.imshow(np.nan_to_num(vals_r, nan=0.0), cmap="RdYlGn", vmin=-30, vmax=35, aspect="auto")
    ax2.set_xticks(range(len(ASSETS_TO_TEST)))
    ax2.set_xticklabels(ASSETS_TO_TEST, fontsize=9)
    ax2.set_yticks(range(len(REGIME_ORDER_5)))
    ax2.set_yticklabels(REGIME_ORDER_5, fontsize=9)
    ax2.set_title("2. Conditional Annualized Return (%) by Regime", fontsize=11, color="#e2e8f0")
    for r_i in range(len(REGIME_ORDER_5)):
        for c_i in range(len(ASSETS_TO_TEST)):
            v = vals_r[r_i, c_i]
            txt = "N/A" if np.isnan(v) else f"{v:+.1f}%"
            ax2.text(c_i, r_i, txt, ha="center", va="center", fontsize=8.5, fontweight="bold",
                     color="#020617" if (not np.isnan(v) and -12 <= v <= 22) else "#ffffff")
    plt.colorbar(im2, ax=ax2, fraction=0.046, pad=0.04)

    ax3 = axes[1, 0]
    ax3.set_facecolor("#0f172a")
    piv_dd = pivot_matrix(metrics_5, "Cond_MaxDD", REGIME_ORDER_5)
    vals_d = piv_dd.values.astype(float)
    im3 = ax3.imshow(np.nan_to_num(vals_d, nan=0.0), cmap="RdYlGn", vmin=-65, vmax=0, aspect="auto")
    ax3.set_xticks(range(len(ASSETS_TO_TEST)))
    ax3.set_xticklabels(ASSETS_TO_TEST, fontsize=9)
    ax3.set_yticks(range(len(REGIME_ORDER_5)))
    ax3.set_yticklabels(REGIME_ORDER_5, fontsize=9)
    ax3.set_title("3. Conditional Max Drawdown (%) by Regime", fontsize=11, color="#e2e8f0")
    for r_i in range(len(REGIME_ORDER_5)):
        for c_i in range(len(ASSETS_TO_TEST)):
            v = vals_d[r_i, c_i]
            txt = "N/A" if np.isnan(v) else f"{v:.1f}%"
            ax3.text(c_i, r_i, txt, ha="center", va="center", fontsize=8.5, fontweight="bold",
                     color="#020617" if (not np.isnan(v) and v > -22) else "#ffffff")
    plt.colorbar(im3, ax=ax3, fraction=0.046, pad=0.04)

    ax4 = axes[1, 1]
    ax4.set_facecolor("#0f172a")
    styles = [
        ("Macro_Playbook", "Macro Playbook (T+1)", "#10b981", 2.0, "-"),
        ("SPY_BuyHold", "SPY Buy & Hold", "#38bdf8", 1.5, "-"),
        ("Portfolio_60_40", "60/40 (SPY/TLT)", "#f59e0b", 1.4, "--"),
        ("Equal_Weight", "Equal Weight (4 Assets)", "#a78bfa", 1.2, ":"),
    ]
    for col, lbl, clr, lw, ls in styles:
        ax4.plot(equity_df.index, equity_df[col], label=lbl, color=clr, linewidth=lw, linestyle=ls)
    ax4.set_yscale("log")
    ax4.set_title("4. Growth of $10,000 (Log Scale): Playbook vs Benchmarks", fontsize=11, color="#e2e8f0")
    ax4.legend(loc="upper left", fontsize=8.5, framealpha=0.6)
    ax4.grid(True, alpha=0.18)
    ax4.xaxis.set_major_locator(mdates.YearLocator(2))
    ax4.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))

    plt.tight_layout(rect=[0, 0, 1, 0.95])
    fig.savefig(out_png, dpi=150, facecolor="#020617")
    plt.close(fig)
    print(f"  [OK] บันทึกกราฟสรุป 4 พาเนลที่: {out_png}", flush=True)


def write_backtest_workflow() -> None:
    wf_dir = os.path.join(".github", "workflows")
    os.makedirs(wf_dir, exist_ok=True)
    wf_path = os.path.join(wf_dir, "run_backtest.yml")
    with open(wf_path, "w", encoding="utf-8") as f:
        f.write(GITHUB_BACKTEST_WORKFLOW_YAML)
    print(f"[DONE] สร้างไฟล์ GitHub Actions Workflow สำหรับ Backtest เรียบร้อยที่: {wf_path}", flush=True)


# =============================================================================
# 7. MAIN CLI ENTRYPOINT
# =============================================================================
def main() -> None:
    parser = argparse.ArgumentParser(description="Macro Quant Regime Historical Backtest (10-15 Years Real Data)")
    parser.add_argument("--years", type=int, default=15, help="จำนวนปีย้อนหลังที่ต้องการ Backtest (default: 15)")
    parser.add_argument("--start", type=str, default=None, help="ระบุวันเริ่มเอง เช่น 2011-01-01 (ทับ --years)")
    parser.add_argument("--end", type=str, default=None, help="ระบุวันสิ้นสุดเอง เช่น 2026-12-31 (default: วันนี้)")
    parser.add_argument("--confirm-days", type=int, default=1, help="จำนวนวันทำการต่อเนื่องก่อนเปลี่ยน Regime (default: 1, แนะนำ 5)")
    parser.add_argument("--tc-bps", type=float, default=10.0, help="ต้นทุนการซื้อขายฝั่งละ bps สำหรับพอร์ต Playbook (default: 10.0)")
    parser.add_argument("--fred-api-key", type=str, default=os.environ.get("FRED_API_KEY", ""), help="Free FRED API Key สำหรับแก้ปัญหา FRED CSV Timeout")
    parser.add_argument("--no-lag", action="store_true", help="ปิด Publication Lag (ใช้เฉพาะเปรียบเทียบ Look-Ahead Bias)")
    parser.add_argument("--out-dir", type=str, default="backtest_output", help="โฟลเดอร์เก็บผลลัพธ์ CSV/Markdown/PNG")
    parser.add_argument("--write-workflow", action="store_true", help="สร้างไฟล์ .github/workflows/run_backtest.yml สำหรับรัน Backtest ฟรีบน GitHub Actions")
    args = parser.parse_args()

    if args.write_workflow:
        write_backtest_workflow()
        return

    now_utc = datetime.now(timezone.utc)
    end_dt = datetime.strptime(args.end, "%Y-%m-%d") if args.end else now_utc.replace(tzinfo=None)
    start_dt = datetime.strptime(args.start, "%Y-%m-%d") if args.start else (end_dt - timedelta(days=int(args.years * 365.25)))
    fetch_start_dt = start_dt - timedelta(days=365 * 4 + 90)

    fetch_start_str = fetch_start_dt.strftime("%Y-%m-%d")
    start_str = start_dt.strftime("%Y-%m-%d")
    end_str = end_dt.strftime("%Y-%m-%d")
    use_pub_lag = not args.no_lag
    api_key = args.fred_api_key.strip() or None

    regime_df, asset_returns, cash_daily_ret = build_historical_dataset(
        fetch_start=fetch_start_str,
        end_date=end_str,
        use_pub_lag=use_pub_lag,
        confirm_days=max(1, args.confirm_days),
        fred_api_key=api_key,
    )

    sig_5_exec = regime_df["regime_5state"].shift(1).loc[start_str:end_str].dropna()
    sig_4_exec = regime_df["regime_4quad"].shift(1).loc[start_str:end_str].dropna()
    rets_win = asset_returns.loc[sig_5_exec.index]
    cash_win = cash_daily_ret.loc[sig_5_exec.index]
    spy_eq = (1.0 + rets_win["SPY"].fillna(0.0)).cumprod() * 100.0

    reg_sum_5, metrics_5 = analyze_conditional_performance(sig_5_exec, rets_win, cash_win, REGIME_ORDER_5)
    reg_sum_4, metrics_4 = analyze_conditional_performance(sig_4_exec, rets_win, cash_win, REGIME_ORDER_4)
    playbook_df, equity_df = run_playbook_backtest(sig_5_exec, rets_win, cash_win, tc_bps=args.tc_bps)

    btc_valid = rets_win["BTC-USD"].dropna()
    meta_info = {
        "version": SCRIPT_VERSION,
        "start_date": sig_5_exec.index[0].strftime("%Y-%m-%d"),
        "end_date": sig_5_exec.index[-1].strftime("%Y-%m-%d"),
        "trading_days": int(len(sig_5_exec)),
        "years": len(sig_5_exec) / 252.0,
        "btc_start": btc_valid.index[0].strftime("%Y-%m-%d") if not btc_valid.empty else "N/A",
        "btc_days": int(len(btc_valid)),
        "pub_lag": "ON (Point-in-Time Approx)" if use_pub_lag else "OFF (Warning: Look-Ahead Risk)",
        "confirm_days": max(1, args.confirm_days),
        "tc_bps": args.tc_bps,
        "fred_source": "Official FRED API" if api_key else "FRED Public CSV / curl",
    }

    print("\n" + "=" * 86)
    print(f"MACRO QUANT REGIME HISTORICAL BACKTEST ({meta_info['start_date']} -> {meta_info['end_date']})")
    print(f"Trading Days: {meta_info['trading_days']} ({meta_info['years']:.1f}Y) | BTC-USD: {meta_info['btc_start']} ({meta_info['btc_days']}D)")
    print(f"Publication Lag: {meta_info['pub_lag']} | Execution: T+1 | Confirm: {meta_info['confirm_days']}D")
    print("=" * 86)

    print("\n[1] REGIME DISTRIBUTION (5-STATE V3.2.2 WITH TRANSITIONAL ±15)")
    print(reg_sum_5.to_string(index=False))

    print(format_table_str(pivot_matrix(metrics_5, "Ann_Ret_Geom", REGIME_ORDER_5), "2. Annualized Geometric Return (%) by Regime (5-State)", "%"))
    print(format_table_str(pivot_matrix(metrics_5, "Cond_MaxDD", REGIME_ORDER_5), "3. Conditional Max Drawdown (%) by Regime (5-State)", "%"))
    print(format_table_str(pivot_matrix(metrics_5, "Worst_Ep_DD", REGIME_ORDER_5), "4. Worst Single-Episode Drawdown (%) (Stays >= 5D)", "%"))
    print(format_table_str(pivot_matrix(metrics_5, "Sharpe", REGIME_ORDER_5), "5. Conditional Sharpe Ratio (vs 3M T-Bill) by Regime (5-State)", ""))
    print(format_table_str(pivot_matrix(metrics_5, "Hit_Rate", REGIME_ORDER_5), "6. Daily Win Rate / Hit Rate (%) by Regime (5-State)", "%"))

    print("\n[7] PURE 4-QUADRANT COMPARISON (NO TRANSITIONAL ZONE)")
    print(reg_sum_4.to_string(index=False))
    print(format_table_str(pivot_matrix(metrics_4, "Ann_Ret_Geom", REGIME_ORDER_4), "4-Quad Annualized Geometric Return (%)", "%"))
    print(format_table_str(pivot_matrix(metrics_4, "Cond_MaxDD", REGIME_ORDER_4), "4-Quad Conditional Max Drawdown (%)", "%"))

    print("\n[8] PLAYBOOK ROTATION STRATEGY VS BENCHMARKS (FULL PERIOD)")
    print(playbook_df.to_string(index=False))

    os.makedirs(args.out_dir, exist_ok=True)
    metrics_5.to_csv(os.path.join(args.out_dir, "backtest_metrics_5state.csv"), index=False)
    metrics_4.to_csv(os.path.join(args.out_dir, "backtest_metrics_4quad.csv"), index=False)
    playbook_df.to_csv(os.path.join(args.out_dir, "backtest_playbook_summary.csv"), index=False)

    daily_log = pd.concat([
        regime_df.loc[sig_5_exec.index, ["growth_ema20", "inflation_ema20", "liquidity_ema20", "regime_5state", "regime_4quad"]],
        sig_5_exec.rename("exec_regime_5state"),
        rets_win.add_prefix("ret_"),
    ], axis=1)
    daily_log.to_csv(os.path.join(args.out_dir, "backtest_daily_log.csv"))

    md_path = os.path.join(args.out_dir, "backtest_summary.md")
    save_markdown_report(md_path, meta_info, reg_sum_5, metrics_5, reg_sum_4, metrics_4, playbook_df)

    png_path = os.path.join(args.out_dir, "backtest_charts.png")
    plot_backtest_charts(png_path, spy_eq, sig_5_exec, metrics_5, equity_df, meta_info)

    with open(os.path.join(args.out_dir, "backtest_meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta_info, f, ensure_ascii=False, indent=2)

    print(f"\n[DONE] บันทึกผลลัพธ์ทั้งหมดเรียบร้อยในโฟลเดอร์: ./{args.out_dir}/", flush=True)


if __name__ == "__main__":
    main()