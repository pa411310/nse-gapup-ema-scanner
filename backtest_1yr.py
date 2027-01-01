#!/usr/bin/env python3
"""
NSE Positive Gap-Up + 9/15 EMA Pullback — 1-Year Backtester & 10-Slot Portfolio Simulator (v2)
Upgrades vs v1 (based on real 2026 Nifty 500 findings):
  1. InitRisk% Guard (default MAX_INIT_RISK_PCT=8.0%) & Climax VolX Guard (MAX_GAP_VOL_RATIO=7.0x).
  2. Partial Profit-Taking Engine: tests 50% exit at +15% (and +20%) with remaining 50% trailed
     via Rule 4 (9 EMA close -> trail SL to candle low) and SL lifted to breakeven next session
     after TP fills (conservative: SL checked before TP on same daily candle!).
  3. True Day-by-Day 10-Slot Portfolio Simulation (default ₹1,00,000 capital, 10 slots, 1% risk cap,
     integer shares, real cash balance, half-cost on buy/sell, mark-to-market daily equity curve,
     exact Max Drawdown %, ROI %, Ex-April 2026 ROI %, and skipped-slot / price>slot audit).
  4. 6 Side-by-Side Portfolio Scenarios saved to BACKTEST_1YR.md + backtest_portfolio_scenarios.csv.
  5. Full raw trade log saved to backtest_1yr_trades.csv with Rule 4, P15, and P20 columns.
"""

from __future__ import annotations

import csv
import io
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import requests
import yfinance as yf

# ------------------------- CONFIG (override via env) -------------------------
SCAN_MODE = os.getenv("SCAN_MODE", "NIFTY500").strip().upper()              # ALL_NSE or NIFTY500
GAP_PCT = float(os.getenv("GAP_PCT", "5.0"))
EMA_TOLERANCE_PCT = float(os.getenv("EMA_TOLERANCE_PCT", "1.5"))
MAX_WAIT_DAYS = int(os.getenv("MAX_WAIT_DAYS", "15"))
MIN_PRICE = float(os.getenv("MIN_PRICE", "20.0"))
MIN_AVG_TURNOVER_LAKHS = float(os.getenv("MIN_AVG_TURNOVER_LAKHS", "50.0"))
ENTRY_MODE = os.getenv("ENTRY_MODE", "NEXT_OPEN").strip().upper()           # NEXT_OPEN or SIGNAL_CLOSE
ROUND_TRIP_COST_PCT = float(os.getenv("ROUND_TRIP_COST_PCT", "0.30"))       # % total buy+sell charges

# v2 Portfolio & Guard Parameters
PORTFOLIO_CAPITAL = float(os.getenv("PORTFOLIO_CAPITAL", "100000.0"))
MAX_SLOTS = int(os.getenv("MAX_SLOTS", "10"))
RISK_PER_TRADE_PCT = float(os.getenv("RISK_PER_TRADE_PCT", "1.0"))
MAX_INIT_RISK_PCT = float(os.getenv("MAX_INIT_RISK_PCT", "8.0"))
MAX_GAP_VOL_RATIO = float(os.getenv("MAX_GAP_VOL_RATIO", "7.0"))
PARTIAL_TP_1_PCT = float(os.getenv("PARTIAL_TP_1_PCT", "15.0"))
PARTIAL_TP_2_PCT = float(os.getenv("PARTIAL_TP_2_PCT", "20.0"))
PARTIAL_EXIT_FRAC = float(os.getenv("PARTIAL_EXIT_FRAC", "0.50"))
MOVE_SL_TO_BE_AFTER_TP = os.getenv("MOVE_SL_TO_BE_AFTER_TP", "true").strip().lower() == "true"

START_DATE_ENV = os.getenv("START_DATE", "").strip()
END_DATE_ENV = os.getenv("END_DATE", "").strip()
LOOKBACK_MONTHS = int(os.getenv("LOOKBACK_MONTHS", "12"))

BASE_DIR = Path(__file__).resolve().parent
LOCAL_N500_CSV = BASE_DIR / "ind_nifty500list.csv"
LOCAL_EQUITY_CSV = BASE_DIR / "EQUITY_L.csv"
TRADES_CSV = BASE_DIR / "backtest_1yr_trades.csv"
SCENARIOS_CSV = BASE_DIR / "backtest_portfolio_scenarios.csv"
REPORT_MD = BASE_DIR / "BACKTEST_1YR.md"
FAILED_CSV = BASE_DIR / "failed_backtest_symbols.csv"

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

EMERGENCY_FALLBACK = [
    "RELIANCE", "TCS", "HDFCBANK", "ICICIBANK", "INFY", "ITC", "SBIN",
    "LT", "HAL", "EICHERMOT", "POLYCAB", "DIVISLAB", "JUBLINGREA", "BELRISE",
]


# ------------------------- UNIVERSE LOADING -------------------------
def _nse_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(NSE_HEADERS)
    try:
        s.get("https://www.nseindia.com", timeout=10)
    except requests.RequestException:
        pass
    return s


def _parse_symbol_csv(raw_bytes: bytes, eq_only: bool = False) -> list[str]:
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    df = pd.read_csv(io.StringIO(text))
    df.columns = [c.strip().upper() for c in df.columns]
    if "SYMBOL" not in df.columns:
        return []
    if eq_only and "SERIES" in df.columns:
        df = df[df["SERIES"].astype(str).str.strip().str.upper() == "EQ"]
    syms = [str(x).strip().upper() for x in df["SYMBOL"].dropna().tolist()]
    return sorted({s for s in syms if s and s != "NAN"})


