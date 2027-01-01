#!/usr/bin/env python3
"""
NSE Positive Gap-Up + 9/15 EMA Cross & Pullback Scanner (v3)
Upgrades vs v2 (based on live 2026 Nifty 500 backtest findings):
  1. InitRisk% filter & badge (default MAX_INIT_RISK_PCT=8.0%): measures (CMP - SwingLow) / CMP.
     Prevents taking stretched 17%-32% SL gap-ups (AVANTIFEED/WELCORP/KALYANKJIL).
  2. Climax volume warning (default CLIMAX_VOL_RATIO=7.0x): tracks gap_vol_ratio in watchlist.json
     (auto-backfills older entries) and flags 7x+ single-day news climax spikes.
  3. Setup Grading (Grade A = Risk<=8% & GapVolX<7x | B = one warning | C = both warnings)
     + clean sorting (Grade A first, then [N500], then tightest risk).
  4. Illustrative position-sizing helper (PORTFOLIO_CAPITAL=₹1L, MAX_SLOTS=10, RISK_PCT=1%)
     showing estimated Qty per signal (0 if share price > slot budget).
  5. Optional STRICT_SKIP_HIGH_RISK=true to hide >MAX_INIT_RISK_PCT alerts completely
     (default false so nothing is hidden from view).

All v2 features preserved:
  - Strict today-only candle check, ₹20 / ₹50L liquidity filter, 3-pass retry + failed_symbols.csv,
    Google News RSS with RISK vs CATALYST tags + BSE/SEO noise cleanup, Telegram optional + REPORT.md.
"""

from __future__ import annotations

import csv
import html
import io
import json
import os
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import pandas as pd
import requests
import yfinance as yf

# ------------------------- CONFIG (override via env) -------------------------
SCAN_MODE = os.getenv("SCAN_MODE", "ALL_NSE").strip().upper()              # ALL_NSE or NIFTY500
GAP_PCT = float(os.getenv("GAP_PCT", "5.0"))                               # % open & % close threshold
EMA_TOLERANCE_PCT = float(os.getenv("EMA_TOLERANCE_PCT", "1.5"))
MAX_TRACK_DAYS = int(os.getenv("MAX_TRACK_DAYS", "25"))                    # Trading days to keep tracking a gap-up
ENABLE_N500_EMA_CROSS = os.getenv("ENABLE_N500_EMA_CROSS", "true").strip().lower() == "true"
MIN_PRICE = float(os.getenv("MIN_PRICE", "20.0"))                          # ₹ min close for new signals (0 = off)
MIN_AVG_TURNOVER_LAKHS = float(os.getenv("MIN_AVG_TURNOVER_LAKHS", "50.0")) # ₹ Lakhs 20d avg traded value (0 = off)

# v3 risk & climax guards (from 2026 backtest)
MAX_INIT_RISK_PCT = float(os.getenv("MAX_INIT_RISK_PCT", "8.0"))           # % max SL distance for Grade A
CLIMAX_VOL_RATIO = float(os.getenv("CLIMAX_VOL_RATIO", "7.0"))             # Gap-day VolX warning threshold
STRICT_SKIP_HIGH_RISK = os.getenv("STRICT_SKIP_HIGH_RISK", "false").strip().lower() == "true"
PORTFOLIO_CAPITAL = float(os.getenv("PORTFOLIO_CAPITAL", "100000.0"))      # ₹ sizing reference
MAX_SLOTS = int(os.getenv("MAX_SLOTS", "10"))                              # max concurrent positions
RISK_PER_TRADE_PCT = float(os.getenv("RISK_PER_TRADE_PCT", "1.0"))         # % equity max risk per trade

MAX_NEWS_LOOKUPS = int(os.getenv("MAX_NEWS_LOOKUPS", "25"))
NEWS_DAYS = int(os.getenv("NEWS_DAYS", "7"))
DRY_RUN = os.getenv("DRY_RUN", "false").strip().lower() == "true"

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

BASE_DIR = Path(__file__).resolve().parent
WATCHLIST_PATH = BASE_DIR / "watchlist.json"
REPORT_PATH = BASE_DIR / "REPORT.md"
FAILED_CSV_PATH = BASE_DIR / "failed_symbols.csv"
LOCAL_N500_CSV = BASE_DIR / "ind_nifty500list.csv"
LOCAL_EQUITY_CSV = BASE_DIR / "EQUITY_L.csv"

IST = timezone(timedelta(hours=5, minutes=30))

NSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/csv,text/plain,*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/",
}

RISK_KEYWORDS = re.compile(
    r"\b(?:"
    r"results?|earnings|q[1-4]|h[12]|fy\d{2}|board\s+meeting|trading\s+window|"
    r"dividend|bonus|split|ofs|qip|rights\s+issue|delisting|insolvency|"
    r"sebi|penalty|penalties|show[- ]?cause|tax\s+demand|demand\s+notice|"
    r"gst\s+order|sebi\s+order|court\s+order|nclt\s+order|penalty\s+order|"
    r"demand\s+order|adjudication\s+order|income\s+tax|ed\s+raid|raids?|"
    r"fraud|default|downgrade[ds]?|pledge|net\s+loss|loss\s+widens|auditor\s+resign\w*|"
    r"nclt|notice|fine[ds]?"
    r")\b",
    re.IGNORECASE,
)

CATALYST_KEYWORDS = re.compile(
    r"\b(?:"
    r"(?:wins?|won|bags?|bagged|secures?|secured|receives?|received|lands?)\b.{0,45}\b(?:order|orders|contract|contracts|project|projects|deal|mandate|loa|loi)|"
    r"order\s+win|order\s+worth|work\s+order|record\s+(?:revenue|profit|turnover|high)|"
    r"beats?\s+estimates?|upgrade[ds]?|all[- ]?time\s+high"
    r")\b",
    re.IGNORECASE,
)

NOISE_TITLE_RE = re.compile(
    r"\bmarket\s+cap\s*[–—-]\s*(?:nse|bse):|"
    r"share\s+price\s+today,\s*live\s+chart\s+and\s+news|"
    r"\)\s*[–—-]\s*stock\s+analysis$|"
    r"stock\s+price,\s*quote,\s*history\s*&\s*news",
    re.IGNORECASE,
)

GENERIC_PREFIXES = {
    "tata", "bajaj", "adani", "birla", "jubilant", "hdfc", "icici", "kotak",
    "sbi", "axis", "mahindra", "hind", "hindustan", "indian", "india", "bharat",
    "national", "gujarat", "maharashtra", "karnataka", "punjab", "canara",
    "shree", "shri", "jai", "supreme", "advanced", "premier", "global",
    "century", "orient", "metro", "united", "general", "standard", "sterling",
    "royal", "golden", "silver", "diamond", "crown", "star", "super", "apex",
    "sigma", "alpha", "delta", "titan", "max", "sun", "hero", "godrej",
    "larsen", "tvs", "muthoot", "manappuram", "bank", "new", "first", "prime",
    "pacific", "atlantic", "universal", "associated", "modern", "dynamic",
    "eastern", "western", "northern", "southern", "central", "union", "state",
}

LEGAL_SUFFIX_RE = re.compile(
    r"\b(limited|ltd\.?|private|pvt\.?|company|co\.?|corporation|corp\.?|\(india\)|india)\b",
    re.IGNORECASE,
)

