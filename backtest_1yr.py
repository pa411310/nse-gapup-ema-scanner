#!/usr/bin/env python3
"""
NSE Positive Gap-Up + 9/15 EMA Pullback — 1-Year Historical Backtester
Runs inside the existing nse-gapup-ema-scanner GitHub repository (reuses EQUITY_L.csv,
ind_nifty500list.csv, requirements.txt, and GitHub Issue notification).

Key Design Choices (No Look-Ahead Bias):
- Downloads 2y of daily OHLCV so EMA9/15/50/200 & 20d avg volume/turnover are warmed up
  even on Day 1 of the 12-month test window (e.g., Jan 2026).
- Universe: ALL_NSE (EQUITY_L.csv EQ series) or NIFTY500 (via SCAN_MODE env).
- Rule 1 (Gap-Up Trigger): Open >= +GAP_PCT% and Close >= +GAP_PCT% vs Prev Close
  (also passes MIN_PRICE & MIN_AVG_TURNOVER_LAKHS on gap day).
- Rule 2 (Pullback Window): Up to MAX_WAIT_DAYS trading days after gap-up; invalidated if
  Close < gap_low * 0.98.
- Rule 3 (Entry): Signal fires on EOD confirmation candle (bounce / cross-up off 9 or 15 EMA,
  matching gap_up_scanner.py v2). Default execution = NEXT trading day Open (ENTRY_MODE=NEXT_OPEN)
  because an EOD scanner can only be traded next morning. Skips if Next Open <= swing_low.
- Rule 4 (Exit & Trailing SL):
  * Initial SL = swing_low (lowest Low from gap day through signal day).
  * Each session after entry, check active SL against Open (gap-down exit at Open) and Low (exit at SL).
  * At EOD, if Close < EMA9, tighten trail_sl = max(trail_sl, today's Low) (ratchet up only).
  * Positions still open on final candle are marked-to-market as OPEN_EOD.
- Costs: Deducts ROUND_TRIP_COST_PCT (default 0.30% conservative delivery estimate covering
  FY 2026-27 STT 0.10% both sides, stamp duty, NSE ₹307/Cr fee, SEBI, GST, DP/brokerage).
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
SCAN_MODE = os.getenv("SCAN_MODE", "ALL_NSE").strip().upper()               # ALL_NSE or NIFTY500
GAP_PCT = float(os.getenv("GAP_PCT", "5.0"))                                # % open & close vs prev close
EMA_TOLERANCE_PCT = float(os.getenv("EMA_TOLERANCE_PCT", "1.5"))
MAX_WAIT_DAYS = int(os.getenv("MAX_WAIT_DAYS", "15"))                       # trading days to wait for pullback
MIN_GAP_VOL_RATIO = float(os.getenv("MIN_GAP_VOL_RATIO", "0.0"))            # 0.0 = exact reel rules; try 1.5
MIN_PRICE = float(os.getenv("MIN_PRICE", "20.0"))                           # ₹ min close on gap day
MIN_AVG_TURNOVER_LAKHS = float(os.getenv("MIN_AVG_TURNOVER_LAKHS", "50.0")) # ₹L 20d avg turnover on gap day
ENTRY_MODE = os.getenv("ENTRY_MODE", "NEXT_OPEN").strip().upper()           # NEXT_OPEN or SIGNAL_CLOSE
ROUND_TRIP_COST_PCT = float(os.getenv("ROUND_TRIP_COST_PCT", "0.30"))       # % total buy+sell charges
START_DATE_ENV = os.getenv("START_DATE", "").strip()                        # YYYY-MM-DD (optional)
END_DATE_ENV = os.getenv("END_DATE", "").strip()                            # YYYY-MM-DD (optional)
LOOKBACK_MONTHS = int(os.getenv("LOOKBACK_MONTHS", "12"))

BASE_DIR = Path(__file__).resolve().parent
LOCAL_N500_CSV = BASE_DIR / "ind_nifty500list.csv"
LOCAL_EQUITY_CSV = BASE_DIR / "EQUITY_L.csv"
TRADES_CSV = BASE_DIR / "backtest_1yr_trades.csv"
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

    # Load Nifty 500 for tagging & fallback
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

    # ALL_NSE: prefer local repo EQUITY_L.csv first (reliable on cloud IPs), else live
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


# ------------------------- INDICATORS & BACKTEST ENGINE -------------------------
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


def backtest_symbol(
    symbol: str,
    raw_df: pd.DataFrame,
    is_n500: bool,
    start_dt: pd.Timestamp,
    end_dt: pd.Timestamp,
) -> list[dict[str, Any]]:
    """
    Simulates Positive Gap-Up Pullback (9/15 EMA) sequentially on one stock with NO look-ahead bias.
    Only one active setup/position per symbol at a time.
    """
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
    ema50 = df["EMA_50"].to_numpy(dtype=float)
    ema200 = df["EMA_200"].to_numpy(dtype=float)
    volr = df["Vol_Ratio"].to_numpy(dtype=float)
    turn20 = df["Turnover_20d"].to_numpy(dtype=float)

    tol = EMA_TOLERANCE_PCT / 100.0
    min_turnover_inr = MIN_AVG_TURNOVER_LAKHS * 100_000.0
    n = len(df)
    trades: list[dict[str, Any]] = []

    i = 20  # warm-up floor
    while i < n:
        dt = dates[i]
        if dt > end_dt:
            break
        if dt < start_dt:
            i += 1
            continue

        # Rule 1: Gap-up trigger on day i (must pass liquidity & optional vol filter)
        tv = 0.0 if pd.isna(turn20[i]) else turn20[i]
        vr = 0.0 if pd.isna(volr[i]) else volr[i]
        is_gap_day = (
            gap[i] >= GAP_PCT
            and gain[i] >= GAP_PCT
            and cls[i] >= MIN_PRICE
            and tv >= min_turnover_inr
            and (MIN_GAP_VOL_RATIO <= 0 or vr >= MIN_GAP_VOL_RATIO)
        )
        if not is_gap_day:
            i += 1
            continue

        gap_idx = i
        gap_date = dates[gap_idx]
        gap_low = low[gap_idx]
        gap_open_pct = gap[gap_idx]
        gap_close_pct = gain[gap_idx]
        gap_vol_ratio = vr
        swing_low = gap_low

        # Rule 2 & 3: Search pullback window [gap_idx + 1, gap_idx + MAX_WAIT_DAYS]
        entered = False
        j = gap_idx + 1
        while j < n and (j - gap_idx) <= MAX_WAIT_DAYS and dates[j] <= end_dt:
            swing_low = min(swing_low, low[j])

            # Invalidated before entry if gap low breaks by >2%
            if cls[j] < gap_low * 0.98:
                break

            # Do not treat a fresh close-below-9EMA day as bounce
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
                    # Determine execution bar & entry price (strictly no look-ahead)
                    if ENTRY_MODE == "SIGNAL_CLOSE":
                        entry_idx = j
                        entry_price = cls[j]
                    else:
                        if j + 1 >= n or dates[j + 1] > end_dt:
                            break  # signal on final bar — cannot enter next open yet
                        entry_idx = j + 1
                        entry_price = opn[entry_idx]

                    # Skip if overnight gap-down opens already at/below swing_low SL
                    initial_sl = swing_low
                    if entry_price <= initial_sl:
                        break

                    tags = []
                    if cross_up_9:
                        tags.append("CROSS↑9")
                    elif touch_9:
                        tags.append("NEAR9")
                    if cross_up_15:
                        tags.append("CROSS↑15")
                    elif touch_15:
                        tags.append("NEAR15")
                    entry_tag = "+".join(tags)

                    # Rule 4: Hold & trail SL to candle low once daily close < EMA9
                    trail_sl: float | None = None
                    exit_idx = entry_idx
                    exit_price = cls[entry_idx]
                    exit_reason = "OPEN_EOD"
                    max_high = entry_price

                    # Check intraday range on entry bar itself (for NEXT_OPEN)
                    if ENTRY_MODE != "SIGNAL_CLOSE":
                        max_high = max(max_high, hig[entry_idx])
                        if low[entry_idx] <= initial_sl:
                            exit_idx = entry_idx
                            exit_price = initial_sl
                            exit_reason = "SWING_SL"
                        elif cls[entry_idx] < ema9[entry_idx]:
                            trail_sl = low[entry_idx]

                    if exit_reason == "OPEN_EOD":
                        k = entry_idx + 1
                        last_valid = entry_idx
                        while k < n and dates[k] <= end_dt:
                            last_valid = k
                            active_sl = initial_sl if trail_sl is None else max(initial_sl, trail_sl)
                            sl_label = "SWING_SL" if (trail_sl is None or initial_sl >= trail_sl) else "EMA9_TRAIL"

                            if opn[k] <= active_sl:
                                exit_idx = k
                                exit_price = opn[k]
                                exit_reason = sl_label
                                break
                            if low[k] <= active_sl:
                                exit_idx = k
                                exit_price = active_sl
                                exit_reason = sl_label
                                break

                            max_high = max(max_high, hig[k])
                            # EOD Rule 4 update: close below 9 EMA -> ratchet trail SL to candle's low
                            if cls[k] < ema9[k]:
                                trail_sl = low[k] if trail_sl is None else max(trail_sl, low[k])
                            k += 1

                        if exit_reason == "OPEN_EOD":
                            exit_idx = last_valid
                            exit_price = cls[last_valid]

                    gross_pct = ((exit_price - entry_price) / entry_price) * 100.0
                    net_pct = gross_pct - ROUND_TRIP_COST_PCT
                    max_gain_pct = ((max_high - entry_price) / entry_price) * 100.0
                    risk_pct = ((entry_price - initial_sl) / entry_price) * 100.0
                    hold_days = int((dates[exit_idx] - dates[entry_idx]).days)
                    above_200 = (len(df) >= 200 and not pd.isna(ema200[j]) and cls[j] > ema200[j])

                    trades.append({
                        "Month": dates[entry_idx].strftime("%Y-%m"),
                        "Gap_Month": gap_date.strftime("%Y-%m"),
                        "Symbol": symbol,
                        "List": "N500" if is_n500 else "Other",
                        "Gap_Date": gap_date.strftime("%Y-%m-%d"),
                        "Gap_Open_Pct": round(gap_open_pct, 2),
                        "Gap_Close_Pct": round(gap_close_pct, 2),
                        "Gap_VolX": round(gap_vol_ratio, 2),
                        "Signal_Date": dates[j].strftime("%Y-%m-%d"),
                        "Entry_Date": dates[entry_idx].strftime("%Y-%m-%d"),
                        "Entry_Tag": entry_tag,
                        "Above_EMA200": "Y" if above_200 else "N",
                        "Entry_Price": round(entry_price, 2),
                        "Init_SL": round(initial_sl, 2),
                        "Risk_Pct": round(risk_pct, 2),
                        "Exit_Date": dates[exit_idx].strftime("%Y-%m-%d"),
                        "Exit_Price": round(exit_price, 2),
                        "Exit_Reason": exit_reason,
                        "Hold_Days": hold_days,
                        "Max_Gain_Pct": round(max_gain_pct, 2),
                        "Gross_Pct": round(gross_pct, 2),
                        "Net_Pct": round(net_pct, 2),
                        "EMA50_at_Sig": round(ema50[j], 2) if not pd.isna(ema50[j]) else None,
                    })

                    # Continue scanning only AFTER exit date (no overlapping duplicate positions)
                    i = exit_idx + 1
                    entered = True
                    break

            j += 1

        if not entered:
            i = max(j, gap_idx + 1)

    return trades


# ------------------------- REPORTING -------------------------
def _calc_stats(df: pd.DataFrame) -> dict[str, Any]:
    if df.empty:
        return {
            "count": 0, "wins": 0, "losses": 0, "win_rate": 0.0,
            "avg_net": 0.0, "sum_net": 0.0, "avg_max": 0.0,
            "avg_win": 0.0, "avg_loss": 0.0, "pf": 0.0, "avg_hold": 0.0,
        }
    wins = df[df["Net_Pct"] > 0]
    losses = df[df["Net_Pct"] <= 0]
    gross_win = float(wins["Net_Pct"].sum())
    gross_loss = abs(float(losses["Net_Pct"].sum()))
    pf = round(gross_win / gross_loss, 2) if gross_loss > 1e-9 else (99.9 if gross_win > 0 else 0.0)
    return {
        "count": int(len(df)),
        "wins": int(len(wins)),
        "losses": int(len(losses)),
        "win_rate": round(len(wins) / len(df) * 100.0, 1),
        "avg_net": round(float(df["Net_Pct"].mean()), 2),
        "sum_net": round(float(df["Net_Pct"].sum()), 2),
        "avg_max": round(float(df["Max_Gain_Pct"].mean()), 2),
        "avg_win": round(float(wins["Net_Pct"].mean()), 2) if not wins.empty else 0.0,
        "avg_loss": round(float(losses["Net_Pct"].mean()), 2) if not losses.empty else 0.0,
        "pf": pf,
        "avg_hold": round(float(df["Hold_Days"].mean()), 1),
    }


def _month_range(start_dt: pd.Timestamp, end_dt: pd.Timestamp) -> list[str]:
    periods = pd.period_range(start=start_dt.to_period("M"), end=end_dt.to_period("M"), freq="M")
    return [str(p) for p in periods]


def build_report(
    trades_df: pd.DataFrame,
    source_label: str,
    ok_count: int,
    failed_map: dict[str, str],
    start_dt: pd.Timestamp,
    end_dt: pd.Timestamp,
    warnings: list[str],
    run_ist: str,
) -> str:
    md: list[str] = []
    md.append(f"# 1-Year Backtest Report — Positive Gap-Up & 9/15 EMA ({start_dt.strftime('%Y-%m-%d')} → {end_dt.strftime('%Y-%m-%d')})")
    md.append(
        f"**Run Time:** {run_ist} | **Universe:** {source_label} | **OK:** {ok_count} | "
        f"**Failed:** {len(failed_map)} | **Entry:** `{ENTRY_MODE}` | **Cost:** `{ROUND_TRIP_COST_PCT:.2f}%` round-trip"
    )
    md.append(
        f"**Rules:** Gap Open & Close `>= +{GAP_PCT:.1f}%` | Price `>= ₹{MIN_PRICE:.0f}` | "
        f"Turnover `>= ₹{MIN_AVG_TURNOVER_LAKHS:.0f}L` | Min Gap VolX `>= {MIN_GAP_VOL_RATIO:.1f}x` | "
        f"Wait `<= {MAX_WAIT_DAYS}d` | EMA Tol `±{EMA_TOLERANCE_PCT:.1f}%` | Exit: Rule 4 (9 EMA trail SL) / Swing SL"
    )
    if warnings:
        md.append("\n> " + "  \n> ".join(warnings))

    if trades_df.empty:
        md.append("\n_No trades triggered in this window with current filters._")
        return "\n".join(md) + "\n"

    all_s = _calc_stats(trades_df)
    closed_df = trades_df[trades_df["Exit_Reason"] != "OPEN_EOD"]
    open_cnt = int((trades_df["Exit_Reason"] == "OPEN_EOD").sum())
    best_row = trades_df.loc[trades_df["Net_Pct"].idxmax()]
    worst_row = trades_df.loc[trades_df["Net_Pct"].idxmin()]

    md.append("\n## Overall 1-Year Summary")
    md.append("| Metric | Value |")
    md.append("|---|---|")
    md.append(f"| Total Trades (Closed / Open EOD) | **{all_s['count']}** ({len(closed_df)} / {open_cnt}) |")
    md.append(f"| Wins / Losses | {all_s['wins']} / {all_s['losses']} |")
    md.append(f"| Win Rate | **{all_s['win_rate']:.1f}%** |")
    md.append(f"| Avg Net Return / Trade | **{all_s['avg_net']:+.2f}%** |")
    md.append(f"| Avg Max Move (peak vs actual!) | **+{all_s['avg_max']:.2f}%** (Avg Win `{all_s['avg_win']:+.2f}%` / Avg Loss `{all_s['avg_loss']:+.2f}%`) |")
    md.append(f"| Profit Factor | **{all_s['pf']}** |")
    md.append(f"| Avg Holding Period | {all_s['avg_hold']} calendar days |")
    md.append(f"| Sum of Net Trade Returns* | `{all_s['sum_net']:+.2f}%` (*uncompounded, not portfolio CAGR) |")
    md.append(f"| Best Trade | **{best_row['Symbol']}** ({best_row['Entry_Date']}) `{best_row['Net_Pct']:+.2f}%` (Max `+{best_row['Max_Gain_Pct']:.1f}%`) |")
    md.append(f"| Worst Trade | **{worst_row['Symbol']}** ({worst_row['Entry_Date']}) `{worst_row['Net_Pct']:+.2f}%` |")

    # Filter comparisons (real insight for tuning!)
    md.append("\n## Quick Filter Comparison (What Actually Worked?)")
    md.append("| Segment | Trades | Win% | Avg Net% | Profit Factor | Avg Max% |")
    md.append("|---|---|---|---|---|---|")
    segments = [
        ("Nifty 500 only", trades_df[trades_df["List"] == "N500"]),
        ("Other EQ stocks", trades_df[trades_df["List"] == "Other"]),
        ("Gap VolX >= 1.5x", trades_df[trades_df["Gap_VolX"] >= 1.5]),
        ("Gap VolX < 1.5x", trades_df[trades_df["Gap_VolX"] < 1.5]),
        ("Above 200 EMA at entry", trades_df[trades_df["Above_EMA200"] == "Y"]),
        ("Below 200 EMA at entry", trades_df[trades_df["Above_EMA200"] == "N"]),
        ("Exit: EMA9_TRAIL", trades_df[trades_df["Exit_Reason"] == "EMA9_TRAIL"]),
        ("Exit: SWING_SL", trades_df[trades_df["Exit_Reason"] == "SWING_SL"]),
    ]
    for label, sdf in segments:
        s = _calc_stats(sdf)
        md.append(f"| {label} | {s['count']} | {s['win_rate']:.1f}% | {s['avg_net']:+.2f}% | {s['pf']} | +{s['avg_max']:.2f}% |")

    # Month-by-Month Summary
    md.append("\n## Month-by-Month Summary (by Entry Month)")
    md.append("| Month | Trades | Wins | Losses | Win% | Avg Net% | Sum Net% | Best Stock | Worst Stock |")
    md.append("|---|---|---|---|---|---|---|---|---|")
    months = _month_range(start_dt, end_dt)
    for m in months:
        mdf = trades_df[trades_df["Month"] == m]
        if mdf.empty:
            md.append(f"| {m} | 0 | 0 | 0 | - | - | - | - | - |")
            continue
        ms = _calc_stats(mdf)
        b = mdf.loc[mdf["Net_Pct"].idxmax()]
        w = mdf.loc[mdf["Net_Pct"].idxmin()]
        md.append(
            f"| **{m}** | {ms['count']} | {ms['wins']} | {ms['losses']} | {ms['win_rate']:.1f}% | "
            f"{ms['avg_net']:+.2f}% | {ms['sum_net']:+.2f}% | "
            f"{b['Symbol']} ({b['Net_Pct']:+.1f}%) | {w['Symbol']} ({w['Net_Pct']:+.1f}%) |"
        )

    # Top 20 Winners & Worst 10 Losers overall
    md.append("\n## Top 20 Winners (Full Year)")
    md.append("| Month | Symbol | List | GapDate | EntryDate | ExitDate | Max% | Net% | VolX | Reason |")
    md.append("|---|---|---|---|---|---|---|---|---|---|")
    for _, r in trades_df.sort_values("Net_Pct", ascending=False).head(20).iterrows():
        md.append(
            f"| {r['Month']} | **{r['Symbol']}** | {r['List']} | {r['Gap_Date']} | {r['Entry_Date']} | "
            f"{r['Exit_Date']} | +{r['Max_Gain_Pct']:.1f}% | **{r['Net_Pct']:+.2f}%** | {r['Gap_VolX']}x | {r['Exit_Reason']} |"
        )

    md.append("\n## Worst 10 Losers (Full Year)")
    md.append("| Month | Symbol | List | EntryDate | ExitDate | InitRisk% | Net% | VolX | Reason |")
    md.append("|---|---|---|---|---|---|---|---|---|")
    for _, r in trades_df.sort_values("Net_Pct", ascending=True).head(10).iterrows():
        md.append(
            f"| {r['Month']} | {r['Symbol']} | {r['List']} | {r['Entry_Date']} | {r['Exit_Date']} | "
            f"{r['Risk_Pct']:.1f}% | {r['Net_Pct']:+.2f}% | {r['Gap_VolX']}x | {r['Exit_Reason']} |"
        )

    # Month-by-Month Stock List (Top 15 per month in MD; ALL rows in backtest_1yr_trades.csv)
    md.append("\n## Stock List by Month (Top 15 Net% per month — full list in `backtest_1yr_trades.csv`)")
    for m in months:
        mdf = trades_df[trades_df["Month"] == m].sort_values("Net_Pct", ascending=False)
        md.append(f"\n### {m} ({len(mdf)} trades)")
        if mdf.empty:
            md.append("_No trades._")
            continue
        md.append("| Symbol | List | GapDate | Gap% | Entry | Price | Exit | ExitPx | Max% | Net% | Reason |")
        md.append("|---|---|---|---|---|---|---|---|---|---|---|")
        for _, r in mdf.head(15).iterrows():
            md.append(
                f"| {r['Symbol']} | {r['List']} | {r['Gap_Date']} | +{r['Gap_Open_Pct']:.1f}% | "
                f"{r['Entry_Date']} | {r['Entry_Price']} | {r['Exit_Date']} | {r['Exit_Price']} | "
                f"+{r['Max_Gain_Pct']:.1f}% | **{r['Net_Pct']:+.2f}%** | {r['Exit_Reason']} |"
            )
        if len(mdf) > 15:
            md.append(f"_… +{len(mdf) - 15} more trades in `backtest_1yr_trades.csv`._")

    if failed_map:
        md.append(f"\n## Audit — Failed Symbols ({len(failed_map)})")
        md.append("Saved in `failed_backtest_symbols.csv`. First 30: " + ", ".join(sorted(failed_map.keys())[:30]))

    md.append(
        "\n> **Note:** Past simulated performance does not guarantee future results. "
        "Backtest ignores circuit-limit lock fills, exact intraday order of High/Low when SL isn't breached at Open, "
        "corporate splits if unadjusted by Yahoo, and survivorship bias from using today's `EQUITY_L.csv`."
    )
    return "\n".join(md) + "\n"


def main() -> None:
    run_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")
    symbols, n500_set, source_label, warnings = load_universe()
    print(f"Backtesting {len(symbols)} symbols from {source_label} ...")

    data_map, failed_map = download_all_with_retries(symbols)
    if not data_map:
        raise RuntimeError("Zero historical data downloaded from Yahoo Finance!")

    last_dates = pd.Series([df.index[-1] for df in data_map.values()])
    latest_market_date = last_dates.mode().iloc[0]

    end_dt = pd.Timestamp(END_DATE_ENV) if END_DATE_ENV else latest_market_date
    if START_DATE_ENV:
        start_dt = pd.Timestamp(START_DATE_ENV)
    else:
        start_dt = (end_dt - pd.DateOffset(months=LOOKBACK_MONTHS)) + pd.Timedelta(days=1)

    print(f"Test window: {start_dt.strftime('%Y-%m-%d')} -> {end_dt.strftime('%Y-%m-%d')}")

    all_trades: list[dict[str, Any]] = []
    for sym, raw_df in sorted(data_map.items()):
        sym_trades = backtest_symbol(sym, raw_df, sym in n500_set, start_dt, end_dt)
        all_trades.extend(sym_trades)

    trades_df = pd.DataFrame(all_trades)
    if not trades_df.empty:
        trades_df = trades_df.sort_values(["Month", "Entry_Date", "Net_Pct"], ascending=[True, True, False]).reset_index(drop=True)
        trades_df.to_csv(TRADES_CSV, index=False)
    else:
        pd.DataFrame(columns=["Month", "Symbol", "Gap_Date", "Entry_Date", "Exit_Date", "Net_Pct"]).to_csv(TRADES_CSV, index=False)

    with FAILED_CSV.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Symbol", "Reason"])
        for sym, reason in sorted(failed_map.items()):
            w.writerow([sym, reason])

    report_text = build_report(trades_df, source_label, len(data_map), failed_map, start_dt, end_dt, warnings, run_ist)
    REPORT_MD.write_text(report_text, encoding="utf-8")

    summary_file = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as sf:
            sf.write(report_text)

    s = _calc_stats(trades_df)
    print(f"DONE! OK={len(data_map)} Failed={len(failed_map)} Trades={s['count']} Win%={s['win_rate']} AvgNet%={s['avg_net']} PF={s['pf']}")


if __name__ == "__main__":
    main()