def load_universe() -> tuple[list[str], set[str], str, list[str]]:
    warnings: list[str] = []
    session = _nse_session()

    n500_syms: list[str] = []
    if LOCAL_N500_CSV.exists():
        n500_syms = _parse_symbol_csv(LOCAL_N500_CSV.read_bytes(), eq_only=False)
    if len(n500_syms) < 400:
        for url in (
            "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv",
            "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv",
        ):
            try:
                r = session.get(url, timeout=15)
                if r.status_code == 200 and "Symbol" in r.text[:300]:
                    parsed = _parse_symbol_csv(r.content, eq_only=False)
                    if len(parsed) >= 400:
                        n500_syms = parsed
                        break
            except requests.RequestException:
                continue

    n500_set = set(n500_syms)
    if SCAN_MODE == "NIFTY500" and n500_syms:
        return n500_syms, n500_set, f"NIFTY500 ({len(n500_syms)})", warnings

    eq_syms: list[str] = []
    if LOCAL_EQUITY_CSV.exists():
        eq_syms = _parse_symbol_csv(LOCAL_EQUITY_CSV.read_bytes(), eq_only=True)
    if len(eq_syms) >= 1000:
        return eq_syms, n500_set, f"LOCAL_EQUITY_L ({len(eq_syms)})", warnings

    for url in (
        "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv",
        "https://archives.nseindia.com/content/equities/EQUITY_L.csv",
    ):
        try:
            r = session.get(url, timeout=20)
            if r.status_code == 200 and "SYMBOL" in r.text[:300].upper():
                parsed = _parse_symbol_csv(r.content, eq_only=True)
                if len(parsed) >= 1000:
                    return parsed, n500_set, f"ALL_NSE_EQ ({len(parsed)})", warnings
        except requests.RequestException:
            continue

    if n500_syms:
        warnings.append("EQUITY_L.csv unavailable; fell back to Nifty 500.")
        return n500_syms, n500_set, f"NIFTY500_FALLBACK ({len(n500_syms)})", warnings

    warnings.append("CSV lists unavailable; used minimal fallback list.")
    return list(EMERGENCY_FALLBACK), n500_set, f"EMERGENCY_FALLBACK ({len(EMERGENCY_FALLBACK)})", warnings


# ------------------------- YFINANCE DOWNLOAD (3-PASS RETRY) -------------------------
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
                period="2y",
                interval="1d",
                group_by="ticker",
                auto_adjust=True,
                multi_level_index=True,
                threads=True,
                progress=False,
                timeout=30,
            )
            for sym, tkr in zip(batch, tickers):
                df = extract_ticker_df(raw, tkr)
                if df.empty or len(df) < 30:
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
            hist = yf.Ticker(f"{sym}.NS").history(period="2y", interval="1d", auto_adjust=True, timeout=15)
            df = normalize_ohlcv(hist)
            if df.empty or len(df) < 30:
                final_failed[sym] = fail2.get(sym, "empty_after_retry")
            else:
                all_data[sym] = df
        except Exception as exc:
            final_failed[sym] = f"single_error:{type(exc).__name__}"
        time.sleep(0.15)

    return all_data, final_failed


# ------------------------- INDICATORS & EXIT SIMULATOR -------------------------
def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    d["Prev_Close"] = d["Close"].shift(1)
    d["Open_Gap_Pct"] = ((d["Open"] - d["Prev_Close"]) / d["Prev_Close"]) * 100.0
    d["Day_Gain_Pct"] = ((d["Close"] - d["Prev_Close"]) / d["Prev_Close"]) * 100.0
    d["EMA_9"] = d["Close"].ewm(span=9, adjust=False).mean()
    d["EMA_15"] = d["Close"].ewm(span=15, adjust=False).mean()
    d["EMA_50"] = d["Close"].ewm(span=50, adjust=False).mean()
    d["EMA_200"] = d["Close"].ewm(span=200, adjust=False).mean()
    d["Vol_Avg20"] = d["Volume"].rolling(20, min_periods=5).mean()
    d["Vol_Ratio"] = d["Volume"] / d["Vol_Avg20"].replace(0, float("nan"))
    d["Turnover_20d"] = (d["Close"] * d["Volume"]).rolling(20, min_periods=1).mean()
    return d


def _candle_close_pos(o: float, h: float, l: float, c: float) -> float:
    rng = h - l
    if rng <= 1e-9:
        return 0.5
    return (c - l) / rng


def simulate_exit_path(
    dates: pd.DatetimeIndex,
    opn: np.ndarray,
    hig: np.ndarray,
    low: np.ndarray,
    cls: np.ndarray,
    ema9: np.ndarray,
    entry_idx: int,
    entry_price: float,
    initial_sl: float,
    end_dt: pd.Timestamp,
    partial_tp_pct: float | None = None,
    partial_frac: float = 0.50,
    move_be_after_tp: bool = True,
) -> dict[str, Any]:
    """
    Conservative bar-by-bar exit simulation (NO look-ahead):
      - SL checked BEFORE partial TP on the same candle.
      - After partial TP fills on bar k, SL lifts to max(SL, entry_price) starting bar k+1.
      - Close < EMA9 ratchets trail_sl = max(trail_sl, Low[k]).
    """
    n = len(dates)
    tp_price = entry_price * (1.0 + partial_tp_pct / 100.0) if (partial_tp_pct and partial_tp_pct > 0) else None
    tp_hit = False
    tp_date: pd.Timestamp | None = None
    tp_fill_price: float | None = None

    trail_sl: float | None = None
    exit_idx = entry_idx
    exit_price = float(cls[entry_idx])
    exit_reason = "OPEN_EOD"
    max_high = entry_price

    # Entry bar intraday checks (for NEXT_OPEN execution)
    if ENTRY_MODE != "SIGNAL_CLOSE":
        max_high = max(max_high, float(hig[entry_idx]))
        if low[entry_idx] <= initial_sl:
            exit_idx = entry_idx
            exit_price = initial_sl
            exit_reason = "SWING_SL"
        else:
            if tp_price is not None and hig[entry_idx] >= tp_price:
                tp_hit = True
                tp_date = dates[entry_idx]
                tp_fill_price = float(opn[entry_idx]) if opn[entry_idx] >= tp_price else float(tp_price)
                if move_be_after_tp:
                    trail_sl = entry_price
            if cls[entry_idx] < ema9[entry_idx]:
                trail_sl = float(low[entry_idx]) if trail_sl is None else max(trail_sl, float(low[entry_idx]))

    if exit_reason == "OPEN_EOD":
        k = entry_idx + 1
        last_valid = entry_idx
        while k < n and dates[k] <= end_dt:
            last_valid = k
            active_sl = initial_sl if trail_sl is None else max(initial_sl, trail_sl)
            if trail_sl is None or initial_sl >= trail_sl:
                sl_label = "SWING_SL"
            elif tp_hit and move_be_after_tp and abs(active_sl - entry_price) < 1e-6:
                sl_label = "BE_STOP"
            else:
                sl_label = "EMA9_TRAIL"

            # 1. Conservative: check stop-loss FIRST
            if opn[k] <= active_sl:
                exit_idx = k
                exit_price = float(opn[k])
                exit_reason = sl_label
                break
            if low[k] <= active_sl:
                exit_idx = k
                exit_price = float(active_sl)
                exit_reason = sl_label
                break

            max_high = max(max_high, float(hig[k]))

            # 2. Check partial profit target if not hit yet
            if (tp_price is not None) and (not tp_hit) and hig[k] >= tp_price:
                tp_hit = True
                tp_date = dates[k]
                tp_fill_price = float(opn[k]) if opn[k] >= tp_price else float(tp_price)
                if move_be_after_tp:
                    trail_sl = float(entry_price) if trail_sl is None else max(trail_sl, float(entry_price))

            # 3. Rule 4 EOD update: close below 9 EMA -> ratchet trail SL up to Low[k]
            if cls[k] < ema9[k]:
                trail_sl = float(low[k]) if trail_sl is None else max(trail_sl, float(low[k]))
            k += 1

        if exit_reason == "OPEN_EOD":
            exit_idx = last_valid
            exit_price = float(cls[last_valid])

    if tp_hit and tp_fill_price is not None:
        blended_gross = (
            partial_frac * ((tp_fill_price - entry_price) / entry_price)
            + (1.0 - partial_frac) * ((exit_price - entry_price) / entry_price)
        ) * 100.0
    else:
        blended_gross = ((exit_price - entry_price) / entry_price) * 100.0

    return {
        "exit_idx": exit_idx,
        "exit_date": dates[exit_idx].strftime("%Y-%m-%d"),
        "exit_price": round(exit_price, 2),
        "exit_reason": exit_reason,
        "tp_hit": tp_hit,
        "tp_date": tp_date.strftime("%Y-%m-%d") if tp_date is not None else "",
        "tp_price": round(tp_fill_price, 2) if tp_fill_price is not None else None,
        "max_gain_pct": round(((max_high - entry_price) / entry_price) * 100.0, 2),
        "gross_pct": round(blended_gross, 2),
        "net_pct": round(blended_gross - ROUND_TRIP_COST_PCT, 2),
    }