EMERGENCY_FALLBACK = [
    "RELIANCE", "TCS", "HDFCBANK", "ICICIBANK", "INFY", "ITC", "SBIN",
    "LT", "HAL", "EICHERMOT", "POLYCAB", "DIVISLAB", "JUBLINGREA", "BELRISE",
]


# ------------------------- HELPERS -------------------------
def _calc_sizing(cmp: float, sl: float) -> tuple[float, int]:
    """
    Returns (init_risk_pct, est_qty) using PORTFOLIO_CAPITAL / MAX_SLOTS and RISK_PER_TRADE_PCT cap.
    """
    if cmp <= 0:
        return 0.0, 0
    risk_per_share = max(cmp - sl, 0.0)
    init_risk_pct = round((risk_per_share / cmp) * 100.0, 2)
    slot_inr = PORTFOLIO_CAPITAL / max(MAX_SLOTS, 1)
    risk_inr = PORTFOLIO_CAPITAL * (RISK_PER_TRADE_PCT / 100.0)
    if risk_per_share > 0:
        alloc_inr = min(slot_inr, (risk_inr / risk_per_share) * cmp)
    else:
        alloc_inr = slot_inr
    est_qty = int(alloc_inr // cmp)
    return init_risk_pct, est_qty


def _grade_setup(init_risk_pct: float, gap_vol_ratio: float | None) -> tuple[str, str]:
    high_risk = init_risk_pct > MAX_INIT_RISK_PCT
    is_climax = (gap_vol_ratio is not None) and (gap_vol_ratio >= CLIMAX_VOL_RATIO)
    flags: list[str] = []
    if high_risk:
        flags.append(f"WIDE_SL>{MAX_INIT_RISK_PCT:.0f}%")
    if is_climax:
        flags.append(f"CLIMAX≥{CLIMAX_VOL_RATIO:.0f}x")
    if not flags:
        return "A", "CLEAN"
    if len(flags) == 1:
        return "B", flags[0]
    return "C", "+".join(flags)


# ------------------------- UNIVERSE FETCHING -------------------------
def _nse_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(NSE_HEADERS)
    try:
        s.get("https://www.nseindia.com", timeout=10)
    except requests.RequestException:
        pass
    return s


def _parse_symbol_csv(raw_bytes: bytes, eq_only: bool = False) -> tuple[list[str], dict[str, str]]:
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    df = pd.read_csv(io.StringIO(text))
    df.columns = [c.strip().upper() for c in df.columns]

    sym_col = "SYMBOL" if "SYMBOL" in df.columns else None
    if not sym_col:
        return [], {}

    name_col = next((c for c in ("NAME OF COMPANY", "COMPANY NAME") if c in df.columns), None)
    series_col = "SERIES" if "SERIES" in df.columns else None

    if eq_only and series_col:
        df = df[df[series_col].astype(str).str.strip().str.upper() == "EQ"]

    symbols: list[str] = []
    names: dict[str, str] = {}
    for _, row in df.iterrows():
        sym = str(row[sym_col]).strip().upper()
        if not sym or sym == "NAN":
            continue
        symbols.append(sym)
        if name_col:
            cname = str(row[name_col]).strip()
            if cname and cname.upper() != "NAN":
                names[sym] = cname
    return sorted(set(symbols)), names


def load_universe(watchlist: dict[str, Any]) -> tuple[list[str], set[str], dict[str, str], str, list[str]]:
    warnings: list[str] = []
    names: dict[str, str] = {}
    session = _nse_session()

    n500_syms: list[str] = []
    for url in (
        "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv",
        "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv",
    ):
        try:
            r = session.get(url, timeout=15)
            if r.status_code == 200 and "Symbol" in r.text[:300]:
                syms, n_map = _parse_symbol_csv(r.content, eq_only=False)
                if len(syms) >= 400:
                    n500_syms = syms
                    names.update(n_map)
                    break
        except requests.RequestException:
            continue

    if not n500_syms and LOCAL_N500_CSV.exists():
        syms, n_map = _parse_symbol_csv(LOCAL_N500_CSV.read_bytes(), eq_only=False)
        if syms:
            n500_syms = syms
            names.update(n_map)
            warnings.append("Live Nifty 500 CSV download failed; used local ind_nifty500list.csv.")

    n500_set = set(n500_syms)
    universe_syms: list[str] = []
    source_label = ""

    if SCAN_MODE == "ALL_NSE":
        for url in (
            "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv",
            "https://archives.nseindia.com/content/equities/EQUITY_L.csv",
        ):
            try:
                r = session.get(url, timeout=20)
                if r.status_code == 200 and "SYMBOL" in r.text[:300].upper():
                    syms, e_map = _parse_symbol_csv(r.content, eq_only=True)
                    if len(syms) >= 1000:
                        universe_syms = syms
                        names.update(e_map)
                        source_label = f"ALL_NSE_EQ ({len(syms)})"
                        break
            except requests.RequestException:
                continue

        if not universe_syms and LOCAL_EQUITY_CSV.exists():
            syms, e_map = _parse_symbol_csv(LOCAL_EQUITY_CSV.read_bytes(), eq_only=True)
            if syms:
                universe_syms = syms
                names.update(e_map)
                source_label = f"LOCAL_EQUITY_L ({len(syms)})"
                warnings.append("Live EQUITY_L.csv blocked/failed; used local EQUITY_L.csv.")

        if not universe_syms and n500_syms:
            universe_syms = n500_syms
            source_label = f"NIFTY500_FALLBACK ({len(n500_syms)})"
            warnings.append(
                "⚠️ Live ALL_NSE EQUITY_L.csv fetch failed. Fell back to Nifty 500! "
                "Keep EQUITY_L.csv in repo for full 2,400+ scan."
            )
    else:
        if n500_syms:
            universe_syms = n500_syms
            source_label = f"NIFTY500 ({len(n500_syms)})"

    if not universe_syms:
        universe_syms = list(EMERGENCY_FALLBACK)
        source_label = f"EMERGENCY_FALLBACK ({len(universe_syms)})"
        warnings.append("🚨 Both EQUITY_L.csv and Nifty 500 failed! Used minimal fallback list.")

    tracked = set(watchlist.get("stocks", {}).keys())
    missing_from_univ = tracked - set(universe_syms)
    if missing_from_univ:
        universe_syms = sorted(set(universe_syms) | missing_from_univ)
        warnings.append(f"Force-included {len(missing_from_univ)} watchlist symbols outside current list.")

    return sorted(set(universe_syms)), n500_set, names, source_label, warnings


# ------------------------- WATCHLIST STATE -------------------------
def load_watchlist() -> dict[str, Any]:
    if WATCHLIST_PATH.exists():
        try:
            data = json.loads(WATCHLIST_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("stocks"), dict):
                return data
        except (json.JSONDecodeError, OSError):
            pass
    return {"updated_at": "", "last_scan_date": "", "stocks": {}}


def save_watchlist(wl: dict[str, Any]) -> None:
    wl["updated_at"] = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")
    WATCHLIST_PATH.write_text(json.dumps(wl, indent=2, sort_keys=True), encoding="utf-8")


# ------------------------- YFINANCE SAFE FETCHING -------------------------
def normalize_ohlcv(df: pd.DataFrame | None) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    out = df.copy()
    if isinstance(out.columns, pd.MultiIndex):
        out.columns = [c[0] if c[0] in ("Open", "High", "Low", "Close", "Volume") else c[-1] for c in out.columns]
    needed = ["Open", "High", "Low", "Close", "Volume"]
    if not all(c in out.columns for c in needed):
        return pd.DataFrame()
    out = out[needed].dropna(subset=["Open", "High", "Low", "Close"]).copy()
    if out.empty:
        return pd.DataFrame()
    idx = pd.to_datetime(out.index)
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_localize(None)
    out.index = idx.normalize()
    out = out[~out.index.duplicated(keep="last")].sort_index()
    out = out[(out["Open"] > 0) & (out["Close"] > 0) & (out["High"] > 0) & (out["Low"] > 0)]
    return out


def extract_ticker_df(raw: pd.DataFrame | None, ticker: str) -> pd.DataFrame:
    if raw is None or raw.empty:
        return pd.DataFrame()
    if isinstance(raw.columns, pd.MultiIndex):
        lvl0 = set(raw.columns.get_level_values(0))
        lvl1 = set(raw.columns.get_level_values(1))
        if ticker in lvl0:
            sub = raw[ticker]
        elif ticker in lvl1:
            sub = raw.xs(ticker, axis=1, level=1)
        elif len(lvl0) == 1 and "Close" in lvl1:
            sub = raw.droplevel(0, axis=1)
        elif len(lvl1) == 1 and "Close" in lvl0:
            sub = raw.droplevel(1, axis=1)
        else:
            return pd.DataFrame()
        return normalize_ohlcv(sub)
    return normalize_ohlcv(raw)


def _download_chunks(symbols: list[str], chunk_size: int, sleep_sec: float) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
    ok: dict[str, pd.DataFrame] = {}
    failed: dict[str, str] = {}
    for i in range(0, len(symbols), chunk_size):
        batch = symbols[i : i + chunk_size]
        tickers = [f"{s}.NS" for s in batch]
        try:
            raw = yf.download(
                tickers=tickers if len(tickers) > 1 else tickers[0],
                period="1y",
                interval="1d",
                group_by="ticker",
                auto_adjust=True,
                multi_level_index=True,
                threads=True,
                progress=False,
                timeout=25,
            )
            for sym, tkr in zip(batch, tickers):
                df = extract_ticker_df(raw, tkr)
                if df.empty or len(df) < 2:
                    failed[sym] = "empty_or_short_history"
                else:
                    ok[sym] = df
        except Exception as exc:
            err = f"batch_error:{type(exc).__name__}"
            for sym in batch:
                failed[sym] = err
        if i + chunk_size < len(symbols):
            time.sleep(sleep_sec)
    return ok, failed


def download_all_with_retries(symbols: list[str]) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
    all_data: dict[str, pd.DataFrame] = {}

    ok1, fail1 = _download_chunks(symbols, chunk_size=50, sleep_sec=0.8)
    all_data.update(ok1)

    remaining = sorted(fail1.keys())
    if remaining:
        ok2, fail2 = _download_chunks(remaining, chunk_size=10, sleep_sec=1.2)
        all_data.update(ok2)
        remaining = sorted(fail2.keys())
    else:
        fail2 = {}

    final_failed: dict[str, str] = {}
    for sym in remaining:
        try:
            hist = yf.Ticker(f"{sym}.NS").history(period="1y", interval="1d", auto_adjust=True, timeout=15)
            df = normalize_ohlcv(hist)
            if df.empty or len(df) < 2:
                final_failed[sym] = fail2.get(sym, "empty_after_retry")
            else:
                all_data[sym] = df
        except Exception as exc:
            final_failed[sym] = f"single_error:{type(exc).__name__}"
        time.sleep(0.15)

    return all_data, final_failed


# ------------------------- INDICATOR & SIGNAL ENGINE -------------------------
def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    d["Prev_Close"] = d["Close"].shift(1)
    d["Open_Gap_Pct"] = ((d["Open"] - d["Prev_Close"]) / d["Prev_Close"]) * 100.0
    d["Day_Gain_Pct"] = ((d["Close"] - d["Prev_Close"]) / d["Prev_Close"]) * 100.0
    d["EMA_9"] = d["Close"].ewm(span=9, adjust=False).mean()
    d["EMA_15"] = d["Close"].ewm(span=15, adjust=False).mean()
    d["EMA_20"] = d["Close"].ewm(span=20, adjust=False).mean()
    d["EMA_50"] = d["Close"].ewm(span=50, adjust=False).mean()
    d["EMA_200"] = d["Close"].ewm(span=200, adjust=False).mean()
    d["Vol_Avg20"] = d["Volume"].rolling(20, min_periods=5).mean()
    d["Vol_Ratio"] = d["Volume"] / d["Vol_Avg20"].replace(0, float("nan"))
    d["Turnover_20d"] = (d["Close"] * d["Volume"]).rolling(20, min_periods=1).mean()
    return d


def _safe_round(val: Any, ndigits: int = 2) -> float | None:
    if val is None or pd.isna(val):
        return None
    return round(float(val), ndigits)


def _candle_close_pos(row: pd.Series) -> float:
    rng = float(row["High"] - row["Low"])
    if rng <= 1e-9:
        return 0.5
    return float((row["Close"] - row["Low"]) / rng)


def analyze_universe(
    data_map: dict[str, pd.DataFrame],
    nifty500_set: set[str],
    company_names: dict[str, str],
    watchlist: dict[str, Any],
    latest_market_date: pd.Timestamp,
) -> tuple[dict[str, list[dict[str, Any]]], list[str], int, int]:
    """
    Returns (alerts, stale_symbols, filtered_illiquid_count, skipped_high_risk_count).
    """
    alerts: dict[str, list[dict[str, Any]]] = {
        "fresh_gap_up": [],
        "ema_bounce": [],
        "ema_touch": [],
        "ema_exit": [],
        "gap_broken": [],
        "expired": [],
        "n500_ema_cross": [],
    }
    stale_symbols: list[str] = []
    filtered_illiquid = 0
    skipped_high_risk = 0
    stocks_state: dict[str, Any] = watchlist.setdefault("stocks", {})
    min_turnover_inr = MIN_AVG_TURNOVER_LAKHS * 100_000.0
    is_initial_seed = len(stocks_state) == 0

    for sym, raw_df in sorted(data_map.items()):
        df = compute_indicators(raw_df)
        last_dt = df.index[-1]

        if last_dt < latest_market_date:
            stale_symbols.append(f"{sym} ({last_dt.strftime('%Y-%m-%d')})")
            continue

        curr = df.iloc[-1]
        prev = df.iloc[-2]
        dt_str = last_dt.strftime("%Y-%m-%d")
        is_n500 = sym in nifty500_set
        cname = company_names.get(sym, sym)

        cmp = float(curr["Close"])
        open_p = float(curr["Open"])
        low_p = float(curr["Low"])
        high_p = float(curr["High"])
        avg_turnover = 0.0 if pd.isna(curr["Turnover_20d"]) else float(curr["Turnover_20d"])
        passes_liquidity = (cmp >= MIN_PRICE) and (avg_turnover >= min_turnover_inr)

        if not passes_liquidity:
            filtered_illiquid += 1
            if sym not in stocks_state:
                continue

        ema9 = float(curr["EMA_9"]) if len(df) >= 9 else None
        ema15 = float(curr["EMA_15"]) if len(df) >= 15 else None
        ema20 = float(curr["EMA_20"]) if len(df) >= 20 else None
        ema50 = float(curr["EMA_50"]) if len(df) >= 50 else None
        ema200 = float(curr["EMA_200"]) if len(df) >= 200 else None
        prev_ema9 = float(prev["EMA_9"]) if len(df) >= 10 else None
        prev_ema15 = float(prev["EMA_15"]) if len(df) >= 16 else None
        vol_ratio = _safe_round(curr["Vol_Ratio"], 2)
        open_gap_pct = float(curr["Open_Gap_Pct"])
        day_gain_pct = float(curr["Day_Gain_Pct"])
        close_pos = _candle_close_pos(curr)

        # ---- Seed watchlist on very first run ----
        if is_initial_seed and passes_liquidity and len(df) >= 3:
            lookback = df.iloc[-min(11, len(df)) : -1]
            gdays = lookback[(lookback["Open_Gap_Pct"] >= GAP_PCT) & (lookback["Day_Gain_Pct"] >= GAP_PCT)]
            if not gdays.empty:
                g = gdays.iloc[-1]
                g_dt = gdays.index[-1]
                post_g = df.loc[g_dt:]
                if float(curr["Close"]) >= float(g["Low"]) * 0.98:
                    stocks_state[sym] = {
                        "gap_date": g_dt.strftime("%Y-%m-%d"),
                        "gap_open_pct": round(float(g["Open_Gap_Pct"]), 2),
                        "gap_close_pct": round(float(g["Day_Gain_Pct"]), 2),
                        "gap_low": round(float(g["Low"]), 2),
                        "gap_high": round(float(g["High"]), 2),
                        "gap_vol_ratio": _safe_round(g["Vol_Ratio"], 2),
                        "swing_low": round(float(post_g["Low"].min()), 2),
                        "status": "WATCH_PULLBACK",
                        "days_tracked": int(len(post_g) - 1),
                        "last_alert": {},
                    }

        # ---- 1. FRESH GAP-UP (Rule 1 — liquid stocks only) ----
        if passes_liquidity and open_gap_pct >= GAP_PCT and day_gain_pct >= GAP_PCT:
            prev_entry = stocks_state.get(sym, {})
            last_alert = prev_entry.get("last_alert", {})
            already_alerted = last_alert.get("fresh_gap_up") == dt_str

            stocks_state[sym] = {
                "gap_date": dt_str,
                "gap_open_pct": round(open_gap_pct, 2),
                "gap_close_pct": round(day_gain_pct, 2),
                "gap_low": round(low_p, 2),
                "gap_high": round(high_p, 2),
                "gap_vol_ratio": vol_ratio,
                "swing_low": round(low_p, 2),
                "status": "WATCH_PULLBACK",
                "days_tracked": 0,
                "last_alert": {**last_alert, "fresh_gap_up": dt_str},
            }
            if not already_alerted:
                gap_risk_pct = round(((cmp - low_p) / cmp) * 100.0, 2)
                is_climax = (vol_ratio is not None) and (vol_ratio >= CLIMAX_VOL_RATIO)
                flag_parts = []
                if is_climax:
                    flag_parts.append(f"CLIMAX≥{CLIMAX_VOL_RATIO:.0f}x")
                if gap_risk_pct > MAX_INIT_RISK_PCT:
                    flag_parts.append(f"WIDE_BAR>{MAX_INIT_RISK_PCT:.0f}%")
                alerts["fresh_gap_up"].append({
                    "symbol": sym,
                    "company": cname,
                    "n500": is_n500,
                    "date": dt_str,
                    "cmp": round(cmp, 2),
                    "open_gap_pct": round(open_gap_pct, 2),
                    "day_gain_pct": round(day_gain_pct, 2),
                    "gap_low": round(low_p, 2),
                    "gap_risk_pct": gap_risk_pct,
                    "vol_ratio": vol_ratio,
                    "is_climax": is_climax,
                    "flag": "+".join(flag_parts) if flag_parts else "CLEAN",
                    "turnover_cr": round(avg_turnover / 1e7, 2),
                    "ema9": _safe_round(ema9),
                    "ema15": _safe_round(ema15),
                    "ema20": _safe_round(ema20),
                    "ema50": _safe_round(ema50),
                    "ema200": _safe_round(ema200),
                })
            continue

        # ---- 2 & 3. TRACKED GAP-UP STOCKS ----
        if sym in stocks_state:
            st = stocks_state[sym]
            g_date = pd.Timestamp(st["gap_date"])
            if g_date in df.index:
                post = df.loc[g_date:]
                days_tracked = int(len(post) - 1)
                swing_low = float(post["Low"].min())
                # Auto-backfill gap_vol_ratio for older v1/v2 watchlist entries
                if st.get("gap_vol_ratio") is None:
                    st["gap_vol_ratio"] = _safe_round(df.loc[g_date, "Vol_Ratio"], 2)
            else:
                days_tracked = int(st.get("days_tracked", 0)) + 1
                swing_low = min(float(st.get("swing_low", low_p)), low_p)

            gap_vol_ratio = st.get("gap_vol_ratio")
            st["days_tracked"] = days_tracked
            st["swing_low"] = round(swing_low, 2)
            gap_low = float(st["gap_low"])
            last_alert = st.setdefault("last_alert", {})

            if days_tracked > MAX_TRACK_DAYS:
                alerts["expired"].append({
                    "symbol": sym,
                    "n500": is_n500,
                    "gap_date": st["gap_date"],
                    "days_tracked": days_tracked,
                    "cmp": round(cmp, 2),
                })
                del stocks_state[sym]
                continue

            if cmp < gap_low * 0.98:
                alerts["gap_broken"].append({
                    "symbol": sym,
                    "company": cname,
                    "n500": is_n500,
                    "date": dt_str,
                    "gap_date": st["gap_date"],
                    "gap_low": round(gap_low, 2),
                    "cmp": round(cmp, 2),
                    "day_gain_pct": round(day_gain_pct, 2),
                })
                del stocks_state[sym]
                continue

            # Rule 4: Daily Close crosses BELOW 9 EMA -> Exit / Trail SL
            crossed_below_9 = False
            if ema9 is not None and prev_ema9 is not None:
                crossed_below_9 = (float(prev["Close"]) >= prev_ema9) and (cmp < ema9)
                if crossed_below_9 and last_alert.get("ema_exit") != dt_str:
                    last_alert["ema_exit"] = dt_str
                    alerts["ema_exit"].append({
                        "symbol": sym,
                        "company": cname,
                        "n500": is_n500,
                        "date": dt_str,
                        "gap_date": st["gap_date"],
                        "cmp": round(cmp, 2),
                        "ema9": round(ema9, 2),
                        "ema15": _safe_round(ema15),
                        "trail_sl": round(low_p, 2),
                        "day_gain_pct": round(day_gain_pct, 2),
                    })

            # Rules 2 & 3: Pullback touch OR Cross-UP
            if passes_liquidity and (not crossed_below_9) and ema9 is not None and ema15 is not None and days_tracked >= 1:
                tol = EMA_TOLERANCE_PCT / 100.0
                touch_9 = (low_p <= ema9 * (1 + tol)) and (cmp >= ema9 * (1 - tol))
                touch_15 = (low_p <= ema15 * (1 + tol)) and (cmp >= ema15 * (1 - tol))
                cross_up_9 = prev_ema9 is not None and (float(prev["Close"]) <= prev_ema9) and (cmp > ema9)
                cross_up_15 = prev_ema15 is not None and (float(prev["Close"]) <= prev_ema15) and (cmp > ema15)

                is_green_bounce = (cmp > open_p) and (close_pos >= 0.65) and (cmp >= ema9 or cross_up_15)
                if (cross_up_9 or cross_up_15 or touch_9 or touch_15) and cmp >= ema15 * (1 - tol):
                    init_risk_pct, est_qty = _calc_sizing(cmp, swing_low)
                    grade, flag = _grade_setup(init_risk_pct, gap_vol_ratio)
                    if STRICT_SKIP_HIGH_RISK and init_risk_pct > MAX_INIT_RISK_PCT:
                        skipped_high_risk += 1
                        continue

                    zone_tags = []
                    if cross_up_9:
                        zone_tags.append("CROSS↑9EMA")
                    elif touch_9:
                        zone_tags.append("NEAR_9EMA")
                    if cross_up_15:
                        zone_tags.append("CROSS↑15EMA")
                    elif touch_15:
                        zone_tags.append("NEAR_15EMA")

                    dist9 = ((cmp - ema9) / ema9) * 100.0
                    dist15 = ((cmp - ema15) / ema15) * 100.0

                    payload = {
                        "symbol": sym,
                        "company": cname,
                        "n500": is_n500,
                        "grade": grade,
                        "flag": flag,
                        "date": dt_str,
                        "gap_date": st["gap_date"],
                        "gap_open_pct": st["gap_open_pct"],
                        "gap_close_pct": st["gap_close_pct"],
                        "gap_vol_ratio": gap_vol_ratio,
                        "days_tracked": days_tracked,
                        "cmp": round(cmp, 2),
                        "ema9": round(ema9, 2),
                        "ema15": round(ema15, 2),
                        "ema20": _safe_round(ema20),
                        "ema50": _safe_round(ema50),
                        "ema200": _safe_round(ema200),
                        "dist9_pct": round(dist9, 2),
                        "dist15_pct": round(dist15, 2),
                        "sl_swing_low": round(swing_low, 2),
                        "init_risk_pct": init_risk_pct,
                        "est_qty": est_qty,
                        "tp15": round(cmp * 1.15, 2),
                        "vol_ratio": vol_ratio,
                        "day_gain_pct": round(day_gain_pct, 2),
                        "tags": "+".join(zone_tags),
                    }

                    if is_green_bounce or cross_up_9 or cross_up_15:
                        if last_alert.get("ema_bounce") != dt_str:
                            last_alert["ema_bounce"] = dt_str
                            st["status"] = "ACTIVE_HOLD"
                            alerts["ema_bounce"].append(payload)
                    else:
                        if last_alert.get("ema_touch") != dt_str:
                            last_alert["ema_touch"] = dt_str
                            alerts["ema_touch"].append(payload)

        # ---- 4. OPTIONAL NIFTY 500 9/15 EMA GOLDEN CROSS ----
        if ENABLE_N500_EMA_CROSS and passes_liquidity and is_n500 and ema9 is not None and ema15 is not None:
            if prev_ema9 is not None and prev_ema15 is not None:
                golden_9_15 = (prev_ema9 <= prev_ema15) and (ema9 > ema15)
                if golden_9_15 and cmp > ema9:
                    alerts["n500_ema_cross"].append({
                        "symbol": sym,
                        "company": cname,
                        "n500": True,
                        "date": dt_str,
                        "cmp": round(cmp, 2),
                        "ema9": round(ema9, 2),
                        "ema15": round(ema15, 2),
                        "ema20": _safe_round(ema20),
                        "ema50": _safe_round(ema50),
                        "ema200": _safe_round(ema200),
                        "day_gain_pct": round(day_gain_pct, 2),
                        "vol_ratio": vol_ratio,
                    })

    # Sort: Grade A first, then [N500], then tightest risk / cleanest volume
    alerts["fresh_gap_up"].sort(key=lambda x: (x["is_climax"], not x["n500"], -x["day_gain_pct"]))
    alerts["ema_bounce"].sort(key=lambda x: (x["grade"], not x["n500"], x["init_risk_pct"]))
    alerts["ema_touch"].sort(key=lambda x: (x["grade"], not x["n500"], x["init_risk_pct"]))
    alerts["ema_exit"].sort(key=lambda x: (not x["n500"], x["day_gain_pct"]))
    alerts["n500_ema_cross"].sort(key=lambda x: -(x["vol_ratio"] or 0))

    watchlist["last_scan_date"] = latest_market_date.strftime("%Y-%m-%d")
    return alerts, stale_symbols, filtered_illiquid, skipped_high_risk


# ------------------------- GOOGLE NEWS RSS -------------------------
def _clean_company_name(company: str) -> str:
    cleaned = LEGAL_SUFFIX_RE.sub("", company or "")
    cleaned = re.sub(r"[&]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,.-")
    return cleaned


def _title_matches_company(title: str, symbol: str, company: str) -> bool:
    t = title or ""
    if NOISE_TITLE_RE.search(t):
        return False

    sym_u = symbol.upper()
    if sym_u == "BSE":
        if re.search(r"\b(?:bse,\s*nse|nse,\s*bse|nse\s+and\s+bse|bse\s+and\s+nse|listing\s+nod|gets\s+bse)\b", t, re.I):
            return False
        return bool(re.search(r"\b(?:bse\s+(?:ltd|limited|india|share|stock|options|exchange)|bse['’]s)\b", t, re.I))

    if len(sym_u) >= 4 and re.search(rf"\b{re.escape(sym_u)}\b", t, re.I):
        return True

    clean_name = _clean_company_name(company)
    tokens = [tok for tok in re.findall(r"[A-Za-z0-9]+", clean_name) if tok]
    if not tokens:
        return False

    if len(tokens) >= 2:
        full_pat = r"\b" + r"[\s.&'-]*".join(re.escape(tok) for tok in tokens) + r"\b"
        if re.search(full_pat, t, re.I):
            return True

    prefix_tokens = tokens[:2]
    if len(tokens) >= 3 and len(tokens[0]) <= 2 and len(tokens[1]) <= 2:
        prefix_tokens = tokens[:3]
    if len(prefix_tokens) >= 2:
        p_pat = r"\b" + r"[\s.&'-]*".join(re.escape(tok) for tok in prefix_tokens) + r"\b"
        if re.search(p_pat, t, re.I):
            return True

    first = tokens[0].lower()
    if len(first) >= 5 and first not in GENERIC_PREFIXES:
        if re.search(rf"\b{re.escape(first)}\b", t, re.I):
            return True

    return False


def _build_news_query(symbol: str, company: str) -> str:
    sym_u = symbol.upper()
    if sym_u == "BSE":
        return f'("BSE Ltd" OR "BSE Limited" OR "BSE share" OR "BSE options") when:{NEWS_DAYS}d'
    clean_name = _clean_company_name(company)
    if clean_name and clean_name.upper() != sym_u:
        return f'("{clean_name}" OR "{sym_u}") (NSE OR share OR stock OR results OR order) when:{NEWS_DAYS}d'
    return f'"{sym_u}" (NSE OR share OR stock) when:{NEWS_DAYS}d'


def parse_rss_headlines(
    xml_bytes: bytes,
    days: int = 7,
    limit: int = 2,
    symbol: str = "",
    company: str = "",
) -> list[dict[str, Any]]:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return []

    cutoff = datetime.now(IST) - timedelta(days=days)
    items: list[tuple[datetime, dict[str, Any]]] = []
    seen_titles: set[str] = set()

    for item in root.findall("./channel/item"):
        title = (item.findtext("title") or "").strip()
        pub_raw = (item.findtext("pubDate") or "").strip()
        source = (item.findtext("source") or "").strip()
        if not title:
            continue
        if source and title.endswith(f" - {source}"):
            title = title[: -(len(source) + 3)].strip()
        if NOISE_TITLE_RE.search(title):
            continue
        if symbol and not _title_matches_company(title, symbol, company):
            continue

        norm_key = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
        if norm_key in seen_titles:
            continue
        seen_titles.add(norm_key)

        try:
            pub_dt = parsedate_to_datetime(pub_raw)
            if pub_dt.tzinfo is None:
                pub_dt = pub_dt.replace(tzinfo=timezone.utc)
            pub_ist = pub_dt.astimezone(IST)
        except Exception:
            pub_ist = datetime.now(IST)

        if pub_ist < cutoff:
            continue

        age_hours = max(0, int((datetime.now(IST) - pub_ist).total_seconds() // 3600))
        age_str = f"{age_hours}h ago" if age_hours < 48 else f"{age_hours // 24}d ago"
        is_risk = bool(RISK_KEYWORDS.search(title))
        is_catalyst = (not is_risk) and bool(CATALYST_KEYWORDS.search(title))

        items.append((pub_ist, {
            "title": title[:120],
            "source": source,
            "age": age_str,
            "risk": is_risk,
            "catalyst": is_catalyst,
        }))

    items.sort(key=lambda x: x[0], reverse=True)
    return [x[1] for x in items[:limit]]


def fetch_stock_news(symbol: str, company: str) -> list[dict[str, Any]]:
    query = _build_news_query(symbol, company)
    url = (
        "https://news.google.com/rss/search?q="
        + urllib.parse.quote_plus(query)
        + "&hl=en-IN&gl=IN&ceid=IN:en"
    )
    try:
        r = requests.get(url, headers={"User-Agent": NSE_HEADERS["User-Agent"]}, timeout=10)
        if r.status_code == 200:
            return parse_rss_headlines(r.content, days=NEWS_DAYS, limit=2, symbol=symbol, company=company)
    except requests.RequestException:
        pass
    return []


def attach_news(alerts: dict[str, list[dict[str, Any]]]) -> None:
    if DRY_RUN or MAX_NEWS_LOOKUPS <= 0:
        return
    lookups = 0
    seen: dict[str, list[dict[str, Any]]] = {}
    for bucket in ("ema_bounce", "ema_touch", "fresh_gap_up", "ema_exit"):
        for row in alerts[bucket]:
            sym = row["symbol"]
            if sym in seen:
                row["news"] = seen[sym]
                continue
            if lookups >= MAX_NEWS_LOOKUPS:
                row["news"] = []
                continue
            news = fetch_stock_news(sym, row.get("company", sym))
            seen[sym] = news
            row["news"] = news
            lookups += 1
            time.sleep(0.25)


# ------------------------- FORMATTING & DELIVERY -------------------------
def _badge(is_n500: bool) -> str:
    return " [N500]" if is_n500 else ""


def _fmt_vol(v: float | None) -> str:
    if v is None:
        return "Vol: N/A"
    if v >= CLIMAX_VOL_RATIO:
        return f"Vol: {v:.2f}x 🔥CLIMAX"
    if v >= 2.0:
        return f"Vol: {v:.2f}x"
    if v < 1.0:
        return f"Vol: {v:.2f}x ⚠️Low"
    return f"Vol: {v:.2f}x"


def _fmt_news_html(news: list[dict[str, Any]]) -> str:
    if not news:
        return ""
    lines = []
    for n in news:
        prefix = "⚠️ " if n["risk"] else ("✅ " if n.get("catalyst") else "📰 ")
        src = f" ({html.escape(n['source'])}, {n['age']})" if n["source"] else f" ({n['age']})"
        lines.append(f"  {prefix}{html.escape(n['title'])}{src}")
    return "\n" + "\n".join(lines)


def _fmt_news_md(news: list[dict[str, Any]]) -> str:
    if not news:
        return "-"
    parts = []
    for n in news:
        prefix = "RISK: " if n["risk"] else ("CATALYST: " if n.get("catalyst") else "")
        parts.append(f"{prefix}{n['title']} ({n['age']})")
    return " ; ".join(parts).replace("|", "/")


def build_telegram_text(
    alerts: dict[str, list[dict[str, Any]]],
    audit: dict[str, Any],
    warnings: list[str],
    active_watchlist_count: int,
) -> str:
    lines: list[str] = []
    lines.append("<b>📊 NSE Gap-Up &amp; 9/15 EMA Report (v3)</b>")
    lines.append(f"🗓 Candle: <b>{html.escape(audit['candle_date'])}</b> | Run: {html.escape(audit['run_ist'])}")
    lines.append(
        f"🔍 Source: {html.escape(audit['source'])}\n"
        f"✅ OK: <b>{audit['ok']}</b> | 🚫 Filtered: <b>{audit['filtered']}</b> | "
        f"❌ Failed: <b>{audit['failed']}</b> | ⏳ Stale: <b>{audit['stale']}</b> | "
        f"👀 Tracking: <b>{active_watchlist_count}</b>"
    )
    lines.append(
        f"<i>Guards: Grade A = Risk ≤{MAX_INIT_RISK_PCT:.0f}% &amp; GapVolX &lt;{CLIMAX_VOL_RATIO:.0f}x | "
        f"Size: ₹{PORTFOLIO_CAPITAL:,.0f} / {MAX_SLOTS} slots ({RISK_PER_TRADE_PCT:.1f}% risk cap)</i>"
    )
    for w in warnings:
        lines.append(f"<i>{html.escape(w)}</i>")

    fg = alerts["fresh_gap_up"]
    lines.append(f"\n<b>🚀 1. FRESH GAP-UP (+{GAP_PCT:.1f}% Open &amp; Close): {len(fg)}</b>")
    if fg:
        for r in fg:
            flag_txt = f" [{html.escape(r['flag'])}]" if r["flag"] != "CLEAN" else ""
            lines.append(
                f"• <b>{html.escape(r['symbol'])}</b>{_badge(r['n500'])}{flag_txt} — ₹{r['cmp']} "
                f"(Open +{r['open_gap_pct']}%, Close +{r['day_gain_pct']}%) | {_fmt_vol(r['vol_ratio'])}\n"
                f"  GapLow: ₹{r['gap_low']} (BarRisk {r['gap_risk_pct']}%) | EMA9: {r['ema9']} | EMA15: {r['ema15']}"
                f"{_fmt_news_html(r.get('news', []))}"
            )
    else:
        lines.append("  None today.")

    eb = alerts["ema_bounce"]
    lines.append(f"\n<b>🟢 2. EMA BOUNCE / CROSS↑ (BUY ZONE): {len(eb)}</b>")
    if eb:
        for r in eb:
            gv = f"{r['gap_vol_ratio']}x" if r.get("gap_vol_ratio") is not None else "N/A"
            lines.append(
                f"• <b>[{r['grade']}] {html.escape(r['symbol'])}</b>{_badge(r['n500'])} "
                f"[{html.escape(r['tags'])}] — ₹{r['cmp']} ({r['day_gain_pct']:+.2f}%)\n"
                f"  SL: ₹{r['sl_swing_low']} (<b>Risk {r['init_risk_pct']}%</b>) | GapVol: {gv} | "
                f"Qty: {r['est_qty']} | TP15%: ₹{r['tp15']} | {html.escape(r['flag'])}"
                f"{_fmt_news_html(r.get('news', []))}"
            )
    else:
        lines.append("  None today.")

    et = alerts["ema_touch"]
    lines.append(f"\n<b>🟡 3. AT 9/15 EMA ZONE (WATCH CANDLE): {len(et)}</b>")
    if et:
        for r in et:
            gv = f"{r['gap_vol_ratio']}x" if r.get("gap_vol_ratio") is not None else "N/A"
            lines.append(
                f"• <b>[{r['grade']}] {html.escape(r['symbol'])}</b>{_badge(r['n500'])} "
                f"[{html.escape(r['tags'])}] — ₹{r['cmp']} | SL: ₹{r['sl_swing_low']} "
                f"(Risk {r['init_risk_pct']}%) | GapVol: {gv} | {html.escape(r['flag'])}"
                f"{_fmt_news_html(r.get('news', []))}"
            )
    else:
        lines.append("  None today.")

    ex = alerts["ema_exit"]
    gb = alerts["gap_broken"]
    lines.append(f"\n<b>🔴 4. 9 EMA EXIT / TRAIL SL: {len(ex)} | GAP BROKEN: {len(gb)}</b>")
    for r in ex:
        lines.append(
            f"• <b>{html.escape(r['symbol'])}</b>{_badge(r['n500'])} — Close ₹{r['cmp']} &lt; EMA9 ₹{r['ema9']} | "
            f"Trail SL = <b>₹{r['trail_sl']}</b> (Gap {r['gap_date']})"
            f"{_fmt_news_html(r.get('news', []))}"
        )
    for r in gb:
        lines.append(
            f"• ⛔ <b>{html.escape(r['symbol'])}</b>{_badge(r['n500'])} — GapLow ₹{r['gap_low']} broken "
            f"(Close ₹{r['cmp']}) — Removed"
        )
    if not ex and not gb:
        lines.append("  None today.")

    if ENABLE_N500_EMA_CROSS:
        nc = alerts["n500_ema_cross"]
        lines.append(f"\n<b>⚡ 5. NIFTY 500 — 9x15 EMA CROSS↑: {len(nc)}</b>")
        if nc:
            for r in nc[:20]:
                lines.append(
                    f"• <b>{html.escape(r['symbol'])}</b> — ₹{r['cmp']} ({r['day_gain_pct']:+.2f}%) | "
                    f"EMA9: {r['ema9']} &gt; EMA15: {r['ema15']} | {_fmt_vol(r['vol_ratio'])}"
                )
            if len(nc) > 20:
                lines.append(f"  … +{len(nc) - 20} more in REPORT.md")
        else:
            lines.append("  None today.")

    if not any([fg, eb, et, ex, gb]):
        lines.append("\n<i>ℹ️ Quiet day — no Gap-Up / tracked EMA signals today (bot ran normally).</i>")

    if audit["failed"] > 0:
        sample = ", ".join(audit["failed_sample"][:15])
        extra = f" (+{audit['failed'] - 15} more in failed_symbols.csv)" if audit["failed"] > 15 else ""
        lines.append(f"\n<b>⚠️ Failed Symbols ({audit['failed']}):</b> {html.escape(sample)}{html.escape(extra)}")

    return "\n".join(lines)


def split_telegram_chunks(text: str, max_len: int = 3800) -> list[str]:
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for line in text.split("\n"):
        add_len = len(line) + 1
        if cur and cur_len + add_len > max_len:
            chunks.append("\n".join(cur))
            cur = [line]
            cur_len = len(line)
        else:
            cur.append(line)
            cur_len += add_len
    if cur:
        chunks.append("\n".join(cur))
    return chunks


def send_telegram(text: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram secrets not set; skipping Telegram push (check REPORT.md / GitHub Issue).")
        return
    if DRY_RUN:
        print("DRY_RUN=true; skipping Telegram API call.")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    chunks = split_telegram_chunks(text, max_len=3800)
    for idx, chunk in enumerate(chunks, start=1):
        prefix = f"[{idx}/{len(chunks)}]\n" if len(chunks) > 1 else ""
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": prefix + chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        for attempt in range(3):
            try:
                r = requests.post(url, json=payload, timeout=15)
                if r.status_code == 200:
                    break
                if r.status_code == 429:
                    retry_after = r.json().get("parameters", {}).get("retry_after", 3)
                    time.sleep(float(retry_after) + 1)
                    continue
                print(f"Telegram HTTP {r.status_code}: {r.text}")
                break
            except requests.RequestException as exc:
                print(f"Telegram error (attempt {attempt + 1}): {exc}")
                time.sleep(2)
        if idx < len(chunks):
            time.sleep(1.2)


def write_markdown_report(
    alerts: dict[str, list[dict[str, Any]]],
    audit: dict[str, Any],
    warnings: list[str],
    watchlist: dict[str, Any],
    failed_map: dict[str, str],
    stale_list: list[str] | None = None,
) -> str:
    md: list[str] = []
    md.append(f"# NSE Gap-Up & 9/15 EMA Daily Report ({audit['candle_date']})")
    md.append(
        f"**Run Time:** {audit['run_ist']} | **Universe:** {audit['source']} | "
        f"**OK:** {audit['ok']} | **Filtered (<₹{MIN_PRICE:.0f} or <₹{MIN_AVG_TURNOVER_LAKHS:.0f}L):** {audit['filtered']} | "
        f"**Failed:** {audit['failed']} | **Stale:** {audit['stale']} | "
        f"**Active Watchlist:** {len(watchlist.get('stocks', {}))}"
    )
    md.append(
        f"**v3 Risk Guards:** Grade `A` = `InitRisk ≤ {MAX_INIT_RISK_PCT:.0f}%` & `GapVolX < {CLIMAX_VOL_RATIO:.0f}x` | "
        f"**Sizing Ref:** `₹{PORTFOLIO_CAPITAL:,.0f}` / `{MAX_SLOTS}` slots (`₹{PORTFOLIO_CAPITAL/max(MAX_SLOTS,1):,.0f}` slot, `{RISK_PER_TRADE_PCT:.1f}%` risk cap) | "
        f"**High-Risk Hidden:** `{audit['skipped_high_risk']}` (`STRICT_SKIP_HIGH_RISK={STRICT_SKIP_HIGH_RISK}`)"
    )
    if warnings:
        md.append("\n> " + "  \n> ".join(warnings))

    def _tbl(title: str, rows: list[dict[str, Any]], cols: list[tuple[str, str]]) -> None:
        md.append(f"\n## {title} ({len(rows)})")
        if not rows:
            md.append("_None today._")
            return
        md.append("| " + " | ".join(h for h, _ in cols) + " |")
        md.append("|" + "---|" * len(cols))
        for r in rows:
            vals = []
            for _, k in cols:
                v = r.get(k, "")
                if k == "n500":
                    v = "N500" if v else "Other"
                elif k == "news":
                    v = _fmt_news_md(r.get("news") or [])
                elif k in ("gap_vol_ratio", "vol_ratio"):
                    v = f"{v}x" if v is not None else "-"
                elif k in ("init_risk_pct", "gap_risk_pct"):
                    v = f"{v}%" if v is not None else "-"
                vals.append(str(v) if v is not None else "-")
            md.append("| " + " | ".join(vals) + " |")

    _tbl("1. Fresh Gap-Up (Rule 1)", alerts["fresh_gap_up"], [
        ("Symbol", "symbol"), ("List", "n500"), ("Flag", "flag"), ("CMP", "cmp"),
        ("OpenGap%", "open_gap_pct"), ("Close%", "day_gain_pct"), ("GapLow", "gap_low"),
        ("BarRisk", "gap_risk_pct"), ("VolX", "vol_ratio"), ("EMA9", "ema9"), ("EMA15", "ema15"),
        ("EMA50", "ema50"), ("EMA200", "ema200"), ("News (7d)", "news"),
    ])
    _tbl("2. EMA Bounce / Cross-UP (Buy Zone)", alerts["ema_bounce"], [
        ("Grd", "grade"), ("Symbol", "symbol"), ("List", "n500"), ("Signal", "tags"),
        ("CMP", "cmp"), ("SL Low", "sl_swing_low"), ("Risk%", "init_risk_pct"),
        ("GapVol", "gap_vol_ratio"), ("Qty(₹1L)", "est_qty"), ("TP+15%", "tp15"),
        ("Flag", "flag"), ("GapDate", "gap_date"), ("EMA9", "ema9"), ("EMA15", "ema15"),
        ("News (7d)", "news"),
    ])
    _tbl("3. At 9/15 EMA Zone (Watch)", alerts["ema_touch"], [
        ("Grd", "grade"), ("Symbol", "symbol"), ("List", "n500"), ("Signal", "tags"),
        ("CMP", "cmp"), ("SL Low", "sl_swing_low"), ("Risk%", "init_risk_pct"),
        ("GapVol", "gap_vol_ratio"), ("Flag", "flag"), ("GapDate", "gap_date"),
        ("EMA9", "ema9"), ("EMA15", "ema15"), ("News (7d)", "news"),
    ])
    _tbl("4. 9 EMA Cross Below (Exit / Trail SL)", alerts["ema_exit"], [
        ("Symbol", "symbol"), ("List", "n500"), ("CMP", "cmp"), ("EMA9", "ema9"),
        ("TrailSL", "trail_sl"), ("GapDate", "gap_date"), ("News (7d)", "news"),
    ])
    _tbl("5. Gap-Low Broken (Removed)", alerts["gap_broken"], [
        ("Symbol", "symbol"), ("List", "n500"), ("CMP", "cmp"), ("GapLow", "gap_low"), ("GapDate", "gap_date"),
    ])
    if ENABLE_N500_EMA_CROSS:
        _tbl("6. Nifty 500 — 9x15 EMA Golden Cross", alerts["n500_ema_cross"], [
            ("Symbol", "symbol"), ("CMP", "cmp"), ("Day%", "day_gain_pct"),
            ("EMA9", "ema9"), ("EMA15", "ema15"), ("EMA50", "ema50"), ("EMA200", "ema200"), ("VolX", "vol_ratio"),
        ])

    wl_rows = [
        {"symbol": s, **info}
        for s, info in sorted(watchlist.get("stocks", {}).items(), key=lambda kv: kv[1]["gap_date"], reverse=True)
    ]
    _tbl("Active Gap-Up Watchlist", wl_rows, [
        ("Symbol", "symbol"), ("Status", "status"), ("GapDate", "gap_date"),
        ("Days+", "days_tracked"), ("GapOpen%", "gap_open_pct"), ("GapVol", "gap_vol_ratio"),
        ("GapLow", "gap_low"), ("SwingLow", "swing_low"),
    ])

    if failed_map:
        md.append(f"\n## Audit — Failed Symbols ({len(failed_map)})")
        md.append("Saved in `failed_symbols.csv` (see repo). First 30: " + ", ".join(sorted(failed_map.keys())[:30]))
    if stale_list:
        md.append(f"\n## Audit — Stale Symbols ({len(stale_list)})")
        md.append(", ".join(stale_list[:40]))

    report_text = "\n".join(md) + "\n"
    REPORT_PATH.write_text(report_text, encoding="utf-8")

    with FAILED_CSV_PATH.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Symbol", "Reason"])
        for sym, reason in sorted(failed_map.items()):
            w.writerow([sym, reason])

    return report_text


def main() -> None:
    run_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")
    watchlist = load_watchlist()

    symbols, nifty500_set, company_names, source_label, warnings = load_universe(watchlist)
    print(f"Scanning {len(symbols)} symbols from {source_label} ...")

    data_map, failed_map = download_all_with_retries(symbols)
    if not data_map:
        raise RuntimeError("Zero stock data downloaded from Yahoo Finance! Failing workflow to trigger alert.")

    last_dates = pd.Series([df.index[-1] for df in data_map.values()])
    latest_market_date = last_dates.mode().iloc[0]

    alerts, stale_list, filtered_illiquid, skipped_high_risk = analyze_universe(
        data_map, nifty500_set, company_names, watchlist, latest_market_date
    )
    attach_news(alerts)

    audit = {
        "candle_date": latest_market_date.strftime("%Y-%m-%d"),
        "run_ist": run_ist,
        "source": source_label,
        "total": len(symbols),
        "ok": len(data_map),
        "filtered": filtered_illiquid,
        "skipped_high_risk": skipped_high_risk,
        "failed": len(failed_map),
        "stale": len(stale_list),
        "failed_sample": sorted(failed_map.keys()),
    }

    report_md = write_markdown_report(alerts, audit, warnings, watchlist, failed_map, stale_list)
    save_watchlist(watchlist)

    tg_text = build_telegram_text(alerts, audit, warnings, len(watchlist.get("stocks", {})))
    send_telegram(tg_text)

    summary_file = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as sf:
            sf.write(report_md)

    print(
        f"Done! OK={audit['ok']}, Filtered={audit['filtered']}, "
        f"HighRiskSkipped={audit['skipped_high_risk']}, Failed={audit['failed']}, Stale={audit['stale']}"
    )
    print(
        f"Alerts -> GapUp:{len(alerts['fresh_gap_up'])} | "
        f"Bounce:{len(alerts['ema_bounce'])} | Touch:{len(alerts['ema_touch'])} | "
        f"Exit:{len(alerts['ema_exit'])} | N500_Cross:{len(alerts['n500_ema_cross'])}"
    )


if __name__ == "__main__":
    main()