def backtest_symbol(
    symbol: str,
    raw_df: pd.DataFrame,
    is_n500: bool,
    start_dt: pd.Timestamp,
    end_dt: pd.Timestamp,
) -> list[dict[str, Any]]:
    df = compute_indicators(raw_df)
    if len(df) < 25:
        return []

    dates = df.index
    opn = df["Open"].to_numpy(dtype=float)
    hig = df["High"].to_numpy(dtype=float)
    low = df["Low"].to_numpy(dtype=float)
    cls = df["Close"].to_numpy(dtype=float)
    gap = df["Open_Gap_Pct"].to_numpy(dtype=float)
    gain = df["Day_Gain_Pct"].to_numpy(dtype=float)
    ema9 = df["EMA_9"].to_numpy(dtype=float)
    ema15 = df["EMA_15"].to_numpy(dtype=float)
    ema200 = df["EMA_200"].to_numpy(dtype=float)
    volr = df["Vol_Ratio"].to_numpy(dtype=float)
    turn20 = df["Turnover_20d"].to_numpy(dtype=float)

    tol = EMA_TOLERANCE_PCT / 100.0
    min_turnover_inr = MIN_AVG_TURNOVER_LAKHS * 100_000.0
    n = len(df)
    trades: list[dict[str, Any]] = []

    i = 20
    while i < n:
        dt = dates[i]
        if dt > end_dt:
            break
        if dt < start_dt:
            i += 1
            continue

        tv = 0.0 if pd.isna(turn20[i]) else turn20[i]
        vr = 0.0 if pd.isna(volr[i]) else volr[i]
        if not (gap[i] >= GAP_PCT and gain[i] >= GAP_PCT and cls[i] >= MIN_PRICE and tv >= min_turnover_inr):
            i += 1
            continue

        gap_idx = i
        gap_date = dates[gap_idx]
        gap_low = float(low[gap_idx])
        gap_open_pct = float(gap[gap_idx])
        gap_close_pct = float(gain[gap_idx])
        gap_vol_ratio = float(vr)
        swing_low = gap_low

        entered = False
        j = gap_idx + 1
        while j < n and (j - gap_idx) <= MAX_WAIT_DAYS and dates[j] <= end_dt:
            swing_low = min(swing_low, float(low[j]))
            if cls[j] < gap_low * 0.98:
                break

            crossed_below_9 = cls[j - 1] >= ema9[j - 1] and cls[j] < ema9[j]
            if crossed_below_9:
                j += 1
                continue

            touch_9 = (low[j] <= ema9[j] * (1 + tol)) and (cls[j] >= ema9[j] * (1 - tol))
            touch_15 = (low[j] <= ema15[j] * (1 + tol)) and (cls[j] >= ema15[j] * (1 - tol))
            cross_up_9 = (cls[j - 1] <= ema9[j - 1]) and (cls[j] > ema9[j])
            cross_up_15 = (cls[j - 1] <= ema15[j - 1]) and (cls[j] > ema15[j])
            close_pos = _candle_close_pos(opn[j], hig[j], low[j], cls[j])
            is_green_bounce = (cls[j] > opn[j]) and (close_pos >= 0.65) and (cls[j] >= ema9[j] or cross_up_15)

            if (cross_up_9 or cross_up_15 or touch_9 or touch_15) and cls[j] >= ema15[j] * (1 - tol):
                if is_green_bounce or cross_up_9 or cross_up_15:
                    if ENTRY_MODE == "SIGNAL_CLOSE":
                        entry_idx = j
                        entry_price = float(cls[j])
                    else:
                        if j + 1 >= n or dates[j + 1] > end_dt:
                            break
                        entry_idx = j + 1
                        entry_price = float(opn[entry_idx])

                    initial_sl = swing_low
                    if entry_price <= initial_sl:
                        break

                    r4 = simulate_exit_path(
                        dates, opn, hig, low, cls, ema9, entry_idx, entry_price, initial_sl, end_dt,
                        partial_tp_pct=None,
                    )
                    p1 = simulate_exit_path(
                        dates, opn, hig, low, cls, ema9, entry_idx, entry_price, initial_sl, end_dt,
                        partial_tp_pct=PARTIAL_TP_1_PCT, partial_frac=PARTIAL_EXIT_FRAC,
                        move_be_after_tp=MOVE_SL_TO_BE_AFTER_TP,
                    )
                    p2 = simulate_exit_path(
                        dates, opn, hig, low, cls, ema9, entry_idx, entry_price, initial_sl, end_dt,
                        partial_tp_pct=PARTIAL_TP_2_PCT, partial_frac=PARTIAL_EXIT_FRAC,
                        move_be_after_tp=MOVE_SL_TO_BE_AFTER_TP,
                    )

                    risk_pct = round(((entry_price - initial_sl) / entry_price) * 100.0, 2)
                    above_200 = (len(df) >= 200 and not pd.isna(ema200[j]) and cls[j] > ema200[j])
                    high_risk = risk_pct > MAX_INIT_RISK_PCT
                    is_climax = gap_vol_ratio >= MAX_GAP_VOL_RATIO
                    grade = "C" if (high_risk and is_climax) else ("B" if (high_risk or is_climax) else "A")

                    trades.append({
                        "Month": dates[entry_idx].strftime("%Y-%m"),
                        "Symbol": symbol,
                        "List": "N500" if is_n500 else "Other",
                        "Grade": grade,
                        "Gap_Date": gap_date.strftime("%Y-%m-%d"),
                        "Gap_Open_Pct": round(gap_open_pct, 2),
                        "Gap_Close_Pct": round(gap_close_pct, 2),
                        "Gap_VolX": round(gap_vol_ratio, 2),
                        "Signal_Date": dates[j].strftime("%Y-%m-%d"),
                        "Entry_Date": dates[entry_idx].strftime("%Y-%m-%d"),
                        "Entry_Price": round(entry_price, 2),
                        "Init_SL": round(initial_sl, 2),
                        "Risk_Pct": risk_pct,
                        "Above_EMA200": "Y" if above_200 else "N",
                        "Max_Gain_Pct": r4["max_gain_pct"],
                        # Baseline Rule 4 Full Exit
                        "Exit_Date": r4["exit_date"],
                        "Exit_Price": r4["exit_price"],
                        "Exit_Reason": r4["exit_reason"],
                        "Hold_Days": int((dates[r4["exit_idx"]] - dates[entry_idx]).days),
                        "Net_Pct": r4["net_pct"],
                        # Partial TP #1 (default 50% @ +15%)
                        "P1_TP_Hit": "Y" if p1["tp_hit"] else "N",
                        "P1_TP_Date": p1["tp_date"],
                        "P1_TP_Price": p1["tp_price"],
                        "P1_Exit_Date": p1["exit_date"],
                        "P1_Exit_Price": p1["exit_price"],
                        "P1_Exit_Reason": p1["exit_reason"],
                        "P1_Net_Pct": p1["net_pct"],
                        # Partial TP #2 (default 50% @ +20%)
                        "P2_TP_Hit": "Y" if p2["tp_hit"] else "N",
                        "P2_TP_Date": p2["tp_date"],
                        "P2_TP_Price": p2["tp_price"],
                        "P2_Exit_Date": p2["exit_date"],
                        "P2_Exit_Price": p2["exit_price"],
                        "P2_Exit_Reason": p2["exit_reason"],
                        "P2_Net_Pct": p2["net_pct"],
                    })

                    i = max(r4["exit_idx"], p1["exit_idx"], p2["exit_idx"]) + 1
                    entered = True
                    break

            j += 1

        if not entered:
            i = max(j, gap_idx + 1)

    return trades


# ------------------------- 10-SLOT PORTFOLIO SIMULATOR -------------------------
def simulate_portfolio(
    name: str,
    trades_df: pd.DataFrame,
    data_map: dict[str, pd.DataFrame],
    trading_dates: list[pd.Timestamp],
    capital: float,
    max_slots: int,
    risk_per_trade_pct: float,
    cost_pct: float,
    mode: str = "R4",                   # "R4", "P1", "P2"
    max_risk_pct: float | None = None,
    max_vol_ratio: float | None = None,
    only_n500: bool = False,
) -> dict[str, Any]:
    """
    Exact day-by-day integer-share portfolio simulation across all trading_dates.
    - Tracks real cash balance, slot contention, partial exits, MTM equity curve, and Max Drawdown.
    """
    if trades_df.empty or not trading_dates:
        return {
            "name": name, "end_equity": capital, "net_pnl": 0.0, "roi_pct": 0.0,
            "max_dd_pct": 0.0, "max_dd_date": "-", "executed": 0, "wins": 0, "losses": 0,
            "win_rate": 0.0, "avg_trade_pct": 0.0, "pf": 0.0, "skipped_filter": 0,
            "skipped_slots": 0, "skipped_price": 0, "tp_hits": 0,
            "ex_apr_pnl": 0.0, "ex_apr_roi_pct": 0.0, "apr_pnl": 0.0,
            "monthly_pnl": {}, "monthly_equity": {}, "max_slots_used": 0,
        }

    # Pre-filter candidates & map by Entry_Date
    skipped_filter = 0
    by_entry: dict[str, list[dict[str, Any]]] = {}
    for row in trades_df.to_dict("records"):
        if only_n500 and row["List"] != "N500":
            skipped_filter += 1
            continue
        if max_risk_pct is not None and row["Risk_Pct"] > max_risk_pct:
            skipped_filter += 1
            continue
        if max_vol_ratio is not None and row["Gap_VolX"] >= max_vol_ratio:
            skipped_filter += 1
            continue
        by_entry.setdefault(row["Entry_Date"], []).append(row)

    # Deterministic pre-open priority when multiple signals compete for slots
    for dkey in by_entry:
        by_entry[dkey].sort(key=lambda r: (0 if r["List"] == "N500" else 1, r["Risk_Pct"], r["Gap_VolX"]))

    if mode == "P1":
        tp_hit_col, tp_dt_col, tp_px_col = "P1_TP_Hit", "P1_TP_Date", "P1_TP_Price"
        ex_dt_col, ex_px_col = "P1_Exit_Date", "P1_Exit_Price"
    elif mode == "P2":
        tp_hit_col, tp_dt_col, tp_px_col = "P2_TP_Hit", "P2_TP_Date", "P2_TP_Price"
        ex_dt_col, ex_px_col = "P2_Exit_Date", "P2_Exit_Price"
    else:
        tp_hit_col = tp_dt_col = tp_px_col = ""
        ex_dt_col, ex_px_col = "Exit_Date", "Exit_Price"

    half_cost = (cost_pct / 100.0) / 2.0
    cash = capital
    open_pos: list[dict[str, Any]] = []
    closed_trades: list[dict[str, Any]] = []
    skipped_slots = 0
    skipped_price = 0
    tp_hits = 0
    max_slots_used = 0

    peak_eq = capital
    max_dd_pct = 0.0
    max_dd_date = trading_dates[0].strftime("%Y-%m-%d")

    last_close: dict[str, float] = {}
    monthly_equity: dict[str, float] = {}
    monthly_pnl: dict[str, float] = {}
    prev_month_eq = capital
    prev_m = trading_dates[0].strftime("%Y-%m")

    def _close_pos(pos: dict[str, Any], exit_px: float, exit_d: str) -> None:
        nonlocal cash
        proceeds = pos["qty_rem"] * exit_px
        sell_cost = proceeds * half_cost
        cash += proceeds - sell_cost
        total_out = pos["realized_out"] + (proceeds - sell_cost)
        pnl_inr = total_out - pos["total_in"]
        pnl_pct = (pnl_inr / pos["total_in"]) * 100.0 if pos["total_in"] > 0 else 0.0
        closed_trades.append({
            "entry_month": pos["entry_month"],
            "exit_month": exit_d[:7],
            "symbol": pos["symbol"],
            "pnl_inr": pnl_inr,
            "pnl_pct": pnl_pct,
        })

    def _mtm_equity() -> float:
        mtm = 0.0
        for p in open_pos:
            px = last_close.get(p["symbol"], p["entry_price"])
            mtm += p["qty_rem"] * px
        return cash + mtm

    for dt in trading_dates:
        dstr = dt.strftime("%Y-%m-%d")
        mstr = dstr[:7]

        # Record completed month's equity delta when month flips
        if mstr != prev_m:
            monthly_equity[prev_m] = round(prev_end_eq, 2)
            monthly_pnl[prev_m] = round(prev_end_eq - prev_month_eq, 2)
            prev_month_eq = prev_end_eq
            prev_m = mstr

        # Refresh last known close prices for symbols trading today (for EOD MTM)
        for p in open_pos:
            sym_df = data_map.get(p["symbol"])
            if sym_df is not None and dt in sym_df.index:
                last_close[p["symbol"]] = float(sym_df.loc[dt, "Close"])

        # 1. Open new positions scheduled for today's Open (before checking same-day SL/TP)
        todays_cands = by_entry.get(dstr, [])
        open_syms = {p["symbol"] for p in open_pos}
        cur_eq_pre = _mtm_equity()

        for row in todays_cands:
            if row["Symbol"] in open_syms:
                continue
            sym = row["Symbol"]
            if len(open_pos) >= max_slots:
                skipped_slots += 1
                continue

            entry_px = float(row["Entry_Price"])
            risk_pct = max(float(row["Risk_Pct"]), 0.01)
            slot_budget = cur_eq_pre / max(max_slots, 1)
            risk_budget_notional = (cur_eq_pre * (risk_per_trade_pct / 100.0)) / (risk_pct / 100.0)
            alloc_inr = min(cash / (1.0 + half_cost), slot_budget, risk_budget_notional)
            qty = int(alloc_inr // entry_px)

            if qty <= 0:
                skipped_price += 1
                continue

            gross_in = qty * entry_px
            buy_cost = gross_in * half_cost
            total_in = gross_in + buy_cost
            if total_in > cash:
                qty = int((cash / (1.0 + half_cost)) // entry_px)
                if qty <= 0:
                    skipped_price += 1
                    continue
                gross_in = qty * entry_px
                buy_cost = gross_in * half_cost
                total_in = gross_in + buy_cost

            cash -= total_in
            sym_df = data_map.get(sym)
            if sym_df is not None and dt in sym_df.index:
                last_close[sym] = float(sym_df.loc[dt, "Close"])
            else:
                last_close[sym] = entry_px

            has_tp = bool(tp_hit_col and row.get(tp_hit_col) == "Y" and row.get(tp_dt_col))
            open_pos.append({
                "symbol": sym,
                "entry_month": mstr,
                "entry_price": entry_px,
                "qty_init": qty,
                "qty_rem": qty,
                "total_in": total_in,
                "realized_out": 0.0,
                "tp_done": False,
                "tp_date": row[tp_dt_col] if has_tp else "",
                "tp_price": float(row[tp_px_col]) if (has_tp and row[tp_px_col] is not None) else 0.0,
                "exit_date": row[ex_dt_col],
                "exit_price": float(row[ex_px_col]),
            })
            open_syms.add(sym)

        max_slots_used = max(max_slots_used, len(open_pos))

        # 2. Process partial TP fills & full exits occurring today
        still_open: list[dict[str, Any]] = []
        for p in open_pos:
            if (not p["tp_done"]) and p["tp_date"] == dstr and p["qty_rem"] >= 2:
                sell_qty = max(1, int(p["qty_rem"] * PARTIAL_EXIT_FRAC))
                if sell_qty >= p["qty_rem"]:
                    sell_qty = p["qty_rem"] - 1
                proceeds = sell_qty * p["tp_price"]
                sell_cost = proceeds * half_cost
                cash += proceeds - sell_cost
                p["realized_out"] += proceeds - sell_cost
                p["qty_rem"] -= sell_qty
                p["tp_done"] = True
                tp_hits += 1

            if p["exit_date"] == dstr:
                _close_pos(p, p["exit_price"], dstr)
            else:
                still_open.append(p)
        open_pos = still_open

        # 3. EOD mark-to-market equity & drawdown
        end_eq = _mtm_equity()
        prev_end_eq = end_eq
        if end_eq > peak_eq:
            peak_eq = end_eq
        dd_pct = ((end_eq - peak_eq) / peak_eq) * 100.0 if peak_eq > 0 else 0.0
        if dd_pct < max_dd_pct:
            max_dd_pct = dd_pct
            max_dd_date = dstr

    # Close any remaining open positions at final bar MTM for clean final accounting
    final_dstr = trading_dates[-1].strftime("%Y-%m-%d")
    for p in list(open_pos):
        _close_pos(p, last_close.get(p["symbol"], p["entry_price"]), final_dstr)
    open_pos.clear()

    final_eq = cash
    monthly_equity[prev_m] = round(final_eq, 2)
    monthly_pnl[prev_m] = round(final_eq - prev_month_eq, 2)

    ct_df = pd.DataFrame(closed_trades)
    if not ct_df.empty:
        wins = ct_df[ct_df["pnl_inr"] > 0]
        losses = ct_df[ct_df["pnl_inr"] <= 0]
        gw = float(wins["pnl_inr"].sum())
        gl = abs(float(losses["pnl_inr"].sum()))
        pf = round(gw / gl, 2) if gl > 1e-6 else (99.9 if gw > 0 else 0.0)
        wr = round(len(wins) / len(ct_df) * 100.0, 1)
        avg_pct = round(float(ct_df["pnl_pct"].mean()), 2)
        apr_pnl = float(ct_df[ct_df["entry_month"] == "2026-04"]["pnl_inr"].sum())
        ex_apr_pnl = float(ct_df[ct_df["entry_month"] != "2026-04"]["pnl_inr"].sum())
    else:
        wins = losses = pd.DataFrame()
        pf = wr = avg_pct = apr_pnl = ex_apr_pnl = 0.0

    net_pnl = final_eq - capital
    return {
        "name": name,
        "end_equity": round(final_eq, 2),
        "net_pnl": round(net_pnl, 2),
        "roi_pct": round((net_pnl / capital) * 100.0, 2),
        "max_dd_pct": round(max_dd_pct, 2),
        "max_dd_date": max_dd_date,
        "executed": len(ct_df),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": wr,
        "avg_trade_pct": avg_pct,
        "pf": pf,
        "skipped_filter": skipped_filter,
        "skipped_slots": skipped_slots,
        "skipped_price": skipped_price,
        "tp_hits": tp_hits,
        "apr_pnl": round(apr_pnl, 2),
        "ex_apr_pnl": round(ex_apr_pnl, 2),
        "ex_apr_roi_pct": round((ex_apr_pnl / capital) * 100.0, 2),
        "monthly_pnl": monthly_pnl,
        "monthly_equity": monthly_equity,
        "max_slots_used": max_slots_used,
    }


# ------------------------- REPORT BUILDER -------------------------
def _calc_raw_stats(df: pd.DataFrame, col: str = "Net_Pct") -> dict[str, Any]:
    if df.empty:
        return {"count": 0, "win_rate": 0.0, "avg_net": 0.0, "pf": 0.0}
    wins = df[df[col] > 0]
    losses = df[df[col] <= 0]
    gw = float(wins[col].sum())
    gl = abs(float(losses[col].sum()))
    pf = round(gw / gl, 2) if gl > 1e-9 else (99.9 if gw > 0 else 0.0)
    return {
        "count": len(df),
        "win_rate": round(len(wins) / len(df) * 100.0, 1),
        "avg_net": round(float(df[col].mean()), 2),
        "pf": pf,
    }


def build_report(
    trades_df: pd.DataFrame,
    scenarios: list[dict[str, Any]],
    source_label: str,
    ok_count: int,
    failed_map: dict[str, str],
    start_dt: pd.Timestamp,
    end_dt: pd.Timestamp,
    warnings: list[str],
    run_ist: str,
) -> str:
    md: list[str] = []
    md.append(f"# 1-Year Portfolio Backtest v2 — Gap-Up & 9/15 EMA ({start_dt.strftime('%Y-%m-%d')} → {end_dt.strftime('%Y-%m-%d')})")
    md.append(
        f"**Run Time:** {run_ist} | **Universe:** {source_label} | **OK:** {ok_count} | **Failed:** {len(failed_map)}  \n"
        f"**Portfolio Config:** Capital **`₹{PORTFOLIO_CAPITAL:,.0f}`** | Max Slots **`{MAX_SLOTS}`** (`₹{PORTFOLIO_CAPITAL/max(MAX_SLOTS,1):,.0f}`/slot) | "
        f"Risk Cap **`{RISK_PER_TRADE_PCT:.1f}%`** (`₹{PORTFOLIO_CAPITAL*RISK_PER_TRADE_PCT/100:,.0f}`/trade) | "
        f"Cost **`{ROUND_TRIP_COST_PCT:.2f}%`** round-trip | Entry: `{ENTRY_MODE}`"
    )
    if warnings:
        md.append("\n> " + "  \n> ".join(warnings))

    if trades_df.empty:
        md.append("\n_No trades triggered in this window._")
        return "\n".join(md) + "\n"

    # 1. 6-Scenario 10-Slot Portfolio Comparison Table
    md.append(f"\n## 1. Realistic {MAX_SLOTS}-Slot Portfolio Showdown (₹{PORTFOLIO_CAPITAL:,.0f} Start)")
    md.append("| Scenario | Trades | Win% | End Capital | Net P&L | ROI% | Max DD% | PF | Ex-Apr P&L | Skipped (F/S/P)* |")
    md.append("|---|---|---|---|---|---|---|---|---|---|")
    for s in scenarios:
        md.append(
            f"| **{s['name']}** | {s['executed']} | {s['win_rate']:.1f}% | "
            f"₹{s['end_equity']:,.0f} | **₹{s['net_pnl']:+,.0f}** | **{s['roi_pct']:+.2f}%** | "
            f"{s['max_dd_pct']:.2f}% | {s['pf']} | ₹{s['ex_apr_pnl']:+,.0f} ({s['ex_apr_roi_pct']:+.1f}%) | "
            f"{s['skipped_filter']}/{s['skipped_slots']}/{s['skipped_price']} |"
        )
    md.append("_*Skipped = Filter / Slots Full / Share Price > Slot Budget (integer shares). "
              "TP partial exits filled on SL-first conservative bar order; SL lifted to breakeven next session._")

    best_s = max(scenarios, key=lambda x: x["roi_pct"])
    base_s = scenarios[0]
    p15_s = next((s for s in scenarios if f"+{PARTIAL_TP_1_PCT:.0f}%" in s["name"] and "Risk≤" in s["name"]), scenarios[-1])

    md.append(
        f"\n> **Key Readout:** Highest ROI = **`{best_s['name']}`** (`{best_s['roi_pct']:+.2f}%`, Max DD `{best_s['max_dd_pct']:.2f}%`). "
        f"Baseline Reel Rules = `{base_s['roi_pct']:+.2f}%` (Max DD `{base_s['max_dd_pct']:.2f}%`, Ex-Apr `{base_s['ex_apr_roi_pct']:+.1f}%`). "
        f"Guarded + {int(PARTIAL_EXIT_FRAC*100)}%@{PARTIAL_TP_1_PCT:.0f}% = `{p15_s['roi_pct']:+.2f}%` (Max DD `{p15_s['max_dd_pct']:.2f}%`, Ex-Apr `{p15_s['ex_apr_roi_pct']:+.1f}%`, TP Hits: `{p15_s['tp_hits']}`)."
    )

    # 2. Month-by-Month Portfolio P&L (Baseline vs Guarded + 50% @ +15%)
    md.append("\n## 2. Month-by-Month Realized/MTM Portfolio P&L (₹)")
    md.append(f"| Month | Baseline P&L (₹) | Baseline Eq (₹) | Guarded+{int(PARTIAL_EXIT_FRAC*100)}%@{PARTIAL_TP_1_PCT:.0f}% P&L (₹) | Guarded Eq (₹) |")
    md.append("|---|---|---|---|---|")
    all_months = sorted(set(base_s["monthly_pnl"].keys()) | set(p15_s["monthly_pnl"].keys()))
    for m in all_months:
        md.append(
            f"| **{m}** | ₹{base_s['monthly_pnl'].get(m, 0):+,.0f} | ₹{base_s['monthly_equity'].get(m, PORTFOLIO_CAPITAL):,.0f} | "
            f"₹{p15_s['monthly_pnl'].get(m, 0):+,.0f} | ₹{p15_s['monthly_equity'].get(m, PORTFOLIO_CAPITAL):,.0f} |"
        )

    # 3. Raw Unconstrained Grade & Exit-Method Comparison (All Signals)
    md.append("\n## 3. Signal Quality Breakdown (All Candidate Trades — Unconstrained)")
    md.append("| Segment | Trades | Win% | Avg Net% | PF |")
    md.append("|---|---|---|---|---|")
    segs = [
        (f"Grade A (Risk ≤ {MAX_INIT_RISK_PCT:.0f}% & VolX < {MAX_GAP_VOL_RATIO:.0f}x) — Rule 4",
         trades_df[trades_df["Grade"] == "A"], "Net_Pct"),
        (f"Grade A — 50% @ +{PARTIAL_TP_1_PCT:.0f}% + Trail",
         trades_df[trades_df["Grade"] == "A"], "P1_Net_Pct"),
        (f"Grade A — 50% @ +{PARTIAL_TP_2_PCT:.0f}% + Trail",
         trades_df[trades_df["Grade"] == "A"], "P2_Net_Pct"),
        (f"High Risk Only (Risk > {MAX_INIT_RISK_PCT:.0f}%)",
         trades_df[trades_df["Risk_Pct"] > MAX_INIT_RISK_PCT], "Net_Pct"),
        (f"Climax Vol Only (VolX ≥ {MAX_GAP_VOL_RATIO:.0f}x)",
         trades_df[trades_df["Gap_VolX"] >= MAX_GAP_VOL_RATIO], "Net_Pct"),
        ("All Trades — Rule 4 Full Exit", trades_df, "Net_Pct"),
        (f"All Trades — 50% @ +{PARTIAL_TP_1_PCT:.0f}% + Trail", trades_df, "P1_Net_Pct"),
        (f"All Trades — 50% @ +{PARTIAL_TP_2_PCT:.0f}% + Trail", trades_df, "P2_Net_Pct"),
    ]
    for lbl, sdf, col in segs:
        st = _calc_raw_stats(sdf, col)
        md.append(f"| {lbl} | {st['count']} | {st['win_rate']:.1f}% | {st['avg_net']:+.2f}% | {st['pf']} |")

    # 4. Top 15 Winners comparing Rule 4 vs 50% @ +15% vs 50% @ +20%
    md.append(f"\n## 4. Top 15 Winners — Rule 4 vs Partial Exit (+{PARTIAL_TP_1_PCT:.0f}% / +{PARTIAL_TP_2_PCT:.0f}%)")
    md.append(f"| Month | Grd | Symbol | Risk% | VolX | Max% | Rule4% | P{PARTIAL_TP_1_PCT:.0f}% | P{PARTIAL_TP_2_PCT:.0f}% |")
    md.append("|---|---|---|---|---|---|---|---|---|")
    for _, r in trades_df.sort_values("Net_Pct", ascending=False).head(15).iterrows():
        md.append(
            f"| {r['Month']} | {r['Grade']} | **{r['Symbol']}** | {r['Risk_Pct']}% | {r['Gap_VolX']}x | "
            f"+{r['Max_Gain_Pct']:.1f}% | {r['Net_Pct']:+.2f}% | {r['P1_Net_Pct']:+.2f}% | {r['P2_Net_Pct']:+.2f}% |"
        )

    # 5. Worst 10 Losers showing Grade / Skip status
    md.append("\n## 5. Worst 10 Losers — Did v3 Guards Catch Them?")
    md.append("| Month | Grd | Symbol | Risk% | VolX | Rule4% | Caught? |")
    md.append("|---|---|---|---|---|---|---|")
    for _, r in trades_df.sort_values("Net_Pct", ascending=True).head(10).iterrows():
        caught = "YES (Skipped)" if r["Grade"] != "A" else "NO (Grade A)"
        md.append(
            f"| {r['Month']} | {r['Grade']} | {r['Symbol']} | {r['Risk_Pct']}% | {r['Gap_VolX']}x | "
            f"{r['Net_Pct']:+.2f}% | **{caught}** |"
        )

    if failed_map:
        md.append(f"\n## Audit — Failed Symbols ({len(failed_map)})")
        md.append("Saved in `failed_backtest_symbols.csv`: " + ", ".join(sorted(failed_map.keys())[:30]))

    md.append(
        "\n> **Note:** Past simulated performance does not guarantee future results. "
        "DP charges on very small ₹10k delivery sells (~₹15.93/sell on Zerodha) can raise actual cost slightly above 0.30%. "
        "Backtest ignores circuit-lock fills and survivorship bias from current symbol lists."
    )
    return "\n".join(md) + "\n"


def main() -> None:
    run_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")
    symbols, n500_set, source_label, warnings = load_universe()
    print(f"Backtesting v2 across {len(symbols)} symbols from {source_label} ...")

    data_map, failed_map = download_all_with_retries(symbols)
    if not data_map:
        raise RuntimeError("Zero historical data downloaded from Yahoo Finance!")

    last_dates = pd.Series([df.index[-1] for df in data_map.values()])
    latest_market_date = last_dates.mode().iloc[0]
    end_dt = pd.Timestamp(END_DATE_ENV) if END_DATE_ENV else latest_market_date
    start_dt = pd.Timestamp(START_DATE_ENV) if START_DATE_ENV else (end_dt - pd.DateOffset(months=LOOKBACK_MONTHS)) + pd.Timedelta(days=1)

    # Master trading calendar from downloaded data
    all_idx = sorted({d for df in data_map.values() for d in df.index if start_dt <= d <= end_dt})

    all_trades: list[dict[str, Any]] = []
    for sym, raw_df in sorted(data_map.items()):
        all_trades.extend(backtest_symbol(sym, raw_df, sym in n500_set, start_dt, end_dt))

    trades_df = pd.DataFrame(all_trades)
    if not trades_df.empty:
        trades_df = trades_df.sort_values(["Month", "Entry_Date", "Net_Pct"], ascending=[True, True, False]).reset_index(drop=True)
    trades_df.to_csv(TRADES_CSV, index=False)

    # Build 6 realistic 10-slot portfolio scenarios
    tp1_lbl = f"{int(PARTIAL_EXIT_FRAC*100)}%@{PARTIAL_TP_1_PCT:.0f}%"
    tp2_lbl = f"{int(PARTIAL_EXIT_FRAC*100)}%@{PARTIAL_TP_2_PCT:.0f}%"
    scenarios = [
        simulate_portfolio("1. Baseline (No Filter, Rule 4)", trades_df, data_map, all_idx,
                           PORTFOLIO_CAPITAL, MAX_SLOTS, RISK_PER_TRADE_PCT, ROUND_TRIP_COST_PCT, mode="R4"),
        simulate_portfolio(f"2. Baseline + {tp1_lbl}", trades_df, data_map, all_idx,
                           PORTFOLIO_CAPITAL, MAX_SLOTS, RISK_PER_TRADE_PCT, ROUND_TRIP_COST_PCT, mode="P1"),
        simulate_portfolio(f"3. Risk≤{MAX_INIT_RISK_PCT:.0f}% (Rule 4)", trades_df, data_map, all_idx,
                           PORTFOLIO_CAPITAL, MAX_SLOTS, RISK_PER_TRADE_PCT, ROUND_TRIP_COST_PCT, mode="R4",
                           max_risk_pct=MAX_INIT_RISK_PCT),
        simulate_portfolio(f"4. Risk≤{MAX_INIT_RISK_PCT:.0f}% & VolX<{MAX_GAP_VOL_RATIO:.0f}x (Rule 4)", trades_df, data_map, all_idx,
                           PORTFOLIO_CAPITAL, MAX_SLOTS, RISK_PER_TRADE_PCT, ROUND_TRIP_COST_PCT, mode="R4",
                           max_risk_pct=MAX_INIT_RISK_PCT, max_vol_ratio=MAX_GAP_VOL_RATIO),
        simulate_portfolio(f"5. Risk≤{MAX_INIT_RISK_PCT:.0f}% & VolX<{MAX_GAP_VOL_RATIO:.0f}x + {tp1_lbl}", trades_df, data_map, all_idx,
                           PORTFOLIO_CAPITAL, MAX_SLOTS, RISK_PER_TRADE_PCT, ROUND_TRIP_COST_PCT, mode="P1",
                           max_risk_pct=MAX_INIT_RISK_PCT, max_vol_ratio=MAX_GAP_VOL_RATIO),
        simulate_portfolio(f"6. Risk≤{MAX_INIT_RISK_PCT:.0f}% & VolX<{MAX_GAP_VOL_RATIO:.0f}x + {tp2_lbl}", trades_df, data_map, all_idx,
                           PORTFOLIO_CAPITAL, MAX_SLOTS, RISK_PER_TRADE_PCT, ROUND_TRIP_COST_PCT, mode="P2",
                           max_risk_pct=MAX_INIT_RISK_PCT, max_vol_ratio=MAX_GAP_VOL_RATIO),
    ]

    scen_rows = [{k: v for k, v in s.items() if k not in ("monthly_pnl", "monthly_equity")} for s in scenarios]
    pd.DataFrame(scen_rows).to_csv(SCENARIOS_CSV, index=False)

    with FAILED_CSV.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Symbol", "Reason"])
        for sym, reason in sorted(failed_map.items()):
            w.writerow([sym, reason])

    report_text = build_report(trades_df, scenarios, source_label, len(data_map), failed_map, start_dt, end_dt, warnings, run_ist)
    REPORT_MD.write_text(report_text, encoding="utf-8")

    summary_file = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as sf:
            sf.write(report_text)

    for s in scenarios:
        print(f"{s['name']} -> ROI={s['roi_pct']:+.2f}% | MaxDD={s['max_dd_pct']:.2f}% | Trades={s['executed']} | ExApr={s['ex_apr_roi_pct']:+.1f}%")


if __name__ == "__main__":
    main()
