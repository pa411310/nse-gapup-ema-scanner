#!/usr/bin/env python3
"""NSE Gap-Up + 9/15 EMA Scanner (v6: Simple 2-Group + Reason Engine)."""
from __future__ import annotations

import csv, io, json, os, re, time, urllib.parse, xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import pandas as pd
import requests
import yfinance as yf

try:
    from curl_cffi import requests as cffi_requests  # type: ignore
    HAS_CURL_CFFI = True
except Exception:
    cffi_requests = None
    HAS_CURL_CFFI = False

# -- CONFIG (override via env) --
SCAN_MODE = os.getenv("SCAN_MODE", "ALL_NSE").strip().upper()
GAP_PCT = float(os.getenv("GAP_PCT", "5.0"))
EMA_TOLERANCE_PCT = float(os.getenv("EMA_TOLERANCE_PCT", "1.5"))
MAX_TRACK_DAYS = int(os.getenv("MAX_TRACK_DAYS", "25"))
ENABLE_N500_EMA_CROSS = os.getenv("ENABLE_N500_EMA_CROSS", "true").strip().lower() == "true"
MIN_PRICE = float(os.getenv("MIN_PRICE", "20.0"))
MIN_AVG_TURNOVER_LAKHS = float(os.getenv("MIN_AVG_TURNOVER_LAKHS", "50.0"))

MAX_INIT_RISK_PCT = float(os.getenv("MAX_INIT_RISK_PCT", "8.0"))
CLIMAX_VOL_RATIO = float(os.getenv("CLIMAX_VOL_RATIO", "7.0"))
STRICT_SKIP_HIGH_RISK = os.getenv("STRICT_SKIP_HIGH_RISK", "false").strip().lower() == "true"
PORTFOLIO_CAPITAL = float(os.getenv("PORTFOLIO_CAPITAL", "100000.0"))
MAX_SLOTS = int(os.getenv("MAX_SLOTS", "10"))
RISK_PER_TRADE_PCT = float(os.getenv("RISK_PER_TRADE_PCT", "1.0"))

ENABLE_NSE_FILINGS = os.getenv("ENABLE_NSE_FILINGS", "true").strip().lower() == "true"
ENABLE_YF_CALENDAR = os.getenv("ENABLE_YF_CALENDAR", "true").strip().lower() == "true"
MAX_NEWS_LOOKUPS = int(os.getenv("MAX_NEWS_LOOKUPS", "35"))
MAX_YF_CAL_LOOKUPS = int(os.getenv("MAX_YF_CAL_LOOKUPS", "35"))
NEWS_DAYS = int(os.getenv("NEWS_DAYS", "7"))
UPCOMING_DAYS = int(os.getenv("UPCOMING_DAYS", "45"))
MACRO_DAY_THRESHOLD = int(os.getenv("MACRO_DAY_THRESHOLD", "10"))
MAX_G1_DISPLAY = int(os.getenv("MAX_G1_DISPLAY", "15"))
MAX_G2_DISPLAY = int(os.getenv("MAX_G2_DISPLAY", "20"))
DRY_RUN = os.getenv("DRY_RUN", "false").strip().lower() == "true"

BASE_DIR = Path(__file__).resolve().parent
WATCHLIST_PATH = BASE_DIR / "watchlist.json"
REPORT_PATH = BASE_DIR / "REPORT.md"
DETAILS_PATH = BASE_DIR / "FULL_DETAILS.md"
META_JSON_PATH = BASE_DIR / "scan_meta.json"
FAILED_CSV_PATH = BASE_DIR / "failed_symbols.csv"
LOCAL_N500_CSV = BASE_DIR / "ind_nifty500list.csv"
LOCAL_EQUITY_CSV = BASE_DIR / "EQUITY_L.csv"
IST = timezone(timedelta(hours=5, minutes=30))

NSE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json,text/csv,text/plain,*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/companies-listing/corporate-filings-announcements",
}

RISK_ADVERSE_RE = re.compile(
    r"\b(?:sebi|penalty|penalties|show[- ]?cause|tax\s+demand|demand\s+notice|gst\s+order|gst\s+demand|"
    r"sebi\s+order|court\s+order|nclt\s+order|penalty\s+order|demand\s+order|adjudication\s+order|"
    r"income\s+tax|ed\s+raid|raids?|fraud|default(?:s|ed)?|insolvency|cirp|nclt|delisting|"
    r"downgrade[ds]?|net\s+loss|loss\s+widens|profit\s+(?:falls?|drops?|plunges?|slumps?|dips?|declines?)|"
    r"auditor\s+resign\w*|resignation\s+of\s+(?:auditor|cfo|ceo|md)|cautionary|fine[ds]?|suspend\w*|"
    r"pledge\s+invok\w*|ofs\b|floor\s+price|promoter\s+sells?|block\s+deal\s+sell|margin\s+contraction|"
    r"miss(?:es|ed)?\s+estimates?)\b", re.I,
)
ADVERSE_ORDER_RE = re.compile(
    r"\b(?:gst|sebi|court|nclt|tax|demand|penalty|show[- ]?cause|adjudication|restraint|liquidation)\s+(?:demand\s+)?orders?\b", re.I
)
RESULTS_OUT_RE = re.compile(
    r"\b(?:q[1-4]\s*(?:fy\d{2}|results?|earnings|update|business\s+update|numbers|turnover|revenue|pat)?|"
    r"h[12]\s*(?:fy\d{2}|results?|earnings)|(?:quarterly|half[- ]?yearly|annual|nine[- ]?month(?:ly)?|unaudited|audited)\s+(?:financial\s+)?results?|"
    r"financial\s+results?\b|earnings\b|net\s+profit\s+(?:jumps?|rises?|surges?|soars?|doubles?|up|grows?)|"
    r"pat\s+(?:jumps?|rises?|surges?|up|grows?|at\s+rs)|revenue\s+(?:jumps?|rises?|surges?|up|grows?|beats?)|"
    r"turnover\s+(?:jumps?|rises?|surges?|up|grows?)|beats?\s+estimates?|sales\s+(?:jump|rise|surge|up\s+\d))\b", re.I,
)
GOOD_NEWS_RE = re.compile(
    r"\b(?:(?:wins?|won|bags?|bagged|secures?|secured|receives?|received|lands?|awarded|clinches?)\b"
    r"(?![^\n]{0,45}\b(?:gst|sebi|court|nclt|tax|demand|penalty|show[- ]?cause|adjudication|restraint|liquidation)\s+(?:demand\s+)?orders?\b)"
    r".{0,55}\b(?:order|orders|contract|contracts|project|projects|deal|mandate|loa|loi|tender|l1|bid)|"
    r"order\s+win|order\s+worth|work\s+order|l-?1\s+bidder|order\s+book|usfda|us\s+fda|eir\b|"
    r"anda\s+approval|dcgi\s+approval|regulatory\s+approval|listing\s+approval|partnership|joint\s+venture|"
    r"\bjv\b|mou\b|agreement|collaboration|acquisition|acquires?|acquired|stake\s+buy|buys?\s+stake|"
    r"expansion|capex|new\s+plant|commission\w*|commercial\s+production|capacity\s+addition|demerger|turnaround|"
    r"upgrade[ds]?|outperform|buy\s+rating|target\s+(?:raised|hiked)|record\s+(?:revenue|profit|turnover|high|orders?)|"
    r"all[- ]?time\s+high|debt[- ]?free|redeems?\s+commercial\s+paper|credit\s+rating\s+upgrade|"
    r"allotment\s+of|preferential\s+issue|raises?\s+funds?|qip\s+success|fii\s+buy|bulk\s+deal\s+buy|"
    r"promoter\s+(?:buys?|increases?\s+stake))\b", re.I,
)
MEETING_CORP_RE = re.compile(
    r"\b(?:board\s+meeting|outcome\s+of\s+board\s+meeting|intimation\s+of\s+board\s+meeting|trading\s+window|"
    r"closure\s+of\s+trading\s+window|agm\b|egm\b|annual\s+general\s+meeting|extraordinary\s+general\s+meeting|"
    r"postal\s+ballot|record\s+date|ex[- ]?dividend|interim\s+dividend|final\s+dividend|dividend\b|"
    r"bonus\s+(?:issue|share)|stock\s+split|sub[- ]?division|buyback|rights\s+issue|investor\s+meet|"
    r"analyst\s+meet|earnings\s+call|conference\s+call)\b", re.I,
)
ROUTINE_FILING_RE = re.compile(
    r"^(?:certificate\s+under\s+reg(?:ulation)?\s*74|confirmation\s+certificate|statement\s+of\s+investor\s+complaints|"
    r"shareholding\s+pattern|loss\s+of\s+share\s+certificate|duplicate\s+share|newspaper\s+publication|"
    r"copy\s+of\s+newspaper|compliances?[- ]*reg|reconciliation\s+of\s+share|closure\s+of\s+register)\b", re.I,
)
FUTURE_CONSIDER_RE = re.compile(
    r"\b(?:to\s+consider|board\s+meeting\s+intimation|intimation\s+of\s+board\s+meeting|notice\s+of\s+board\s+meeting|trading\s+window)\b", re.I
)
UPCOMING_EVENT_TEXT_RE = re.compile(
    r"\b(?:board\s+meeting|trading\s+window|financial\s+results?|dividend|bonus|split|record\s+date|agm|egm|analyst\s+meet|investor\s+meet|earnings\s+call)\b", re.I
)
NOISE_TITLE_RE = re.compile(
    r"\bmarket\s+cap\s*[–—-]\s*(?:nse|bse):|share\s+price\s+today,\s*live\s+chart\s+and\s+news|"
    r"\)\s*[–—-]\s*stock\s+analysis$|stock\s+price,\s*quote,\s*history\s*&\s*news", re.I,
)
GENERIC_PREFIXES = {
    "tata", "bajaj", "adani", "birla", "jubilant", "hdfc", "icici", "kotak", "sbi", "axis",
    "mahindra", "hind", "hindustan", "indian", "india", "bharat", "national", "gujarat",
    "maharashtra", "karnataka", "punjab", "canara", "shree", "shri", "jai", "supreme",
    "advanced", "premier", "global", "century", "orient", "metro", "united", "general",
    "standard", "sterling", "royal", "golden", "silver", "diamond", "crown", "star", "super",
    "apex", "sigma", "alpha", "delta", "titan", "max", "sun", "hero", "godrej", "larsen",
    "tvs", "muthoot", "manappuram", "bank", "new", "first", "prime", "pacific", "atlantic",
    "universal", "associated", "modern", "dynamic", "eastern", "western", "northern",
    "southern", "central", "union", "state",
}
LEGAL_SUFFIX_RE = re.compile(r"\b(limited|ltd\.?|private|pvt\.?|company|co\.?|corporation|corp\.?|\(india\)|india)\b", re.I)
EMERGENCY_FALLBACK = [
    "RELIANCE", "TCS", "HDFCBANK", "ICICIBANK", "INFY", "ITC", "SBIN",
    "LT", "HAL", "EICHERMOT", "POLYCAB", "DIVISLAB", "JUBLINGREA", "BELRISE",
]

# -- HELPERS --
def _calc_sizing(cmp: float, sl: float) -> tuple[float, int]:
    if cmp <= 0:
        return 0.0, 0
    risk_ps = max(cmp - sl, 0.0)
    risk_pct = round((risk_ps / cmp) * 100.0, 2)
    slot_inr = PORTFOLIO_CAPITAL / max(MAX_SLOTS, 1)
    risk_inr = PORTFOLIO_CAPITAL * (RISK_PER_TRADE_PCT / 100.0)
    alloc = min(slot_inr, (risk_inr / risk_ps) * cmp) if risk_ps > 0 else slot_inr
    return risk_pct, int(alloc // cmp)

def _grade_setup(risk_pct: float, gap_vol: float | None) -> tuple[str, str]:
    flags = []
    if risk_pct > MAX_INIT_RISK_PCT:
        flags.append(f"WIDE_SL>{MAX_INIT_RISK_PCT:.0f}%")
    if gap_vol is not None and gap_vol >= CLIMAX_VOL_RATIO:
        flags.append(f"CLIMAX≥{CLIMAX_VOL_RATIO:.0f}x")
    return ("A", "CLEAN") if not flags else ("B", flags[0]) if len(flags) == 1 else ("C", "+".join(flags))

def _compact_text(text: str, max_len: int = 120) -> str:
    s = re.sub(r"\s+", " ", (text or "").replace("|", "/")).strip(" -–—;,.")
    return (s[: max_len - 1].rstrip() + "…") if len(s) > max_len else s

def _classify_reason(text: str, desc: str = "") -> tuple[str, int]:
    combined = f"{desc} {text}".strip()
    if not combined:
        return "NEWS", 0
    if desc and ROUTINE_FILING_RE.search(desc.strip()) and not (GOOD_NEWS_RE.search(text) or RESULTS_OUT_RE.search(text)):
        return "ROUTINE", 10
    is_future = bool(FUTURE_CONSIDER_RE.search(combined))
    has_risk = bool(RISK_ADVERSE_RE.search(combined))
    has_good = bool(GOOD_NEWS_RE.search(combined))
    has_res = bool(RESULTS_OUT_RE.search(combined)) and not is_future
    has_meet = bool(MEETING_CORP_RE.search(combined)) or is_future
    if has_risk and not (has_good and not ADVERSE_ORDER_RE.search(combined)):
        return "RISK/BAD NEWS", 88
    if has_res:
        return "RESULTS OUT", 95
    if has_good:
        return "GOOD NEWS", 90
    if has_meet:
        return "MEETING/CORP", 65
    return ("RISK/BAD NEWS", 75) if has_risk else ("NEWS", 40)

def _parse_any_date(raw: Any) -> date | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    s = str(raw).strip()
    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%d-%m-%Y", "%Y-%m-%d", "%d %b %Y"):
        try:
            return datetime.strptime(s[:11].strip(), fmt).date()
        except ValueError:
            pass
    try:
        return pd.to_datetime(s, dayfirst=True).date()
    except Exception:
        return None

def _build_nse_client() -> Any:
    if HAS_CURL_CFFI and cffi_requests is not None:
        try:
            s = cffi_requests.Session(impersonate="chrome")
            s.headers.update(NSE_HEADERS)
            s.get("https://www.nseindia.com", timeout=10)
            return s
        except Exception:
            pass
    s = requests.Session()
    s.headers.update(NSE_HEADERS)
    try:
        s.get("https://www.nseindia.com", timeout=10)
    except requests.RequestException:
        pass
    return s

def _safe_round(val: Any, ndigits: int = 2) -> float | None:
    return None if (val is None or pd.isna(val)) else round(float(val), ndigits)

def _fmt_price(val: Any) -> str:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return "-"
    num = float(val)
    return f"₹{num:,.0f}" if abs(num - round(num)) < 0.005 else f"₹{num:,.2f}"

def _fmt_date_nice(iso_date: str) -> str:
    try:
        return datetime.strptime(iso_date[:10], "%Y-%m-%d").strftime("%d %b %Y")
    except Exception:
        return iso_date

# -- UNIVERSE & WATCHLIST --
def _parse_symbol_csv(raw_bytes: bytes, eq_only: bool = False) -> tuple[list[str], dict[str, str]]:
    df = pd.read_csv(io.StringIO(raw_bytes.decode("utf-8-sig", errors="replace")))
    df.columns = [c.strip().upper() for c in df.columns]
    if "SYMBOL" not in df.columns:
        return [], {}
    name_col = next((c for c in ("NAME OF COMPANY", "COMPANY NAME") if c in df.columns), None)
    if eq_only and "SERIES" in df.columns:
        df = df[df["SERIES"].astype(str).str.strip().str.upper() == "EQ"]
    syms, names = [], {}
    for _, row in df.iterrows():
        sym = str(row["SYMBOL"]).strip().upper()
        if not sym or sym == "NAN":
            continue
        syms.append(sym)
        if name_col:
            cn = str(row[name_col]).strip()
            if cn and cn.upper() != "NAN":
                names[sym] = cn
    return sorted(set(syms)), names

def load_universe(watchlist: dict[str, Any]) -> tuple[list[str], set[str], dict[str, str], str, list[str]]:
    warnings, names, session = [], {}, _build_nse_client()
    n500_syms: list[str] = []
    for url in ("https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv",
                "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv"):
        try:
            r = session.get(url, timeout=15)
            if r.status_code == 200 and "Symbol" in r.text[:300]:
                s, nm = _parse_symbol_csv(r.content)
                if len(s) >= 400:
                    n500_syms = s; names.update(nm); break
        except Exception:
            pass
    if not n500_syms and LOCAL_N500_CSV.exists():
        n500_syms, nm = _parse_symbol_csv(LOCAL_N500_CSV.read_bytes())
        names.update(nm)
        if n500_syms:
            warnings.append("Live Nifty 500 CSV failed; used local ind_nifty500list.csv.")

    univ, label = [], ""
    if SCAN_MODE == "ALL_NSE":
        for url in ("https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv",
                    "https://archives.nseindia.com/content/equities/EQUITY_L.csv"):
            try:
                r = session.get(url, timeout=20)
                if r.status_code == 200 and "SYMBOL" in r.text[:300].upper():
                    s, em = _parse_symbol_csv(r.content, eq_only=True)
                    if len(s) >= 1000:
                        univ, label = s, f"ALL_NSE_EQ ({len(s)})"; names.update(em); break
            except Exception:
                pass
        if not univ and LOCAL_EQUITY_CSV.exists():
            s, em = _parse_symbol_csv(LOCAL_EQUITY_CSV.read_bytes(), eq_only=True)
            if s:
                univ, label = s, f"LOCAL_EQUITY_L ({len(s)})"; names.update(em)
                warnings.append("Live EQUITY_L.csv failed; used local EQUITY_L.csv.")
        if not univ and n500_syms:
            univ, label = n500_syms, f"NIFTY500_FALLBACK ({len(n500_syms)})"
            warnings.append("EQUITY_L.csv unavailable; fell back to Nifty 500.")
    elif n500_syms:
        univ, label = n500_syms, f"NIFTY500 ({len(n500_syms)})"

    if not univ:
        univ, label = list(EMERGENCY_FALLBACK), f"EMERGENCY_FALLBACK ({len(EMERGENCY_FALLBACK)})"
        warnings.append("CSV lists failed; used minimal fallback list.")

    extra = set(watchlist.get("stocks", {}).keys()) - set(univ)
    if extra:
        univ = sorted(set(univ) | extra)
    return sorted(set(univ)), set(n500_syms), names, label, warnings

def load_watchlist() -> dict[str, Any]:
    if WATCHLIST_PATH.exists():
        try:
            d = json.loads(WATCHLIST_PATH.read_text(encoding="utf-8"))
            if isinstance(d, dict) and isinstance(d.get("stocks"), dict):
                return d
        except (json.JSONDecodeError, OSError):
            pass
    return {"updated_at": "", "last_scan_date": "", "stocks": {}}

def save_watchlist(wl: dict[str, Any]) -> None:
    wl["updated_at"] = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")
    WATCHLIST_PATH.write_text(json.dumps(wl, indent=2, sort_keys=True), encoding="utf-8")

# -- YFINANCE 3-PASS DOWNLOAD --
def normalize_ohlcv(df: pd.DataFrame | None) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    out = df.copy()
    if isinstance(out.columns, pd.MultiIndex):
        out.columns = [c[0] if c[0] in ("Open", "High", "Low", "Close", "Volume") else c[-1] for c in out.columns]
    need = ["Open", "High", "Low", "Close", "Volume"]
    if not all(c in out.columns for c in need):
        return pd.DataFrame()
    out = out[need].dropna(subset=["Open", "High", "Low", "Close"]).copy()
    if out.empty:
        return pd.DataFrame()
    idx = pd.to_datetime(out.index)
    out.index = (idx.tz_localize(None) if getattr(idx, "tz", None) is not None else idx).normalize()
    out = out[~out.index.duplicated(keep="last")].sort_index()
    return out[(out["Open"] > 0) & (out["Close"] > 0) & (out["High"] > 0) & (out["Low"] > 0)]

def extract_ticker_df(raw: pd.DataFrame | None, ticker: str) -> pd.DataFrame:
    if raw is None or raw.empty:
        return pd.DataFrame()
    if isinstance(raw.columns, pd.MultiIndex):
        l0, l1 = set(raw.columns.get_level_values(0)), set(raw.columns.get_level_values(1))
        if ticker in l0:
            sub = raw[ticker]
        elif ticker in l1:
            sub = raw.xs(ticker, axis=1, level=1)
        elif len(l0) == 1 and "Close" in l1:
            sub = raw.droplevel(0, axis=1)
        elif len(l1) == 1 and "Close" in l0:
            sub = raw.droplevel(1, axis=1)
        else:
            return pd.DataFrame()
        return normalize_ohlcv(sub)
    return normalize_ohlcv(raw)

def _download_chunks(symbols: list[str], chunk_size: int, sleep_sec: float) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
    ok, failed = {}, {}
    for i in range(0, len(symbols), chunk_size):
        batch = symbols[i : i + chunk_size]
        tickers = [f"{s}.NS" for s in batch]
        try:
            raw = yf.download(
                tickers=tickers if len(tickers) > 1 else tickers[0], period="1y", interval="1d",
                group_by="ticker", auto_adjust=True, multi_level_index=True, threads=True, progress=False, timeout=25,
            )
            for sym, tkr in zip(batch, tickers):
                df = extract_ticker_df(raw, tkr)
                if df.empty or len(df) < 2:
                    failed[sym] = "empty_or_short_history"
                else:
                    ok[sym] = df
        except Exception as exc:
            for sym in batch:
                failed[sym] = f"batch_error:{type(exc).__name__}"
        if i + chunk_size < len(symbols):
            time.sleep(sleep_sec)
    return ok, failed

def download_all_with_retries(symbols: list[str]) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
    ok1, fail1 = _download_chunks(symbols, 50, 0.8)
    data = dict(ok1)
    rem, fail2 = sorted(fail1.keys()), {}
    if rem:
        ok2, fail2 = _download_chunks(rem, 10, 1.2)
        data.update(ok2)
        rem = sorted(fail2.keys())
    final_failed: dict[str, str] = {}
    for sym in rem:
        try:
            df = normalize_ohlcv(yf.Ticker(f"{sym}.NS").history(period="1y", interval="1d", auto_adjust=True, timeout=15))
            if df.empty or len(df) < 2:
                final_failed[sym] = fail2.get(sym, "empty_after_retry")
            else:
                data[sym] = df
        except Exception as exc:
            final_failed[sym] = f"single_error:{type(exc).__name__}"
        time.sleep(0.15)
    return data, final_failed

# -- SIGNAL ENGINE --
def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    d["Prev_Close"] = d["Close"].shift(1)
    d["Open_Gap_Pct"] = ((d["Open"] - d["Prev_Close"]) / d["Prev_Close"]) * 100.0
    d["Day_Gain_Pct"] = ((d["Close"] - d["Prev_Close"]) / d["Prev_Close"]) * 100.0
    for span in (9, 15, 20, 50, 200):
        d[f"EMA_{span}"] = d["Close"].ewm(span=span, adjust=False).mean()
    d["Vol_Avg20"] = d["Volume"].rolling(20, min_periods=5).mean()
    d["Vol_Ratio"] = d["Volume"] / d["Vol_Avg20"].replace(0, float("nan"))
    d["Turnover_20d"] = (d["Close"] * d["Volume"]).rolling(20, min_periods=1).mean()
    return d

def analyze_universe(
    data_map: dict[str, pd.DataFrame], n500_set: set[str], company_names: dict[str, str],
    watchlist: dict[str, Any], latest_dt: pd.Timestamp,
) -> tuple[dict[str, list[dict[str, Any]]], list[str], int, int]:
    alerts: dict[str, list[dict[str, Any]]] = {k: [] for k in (
        "fresh_gap_up", "ema_bounce", "ema_touch", "ema_exit", "gap_broken", "expired", "n500_ema_cross"
    )}
    stale, filtered, skipped_hr = [], 0, 0
    state = watchlist.setdefault("stocks", {})
    min_turn = MIN_AVG_TURNOVER_LAKHS * 100_000.0
    is_seed = len(state) == 0

    for sym, raw_df in sorted(data_map.items()):
        df = compute_indicators(raw_df)
        last_dt = df.index[-1]
        if last_dt < latest_dt:
            stale.append(f"{sym} ({last_dt.strftime('%Y-%m-%d')})")
            continue
        curr, prev = df.iloc[-1], df.iloc[-2]
        dt_str, is_n500, cname = last_dt.strftime("%Y-%m-%d"), sym in n500_set, company_names.get(sym, sym)
        cmp, opn, low, high = float(curr["Close"]), float(curr["Open"]), float(curr["Low"]), float(curr["High"])
        avg_turn = 0.0 if pd.isna(curr["Turnover_20d"]) else float(curr["Turnover_20d"])
        liquid = (cmp >= MIN_PRICE) and (avg_turn >= min_turn)
        if not liquid:
            filtered += 1
            if sym not in state:
                continue

        e9 = float(curr["EMA_9"]) if len(df) >= 9 else None
        e15 = float(curr["EMA_15"]) if len(df) >= 15 else None
        e20 = float(curr["EMA_20"]) if len(df) >= 20 else None
        e50 = float(curr["EMA_50"]) if len(df) >= 50 else None
        e200 = float(curr["EMA_200"]) if len(df) >= 200 else None
        pe9 = float(prev["EMA_9"]) if len(df) >= 10 else None
        pe15 = float(prev["EMA_15"]) if len(df) >= 16 else None
        volr = _safe_round(curr["Vol_Ratio"], 2)
        ogap, dgain = float(curr["Open_Gap_Pct"]), float(curr["Day_Gain_Pct"])
        cpos = 0.5 if (high - low) <= 1e-9 else (cmp - low) / (high - low)

        if is_seed and liquid and len(df) >= 3:
            lb = df.iloc[-min(11, len(df)) : -1]
            gd = lb[(lb["Open_Gap_Pct"] >= GAP_PCT) & (lb["Day_Gain_Pct"] >= GAP_PCT)]
            if not gd.empty:
                g, g_dt = gd.iloc[-1], gd.index[-1]
                post_g = df.loc[g_dt:]
                if cmp >= float(g["Low"]) * 0.98:
                    state[sym] = {
                        "gap_date": g_dt.strftime("%Y-%m-%d"), "gap_open_pct": round(float(g["Open_Gap_Pct"]), 2),
                        "gap_close_pct": round(float(g["Day_Gain_Pct"]), 2), "gap_low": round(float(g["Low"]), 2),
                        "gap_high": round(float(g["High"]), 2), "gap_vol_ratio": _safe_round(g["Vol_Ratio"], 2),
                        "gap_reason": "", "swing_low": round(float(post_g["Low"].min()), 2),
                        "status": "WATCH_PULLBACK", "days_tracked": int(len(post_g) - 1), "last_alert": {},
                    }

        # Group 1: Fresh Gap-Up (Rule 1)
        if liquid and ogap >= GAP_PCT and dgain >= GAP_PCT:
            prev_st = state.get(sym, {})
            la = prev_st.get("last_alert", {})
            keep_r = prev_st.get("gap_reason", "") if prev_st.get("gap_date") == dt_str else ""
            state[sym] = {
                "gap_date": dt_str, "gap_open_pct": round(ogap, 2), "gap_close_pct": round(dgain, 2),
                "gap_low": round(low, 2), "gap_high": round(high, 2), "gap_vol_ratio": volr,
                "gap_reason": keep_r, "swing_low": round(low, 2), "status": "WATCH_PULLBACK",
                "days_tracked": 0, "last_alert": {**la, "fresh_gap_up": dt_str},
            }
            if la.get("fresh_gap_up") != dt_str:
                g_risk = round(((cmp - low) / cmp) * 100.0, 2)
                climax = volr is not None and volr >= CLIMAX_VOL_RATIO
                fp = ([f"CLIMAX≥{CLIMAX_VOL_RATIO:.0f}x"] if climax else []) + ([f"WIDE_BAR>{MAX_INIT_RISK_PCT:.0f}%"] if g_risk > MAX_INIT_RISK_PCT else [])
                alerts["fresh_gap_up"].append({
                    "symbol": sym, "company": cname, "n500": is_n500, "date": dt_str,
                    "cmp": round(cmp, 2), "open_gap_pct": round(ogap, 2), "day_gain_pct": round(dgain, 2),
                    "gap_low": round(low, 2), "gap_risk_pct": g_risk, "vol_ratio": volr,
                    "is_climax": climax, "flag": "+".join(fp) if fp else "CLEAN",
                    "ema9": _safe_round(e9), "ema15": _safe_round(e15), "ema20": _safe_round(e20),
                    "ema50": _safe_round(e50), "ema200": _safe_round(e200), "saved_gap_reason": keep_r,
                })
            continue

        # Group 2 & Exit checks on tracked gap-ups
        if sym in state:
            st = state[sym]
            g_dt = pd.Timestamp(st["gap_date"])
            if g_dt in df.index:
                post = df.loc[g_dt:]
                days_t, swing_low = int(len(post) - 1), float(post["Low"].min())
                if st.get("gap_vol_ratio") is None:
                    st["gap_vol_ratio"] = _safe_round(df.loc[g_dt, "Vol_Ratio"], 2)
            else:
                days_t, swing_low = int(st.get("days_tracked", 0)) + 1, min(float(st.get("swing_low", low)), low)
            gvr = st.get("gap_vol_ratio")
            st["days_tracked"], st["swing_low"] = days_t, round(swing_low, 2)
            la, gap_low = st.setdefault("last_alert", {}), float(st["gap_low"])

            if days_t > MAX_TRACK_DAYS:
                alerts["expired"].append({"symbol": sym, "n500": is_n500, "gap_date": st["gap_date"], "days_tracked": days_t, "cmp": round(cmp, 2)})
                del state[sym]; continue
            if cmp < gap_low * 0.98:
                alerts["gap_broken"].append({"symbol": sym, "company": cname, "n500": is_n500, "date": dt_str, "gap_date": st["gap_date"], "gap_low": round(gap_low, 2), "cmp": round(cmp, 2), "day_gain_pct": round(dgain, 2)})
                del state[sym]; continue

            cross_dn9 = (e9 is not None and pe9 is not None and float(prev["Close"]) >= pe9 and cmp < e9)
            if cross_dn9 and la.get("ema_exit") != dt_str:
                la["ema_exit"] = dt_str
                alerts["ema_exit"].append({
                    "symbol": sym, "company": cname, "n500": is_n500, "date": dt_str, "gap_date": st["gap_date"],
                    "cmp": round(cmp, 2), "ema9": round(e9, 2), "trail_sl": round(low, 2),
                    "day_gain_pct": round(dgain, 2), "saved_gap_reason": st.get("gap_reason", ""),
                })

            if liquid and (not cross_dn9) and e9 is not None and e15 is not None and days_t >= 1:
                tol = EMA_TOLERANCE_PCT / 100.0
                t9, t15 = (low <= e9 * (1 + tol) and cmp >= e9 * (1 - tol)), (low <= e15 * (1 + tol) and cmp >= e15 * (1 - tol))
                cu9 = pe9 is not None and float(prev["Close"]) <= pe9 and cmp > e9
                cu15 = pe15 is not None and float(prev["Close"]) <= pe15 and cmp > e15
                bounce = (cmp > opn) and (cpos >= 0.65) and (cmp >= e9 or cu15)
                if (cu9 or cu15 or t9 or t15) and cmp >= e15 * (1 - tol):
                    risk_pct, est_qty = _calc_sizing(cmp, swing_low)
                    grd, flag = _grade_setup(risk_pct, gvr)
                    if STRICT_SKIP_HIGH_RISK and risk_pct > MAX_INIT_RISK_PCT:
                        skipped_hr += 1; continue
                    tags = (["CROSS↑9EMA"] if cu9 else ["NEAR_9EMA"] if t9 else []) + (["CROSS↑15EMA"] if cu15 else ["NEAR_15EMA"] if t15 else [])
                    d9, d15 = ((cmp - e9) / e9) * 100.0, ((cmp - e15) / e15) * 100.0
                    payload = {
                        "symbol": sym, "company": cname, "n500": is_n500, "grade": grd, "flag": flag, "date": dt_str,
                        "gap_date": st["gap_date"], "gap_vol_ratio": gvr, "days_tracked": days_t, "cmp": round(cmp, 2),
                        "ema9": round(e9, 2), "ema15": round(e15, 2), "dist9_pct": round(d9, 2), "dist15_pct": round(d15, 2),
                        "min_ema_dist_pct": round(min(abs(d9), abs(d15)), 2), "ema_dist_txt": f"9E: {d9:+.1f}% / 15E: {d15:+.1f}%",
                        "sl_swing_low": round(swing_low, 2), "init_risk_pct": risk_pct, "est_qty": est_qty,
                        "vol_ratio": volr, "day_gain_pct": round(dgain, 2), "tags": "+".join(tags),
                        "saved_gap_reason": st.get("gap_reason", ""),
                    }
                    if bounce or cu9 or cu15:
                        if la.get("ema_bounce") != dt_str:
                            la["ema_bounce"], st["status"] = dt_str, "ACTIVE_HOLD"
                            alerts["ema_bounce"].append(payload)
                    elif la.get("ema_touch") != dt_str:
                        la["ema_touch"] = dt_str
                        alerts["ema_touch"].append(payload)

        if ENABLE_N500_EMA_CROSS and liquid and is_n500 and e9 and e15 and pe9 and pe15 and pe9 <= pe15 and e9 > e15 and cmp > e9:
            alerts["n500_ema_cross"].append({
                "symbol": sym, "cmp": round(cmp, 2), "day_gain_pct": round(dgain, 2),
                "ema9": round(e9, 2), "ema15": round(e15, 2), "ema50": _safe_round(e50),
                "ema200": _safe_round(e200), "vol_ratio": volr,
            })

    alerts["fresh_gap_up"].sort(key=lambda x: (x["is_climax"], not x["n500"], -x["day_gain_pct"]))
    for bk in ("ema_bounce", "ema_touch"):
        alerts[bk].sort(key=lambda x: (x["grade"], not x["n500"], x["min_ema_dist_pct"], x["init_risk_pct"]))
    alerts["ema_exit"].sort(key=lambda x: (not x["n500"], x["day_gain_pct"]))
    alerts["n500_ema_cross"].sort(key=lambda x: -(x["vol_ratio"] or 0))
    watchlist["last_scan_date"] = latest_dt.strftime("%Y-%m-%d")
    return alerts, stale, filtered, skipped_hr

# -- 5-LAYER REASON & EVENT ENGINE --
def _clean_company_name(company: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[&]", " ", LEGAL_SUFFIX_RE.sub("", company or ""))).strip(" ,.-")

def parse_nse_announcements_json(rows: Any, days: int = 7) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    if not isinstance(rows, list):
        return out
    cutoff = datetime.now(IST) - timedelta(days=days)
    for row in rows:
        if not isinstance(row, dict):
            continue
        sym = str(row.get("symbol") or "").strip().upper()
        if not sym:
            continue
        desc, text = str(row.get("desc") or "").strip(), str(row.get("attchmntText") or "").strip()
        pdf, raw_dt = str(row.get("attchmntFile") or "").strip(), str(row.get("an_dt") or row.get("sort_date") or "").strip()
        dt_obj = None
        for fmt in ("%d-%b-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%d-%m-%Y %H:%M:%S"):
            try:
                dt_obj = datetime.strptime(raw_dt[:19], fmt).replace(tzinfo=IST); break
            except ValueError:
                pass
        dt_obj = dt_obj or datetime.now(IST)
        if dt_obj < cutoff:
            continue
        summary = f"{desc}: {text}" if (desc and text and desc.lower() not in text.lower()[:40]) else (text if len(text) >= 12 else desc)
        cat, score = _classify_reason(text, desc)
        age_h = max(0, int((datetime.now(IST) - dt_obj).total_seconds() // 3600))
        out.setdefault(sym, []).append({
            "source": "NSE", "category": cat, "score": score + 10, "title": _compact_text(summary, 125),
            "age": f"{age_h}h ago" if age_h < 48 else f"{age_h // 24}d ago", "dt": dt_obj.isoformat(),
            "pdf": pdf if pdf.startswith("http") else "",
        })
    for sym in out:
        out[sym].sort(key=lambda x: (x["score"], x["dt"]), reverse=True)
    return out

def parse_nse_rss_xml(xml_bytes: bytes, feed_type: str, company_names: dict[str, str]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return out
    name_to_sym = {_clean_company_name(cn).lower(): s for s, cn in company_names.items() if len(_clean_company_name(cn)) >= 4}
    for item in root.findall("./channel/item"):
        title, desc = (item.findtext("title") or "").strip(), (item.findtext("description") or "").strip()
        link, pub_raw = (item.findtext("link") or "").strip(), (item.findtext("pubDate") or "").strip()
        sym = next((s for cn_l, s in name_to_sym.items() if title.lower().startswith(cn_l)), "")
        if not sym:
            m = re.search(r"\bsymbol[:=\s]+([A-Z0-9&-]{2,15})\b", f"{title} {desc}")
            sym = m.group(1).upper() if m else ""
        if not sym:
            continue
        try:
            pub_dt = parsedate_to_datetime(pub_raw)
            pub_ist = (pub_dt.replace(tzinfo=timezone.utc) if pub_dt.tzinfo is None else pub_dt).astimezone(IST)
        except Exception:
            pub_ist = datetime.now(IST)
        age_h = max(0, int((datetime.now(IST) - pub_ist).total_seconds() // 3600))
        cat, score = _classify_reason(desc, title if feed_type == "ANNOUNCEMENT" else feed_type)
        if feed_type in ("BOARD_MEETING", "CORP_ACTION") and cat == "NEWS":
            cat, score = "MEETING/CORP", 70
        out.setdefault(sym, []).append({
            "source": "NSE-RSS", "category": cat, "score": score + 5, "title": _compact_text(desc or title, 125),
            "age": f"{age_h}h ago" if age_h < 48 else f"{age_h // 24}d ago", "dt": pub_ist.isoformat(),
            "pdf": link if link.startswith("http") else "",
        })
    return out

def parse_nse_event_calendar(rows: Any, horizon_days: int = 45) -> dict[str, list[dict[str, str]]]:
    out: dict[str, list[dict[str, str]]] = {}
    if not isinstance(rows, list):
        return out
    today_ist = datetime.now(IST).date()
    max_dt = today_ist + timedelta(days=horizon_days)
    for row in rows:
        if not isinstance(row, dict):
            continue
        lm = {str(k).lower(): v for k, v in row.items()}
        sym = str(lm.get("symbol") or "").strip().upper()
        ev_dt = _parse_any_date(lm.get("date") or lm.get("bm_date") or lm.get("meetingdate"))
        if not sym or ev_dt is None or ev_dt < today_ist or ev_dt > max_dt:
            continue
        purpose = str(lm.get("purpose") or lm.get("subject") or "Board Meeting").strip()
        bm_desc = str(lm.get("bm_desc") or lm.get("details") or "").strip()
        lbl = _compact_text(f"{purpose}" + (f" — {bm_desc}" if bm_desc and bm_desc.lower() not in purpose.lower() else ""), 85)
        out.setdefault(sym, []).append({"date": ev_dt.strftime("%d-%b-%Y"), "iso": ev_dt.isoformat(), "label": lbl, "source": "NSE"})
    for sym in out:
        out[sym].sort(key=lambda x: x["iso"])
    return out

def fetch_nse_context(company_names: dict[str, str]) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, str]]], dict[str, str]]:
    filings, upcoming = {}, {}
    status = {"nse_filings": "OFF", "nse_calendar": "OFF", "nse_rss": "-"}
    if DRY_RUN or not ENABLE_NSE_FILINGS:
        return filings, upcoming, status
    client, today = _build_nse_client(), datetime.now(IST).date()
    fd, td = (today - timedelta(days=NEWS_DAYS)).strftime("%d-%m-%Y"), today.strftime("%d-%m-%Y")
    try:
        r = client.get(f"https://www.nseindia.com/api/corporate-announcements?index=equities&from_date={fd}&to_date={td}", timeout=18)
        if r.status_code == 200 and r.text.strip().startswith("["):
            filings.update(parse_nse_announcements_json(r.json(), NEWS_DAYS))
            status["nse_filings"] = f"OK ({sum(len(v) for v in filings.values())})"
        else:
            status["nse_filings"] = f"HTTP {r.status_code}"
    except Exception as exc:
        status["nse_filings"] = f"Err:{type(exc).__name__}"
    try:
        r = client.get("https://www.nseindia.com/api/event-calendar", timeout=18)
        if r.status_code == 200 and r.text.strip().startswith("["):
            upcoming.update(parse_nse_event_calendar(r.json(), UPCOMING_DAYS))
            status["nse_calendar"] = f"OK ({sum(len(v) for v in upcoming.values())})"
        else:
            status["nse_calendar"] = f"HTTP {r.status_code}"
    except Exception as exc:
        status["nse_calendar"] = f"Err:{type(exc).__name__}"
    if not filings or not upcoming:
        rss_ok = 0
        for url, ftype in (
            ("https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml", "ANNOUNCEMENT"),
            ("https://nsearchives.nseindia.com/content/RSS/Board_Meetings.xml", "BOARD_MEETING"),
            ("https://nsearchives.nseindia.com/content/RSS/Corporate_action.xml", "CORP_ACTION"),
        ):
            try:
                r = requests.get(url, headers={"User-Agent": NSE_HEADERS["User-Agent"]}, timeout=12)
                if r.status_code == 200 and "<rss" in r.text[:200].lower():
                    for sym, items in parse_nse_rss_xml(r.content, ftype, company_names).items():
                        if ftype == "ANNOUNCEMENT" and sym not in filings:
                            filings.setdefault(sym, []).extend(items)
                        elif ftype != "ANNOUNCEMENT" and sym not in upcoming:
                            for it in items[:2]:
                                upcoming.setdefault(sym, []).append({"date": "Recent", "iso": it["dt"][:10], "label": _compact_text(it["title"], 75), "source": "NSE-RSS"})
                    rss_ok += 1
            except Exception:
                pass
        status["nse_rss"] = f"OK ({rss_ok}/3)" if rss_ok else "Failed"
    return filings, upcoming, status

def fetch_yf_calendar_events(symbol: str, horizon_days: int = 45) -> list[dict[str, str]]:
    events, today = [], datetime.now(IST).date()
    max_dt = today + timedelta(days=horizon_days)
    try:
        cal = yf.Ticker(f"{symbol}.NS").calendar
        if isinstance(cal, pd.DataFrame):
            cal = cal.to_dict()
        if not isinstance(cal, dict):
            return events
        ed = cal.get("Earnings Date")
        for raw_d in (ed if isinstance(ed, (list, tuple)) else ([ed] if ed is not None else [])):
            d = _parse_any_date(raw_d)
            if d and today <= d <= max_dt:
                events.append({"date": d.strftime("%d-%b-%Y"), "iso": d.isoformat(), "label": "Results/Earnings (est.)", "source": "YF"}); break
        exd = _parse_any_date(cal.get("Ex-Dividend Date"))
        if exd and today <= exd <= max_dt:
            events.append({"date": exd.strftime("%d-%b-%Y"), "iso": exd.isoformat(), "label": "Ex-Dividend", "source": "YF"})
    except Exception:
        return []
    return sorted(events, key=lambda x: x["iso"])

def _title_matches_company(title: str, symbol: str, company: str) -> bool:
    t, sym_u = title or "", symbol.upper()
    if NOISE_TITLE_RE.search(t):
        return False
    if sym_u == "BSE":
        if re.search(r"\b(?:bse,\s*nse|nse,\s*bse|nse\s+and\s+bse|bse\s+and\s+nse|listing\s+nod|gets\s+bse)\b", t, re.I):
            return False
        return bool(re.search(r"\b(?:bse\s+(?:ltd|limited|india|share|stock|options|exchange)|bse['’]s)\b", t, re.I))
    if len(sym_u) >= 4 and re.search(rf"\b{re.escape(sym_u)}\b", t, re.I):
        return True
    toks = [x for x in re.findall(r"[A-Za-z0-9]+", _clean_company_name(company)) if x]
    if not toks:
        return False
    if len(toks) >= 2 and re.search(r"\b" + r"[\s.&'-]*".join(re.escape(x) for x in toks) + r"\b", t, re.I):
        return True
    ptoks = toks[:3] if (len(toks) >= 3 and len(toks[0]) <= 2 and len(toks[1]) <= 2) else toks[:2]
    if len(ptoks) >= 2 and re.search(r"\b" + r"[\s.&'-]*".join(re.escape(x) for x in ptoks) + r"\b", t, re.I):
        return True
    return len(toks[0]) >= 5 and toks[0].lower() not in GENERIC_PREFIXES and bool(re.search(rf"\b{re.escape(toks[0])}\b", t, re.I))

def fetch_stock_news(symbol: str, company: str) -> list[dict[str, Any]]:
    sym_u, cn = symbol.upper(), _clean_company_name(company)
    if sym_u == "BSE":
        q = f'("BSE Ltd" OR "BSE Limited" OR "BSE share" OR "BSE options") when:{NEWS_DAYS}d'
    elif cn and cn.upper() != sym_u:
        q = f'("{cn}" OR "{sym_u}") (NSE OR share OR stock OR results OR order OR meeting) when:{NEWS_DAYS}d'
    else:
        q = f'"{sym_u}" (NSE OR share OR stock OR results OR order) when:{NEWS_DAYS}d'
    url = "https://news.google.com/rss/search?q=" + urllib.parse.quote_plus(q) + "&hl=en-IN&gl=IN&ceid=IN:en"
    try:
        r = requests.get(url, headers={"User-Agent": NSE_HEADERS["User-Agent"]}, timeout=10)
        if r.status_code != 200:
            return []
        root = ET.fromstring(r.content)
    except Exception:
        return []
    cutoff, seen, items = datetime.now(IST) - timedelta(days=NEWS_DAYS), set(), []
    for item in root.findall("./channel/item"):
        title = (item.findtext("title") or "").strip()
        src, pub_raw = (item.findtext("source") or "").strip(), (item.findtext("pubDate") or "").strip()
        if src and title.endswith(f" - {src}"):
            title = title[: -(len(src) + 3)].strip()
        if not title or NOISE_TITLE_RE.search(title) or not _title_matches_company(title, symbol, company):
            continue
        nk = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
        if nk in seen:
            continue
        seen.add(nk)
        try:
            pd_dt = parsedate_to_datetime(pub_raw)
            pub_ist = (pd_dt.replace(tzinfo=timezone.utc) if pd_dt.tzinfo is None else pd_dt).astimezone(IST)
        except Exception:
            pub_ist = datetime.now(IST)
        if pub_ist < cutoff:
            continue
        age_h = max(0, int((datetime.now(IST) - pub_ist).total_seconds() // 3600))
        cat, score = _classify_reason(title)
        items.append((score, pub_ist, {
            "source": src or "News", "category": cat, "score": score, "title": _compact_text(title, 120),
            "age": f"{age_h}h ago" if age_h < 48 else f"{age_h // 24}d ago", "dt": pub_ist.isoformat(), "pdf": "",
        }))
    items.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [x[2] for x in items[:3]]

def synthesize_reason_and_upcoming(
    nse_items: list[dict[str, Any]], news_items: list[dict[str, Any]], upcoming_items: list[dict[str, str]],
    saved_gap_reason: str, is_fresh_gap: bool, is_macro_day: bool, fresh_count: int,
) -> tuple[str, str, str]:
    cands = sorted([x for x in (nse_items + news_items) if x.get("category") != "ROUTINE"],
                   key=lambda x: (x.get("score", 0), x.get("dt", "")), reverse=True)
    if cands:
        best = cands[0]
        cat = best["category"]
        pdf = f" [PDF]({best['pdf']})" if best.get("pdf") else ""
        rtxt = f"{cat}: {best['title']} ({best.get('source', 'News')}, {best['age']}){pdf}"
    elif saved_gap_reason and not is_fresh_gap:
        cat, rtxt = "GAP REASON", f"Gap-day: {_compact_text(saved_gap_reason, 115)}"
    elif is_fresh_gap and is_macro_day:
        cat, rtxt = "MACRO/SECTOR?", f"MACRO/SECTOR? ({fresh_count} stocks gapped up today; no company news found)"
    else:
        cat, rtxt = "NO NEWS FOUND", "NO NEWS FOUND (check chart / NSE filings)"

    up_parts = [f"{ev['date']}: {ev['label']}" + (f" ({ev['source']})" if ev.get("source") else "") for ev in upcoming_items[:2]]
    if not up_parts:
        for it in (nse_items + news_items):
            if re.search(r"trading\s+window", it.get("title", ""), re.I):
                up_parts.append("Trading window closed (Q3 results ahead)"); break
            if re.search(r"board\s+meeting", it.get("title", ""), re.I):
                up_parts.append(f"Meeting info: {_compact_text(it['title'], 65)}"); break
    return cat, rtxt, (" ; ".join(up_parts) if up_parts else "-")

def attach_reasons_and_events(alerts: dict[str, list[dict[str, Any]]], watchlist: dict[str, Any], company_names: dict[str, str]) -> dict[str, str]:
    nse_filings, nse_upcoming, status = fetch_nse_context(company_names)
    status.update({"yf_cal_calls": "0", "news_rss_calls": "0"})
    if DRY_RUN:
        return status
    fresh_cnt = len(alerts["fresh_gap_up"])
    is_macro = fresh_cnt >= MACRO_DAY_THRESHOLD
    news_cache, yf_cache, n_calls, y_calls = {}, {}, 0, 0
    state = watchlist.setdefault("stocks", {})

    for bucket in ("fresh_gap_up", "ema_bounce", "ema_touch", "ema_exit"):
        for row in alerts[bucket]:
            sym = row["symbol"]
            comp = row.get("company", company_names.get(sym, sym))
            if sym not in news_cache:
                news_cache[sym] = fetch_stock_news(sym, comp) if n_calls < MAX_NEWS_LOOKUPS else []
                if n_calls < MAX_NEWS_LOOKUPS:
                    n_calls += 1; time.sleep(0.20)
            up_ev = list(nse_upcoming.get(sym, []))
            if not up_ev and ENABLE_YF_CALENDAR:
                if sym not in yf_cache:
                    yf_cache[sym] = fetch_yf_calendar_events(sym, UPCOMING_DAYS) if y_calls < MAX_YF_CAL_LOOKUPS else []
                    if y_calls < MAX_YF_CAL_LOOKUPS:
                        y_calls += 1
                up_ev = yf_cache[sym]
            saved_r = row.get("saved_gap_reason") or state.get(sym, {}).get("gap_reason", "")
            cat, rtxt, utxt = synthesize_reason_and_upcoming(
                nse_filings.get(sym, []), news_cache[sym], up_ev, saved_r, bucket == "fresh_gap_up", is_macro, fresh_cnt
            )
            row["reason_cat"], row["reason_text"], row["upcoming_text"] = cat, rtxt, utxt
            plain_r = re.sub(r"\s*\[PDF\]\([^)]+\)", "", rtxt)[:140]
            if bucket == "fresh_gap_up" and sym in state and cat != "NO NEWS FOUND":
                state[sym]["gap_reason"] = plain_r
            elif sym in state and not state[sym].get("gap_reason") and cat in ("RESULTS OUT", "GOOD NEWS", "RISK/BAD NEWS"):
                state[sym]["gap_reason"] = plain_r

    status.update({"yf_cal_calls": str(y_calls), "news_rss_calls": str(n_calls), "macro_day": f"YES ({fresh_cnt})" if is_macro else "NO"})
    return status

# -- SIMPLE 2-GROUP REPORT & DETAILS --
def _build_group2_rows(alerts: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    rows = []
    for r in alerts.get("ema_bounce", []):
        rows.append({**r, "action": "🟢 Ready (Bounce)", "action_rank": 0})
    for r in alerts.get("ema_touch", []):
        rows.append({**r, "action": "🟡 Watch (EMA Pase)", "action_rank": 1})
    rows.sort(key=lambda x: (
        x["action_rank"], 0 if x.get("grade") == "A" else (1 if x.get("grade") == "B" else 2),
        not x.get("n500", False), x.get("min_ema_dist_pct", 99.0), x.get("init_risk_pct", 99.0),
    ))
    return rows

def _simple_reason_parts(row: dict[str, Any], is_fresh: bool = False) -> tuple[str, str]:
    cat, raw = row.get("reason_cat", "NO NEWS FOUND"), row.get("reason_text", "")
    ru = raw.upper()
    if cat == "GAP REASON":
        cat = next((k for k in ("RESULTS OUT", "GOOD NEWS", "RISK/BAD NEWS", "MEETING/CORP") if k in ru), "NEWS")
    if cat == "NO NEWS FOUND" or not raw or raw.startswith("NO NEWS FOUND"):
        return "❓ News na madi", "Chart & NSE filing check karjo"
    if cat == "MACRO/SECTOR?":
        m = re.search(r"(\d+)\s+stocks", raw)
        return "🌊 Market Rally", f"{m.group(1)} stocks ek sathe gap-up (company news na madi)" if m else "Market-wide move (company news na madi)"
    pdf_m = re.search(r"\[PDF\]\((https?://[^)]+)\)", raw)
    s = re.sub(r"\s*\[PDF\]\([^)]+\)", "", raw).split(" | ", 1)[0].strip()
    for _ in range(3):
        s = re.sub(r"^(?:Gap-day|GOOD NEWS|RESULTS OUT|RISK/BAD NEWS|MEETING/CORP|MACRO/SECTOR\?|NO NEWS FOUND|NEWS)\s*:\s*", "", s, flags=re.I).strip()
    for _ in range(2):
        s = re.sub(r"^(?:Announcement\s+under\s+Regulation\s+30\s*\(LODR\)\s*[-–:]\s*|Press\s+Release\s*:\s*|General\s+Updates?\s*:\s*|Updates?\s*:\s*|Outcome\s+of\s+Board\s+Meeting\s*:\s*|Board\s+Meeting\s+Intimation\s*:\s*|Media\s+Release\s*:\s*|Clarification\s*:\s*)", "", s, flags=re.I).strip()
    body = _compact_text(s, 115) + (f" · [PDF]({pdf_m.group(1)})" if pdf_m else "")
    if not is_fresh and row.get("reason_cat") == "GAP REASON":
        body = f"{body} *(gap divas nu)*"
    badges = {"GOOD NEWS": "✅ Good News", "RESULTS OUT": "📊 Results Out", "MEETING/CORP": "🗓 Meeting / Corp", "RISK/BAD NEWS": "⚠️ Risk / Bad News", "NEWS": "📰 News"}
    return badges.get(cat, "📰 News"), body

def _simple_upcoming(row: dict[str, Any]) -> str:
    u = (row.get("upcoming_text") or "").strip()
    return "" if (not u or u == "-") else _compact_text(u.replace("Results/Earnings (est.)", "Results (est.)").replace(" ; ", " · "), 110)

def _simple_badge(row: dict[str, Any], is_fresh: bool = False) -> str:
    if is_fresh:
        t = []
        if row.get("is_climax"):
            t.append(f"⚠️ Vol Spike ({row['vol_ratio']:.1f}x)" if row.get("vol_ratio") is not None else "⚠️ Vol Spike")
        if (row.get("gap_risk_pct") or 0) > MAX_INIT_RISK_PCT:
            t.append(f"⚠️ Moti Candle ({row['gap_risk_pct']:.1f}%)")
        return " · ".join(t)
    if row.get("grade", "A") == "A":
        return "✅ Best Setup"
    w = (["⚠️ SL >8%"] if (row.get("init_risk_pct") or 0) > MAX_INIT_RISK_PCT else [])
    gvr = row.get("gap_vol_ratio")
    if gvr is not None and gvr >= CLIMAX_VOL_RATIO:
        w.append(f"⚠️ Vol Spike {gvr:.1f}x")
    return " · ".join(w) if w else "⚠️ Check Risk"

def build_simple_report_md(alerts: dict[str, list[dict[str, Any]]], audit: dict[str, Any], warnings: list[str], wl_cnt: int, details_url: str) -> str:
    fg, eb, et = alerts.get("fresh_gap_up", []), alerts.get("ema_bounce", []), alerts.get("ema_touch", [])
    g2, ex_cnt = _build_group2_rows(alerts), len(alerts.get("ema_exit", []))
    md = [
        f"## 📅 {_fmt_date_nice(audit['candle_date'])} · Gap-Up & EMA Scan",
        f"🚀 **Aaje Gap-Up:** `{len(fg)}` &nbsp;|&nbsp; 🎯 **EMA Najik:** `{len(g2)}` *(🟢 {len(eb)} Ready · 🟡 {len(et)} Watch)*",
    ]
    if not fg and not g2:
        md.append("\n_ℹ️ Aaje koi navu Gap-Up ke Pullback EMA signal nathi._")
        md.append(f"\n---\n_Scan OK ({audit['ok']} stocks) · Exits ({ex_cnt}) & Watchlist ({wl_cnt}): [FULL_DETAILS.md]({details_url})_")
        return "\n".join(md) + "\n"

    md.append(f"\n### 🚀 Group 1 — Aaje Gap-Up Thayela ({len(fg)})")
    if fg:
        md.append("_Aaje direct buy nai — news check kari watchlist ma rakho._")
        for r in fg[:MAX_G1_DISPLAY]:
            n500 = " `[N500]`" if r.get("n500") else ""
            extra = _simple_badge(r, True)
            rb, rbody = _simple_reason_parts(r, True)
            up = _simple_upcoming(r)
            md.append(f"\n**{r['symbol']}**{n500} · `{_fmt_price(r['cmp'])}` **(+{r['day_gain_pct']:.1f}%)**")
            md.append(f"- Open: `+{r['open_gap_pct']:.1f}%` · Gap Low: `{_fmt_price(r['gap_low'])}`" + (f" · {extra}" if extra else ""))
            md.append(f"- **Kem Up Gayu:** {rb} — {rbody}")
            if up:
                md.append(f"- **Aagal Event:** 🗓 {up}")
        if len(fg) > MAX_G1_DISPLAY:
            md.append(f"\n_… ane +{len(fg) - MAX_G1_DISPLAY} bija stocks [FULL_DETAILS.md]({details_url}) ma che._")
    else:
        md.append("_Aaje koi navu Gap-Up nathi._")

    md.append(f"\n### 🎯 Group 2 — Pullback & EMA Najik ({len(g2)})")
    if g2:
        md.append("_Pela gap-up thayela ane have 9/15 EMA pase aavela stocks (🟢 Ready upar che)._")
        for r in g2[:MAX_G2_DISPLAY]:
            n500 = " `[N500]`" if r.get("n500") else ""
            d9, d15 = r.get("dist9_pct"), r.get("dist15_pct")
            ema_txt = "EMA najik" if (d9 is None or d15 is None) else (f"9 EMA thi {d9:+.1f}% najik" if abs(d9) <= abs(d15) else f"15 EMA thi {d15:+.1f}% najik")
            qty = f" · **Qty (₹1L):** {r['est_qty']}" if (r["action_rank"] == 0 and (r.get("est_qty") or 0) > 0) else ""
            rb, rbody = _simple_reason_parts(r, False)
            up = _simple_upcoming(r)
            md.append(f"\n**{r['symbol']}**{n500} · {r['action']} · {_simple_badge(r, False)}")
            md.append(f"- **Bhav:** `{_fmt_price(r['cmp'])}` *({ema_txt})* · **SL:** `{_fmt_price(r['sl_swing_low'])}` *(Risk {r['init_risk_pct']:.1f}%)*{qty}")
            md.append(f"- **Kem Up Gayu:** {rb} — {rbody}")
            if up:
                md.append(f"- **Aagal Event:** 🗓 {up}")
        if len(g2) > MAX_G2_DISPLAY:
            md.append(f"\n_… ane +{len(g2) - MAX_G2_DISPLAY} bija stocks [FULL_DETAILS.md]({details_url}) ma che._")
    else:
        md.append("_Aaje koi stock 9/15 EMA najik nathi._")

    if warnings:
        md.append(f"\n> _{warnings[0]}_")
    md.append(f"\n---\n_Scan: {audit['ok']} OK · Exits ({ex_cnt}), Watchlist ({wl_cnt}) & Technicals: [FULL_DETAILS.md]({details_url})_")
    return "\n".join(md) + "\n"

def write_full_details_md(alerts: dict[str, list[dict[str, Any]]], audit: dict[str, Any], warnings: list[str], watchlist: dict[str, Any], failed_map: dict[str, str], rstat: dict[str, str], stale: list[str]) -> None:
    md = [
        f"# Full Technical Details — {audit['candle_date']}",
        f"**Run:** {audit['run_ist']} | **Universe:** {audit['source']} | **OK:** {audit['ok']} | **Filtered:** {audit['filtered']} | **Failed:** {audit['failed']} | **Stale:** {audit['stale']} | **Watchlist:** {len(watchlist.get('stocks', {}))}",
        f"**Reason Sources:** NSE Filings: `{rstat.get('nse_filings', '-')}` | NSE Cal: `{rstat.get('nse_calendar', '-')}` | NSE RSS: `{rstat.get('nse_rss', '-')}` | YF Cal: `{rstat.get('yf_cal_calls', '0')}` | News RSS: `{rstat.get('news_rss_calls', '0')}` | Macro Day: `{rstat.get('macro_day', 'NO')}`",
    ]
    if warnings:
        md.append("\n> " + "  \n> ".join(warnings))

    def _tbl(title: str, rows: list[dict[str, Any]], cols: list[tuple[str, str]]) -> None:
        md.append(f"\n## {title} ({len(rows)})")
        if not rows:
            md.append("_None today._"); return
        md.append("| " + " | ".join(h for h, _ in cols) + " |")
        md.append("|" + "---|" * len(cols))
        for r in rows:
            vals = []
            for _, k in cols:
                v = r.get(k, "")
                if k == "n500": v = "N500" if v else "Other"
                elif k in ("gap_vol_ratio", "vol_ratio"): v = f"{v}x" if v is not None else "-"
                elif k in ("init_risk_pct", "gap_risk_pct"): v = f"{v}%" if v is not None else "-"
                elif k in ("reason_text", "upcoming_text", "gap_reason"): v = str(v).replace("|", "/") if v else "-"
                vals.append(str(v) if v is not None else "-")
            md.append("| " + " | ".join(vals) + " |")

    _tbl("All Fresh Gap-Ups (Group 1)", alerts["fresh_gap_up"], [("Symbol","symbol"),("List","n500"),("Flag","flag"),("CMP","cmp"),("Open%","open_gap_pct"),("Close%","day_gain_pct"),("GapLow","gap_low"),("VolX","vol_ratio"),("Reason","reason_text"),("Upcoming","upcoming_text")])
    _tbl("All Pullback & EMA Najik (Group 2)", _build_group2_rows(alerts), [("Grd","grade"),("Action","action"),("Symbol","symbol"),("List","n500"),("Signal","tags"),("CMP","cmp"),("EMA Dist","ema_dist_txt"),("SL","sl_swing_low"),("Risk%","init_risk_pct"),("GapVol","gap_vol_ratio"),("Qty","est_qty"),("GapDate","gap_date"),("Reason","reason_text"),("Upcoming","upcoming_text")])
    _tbl("9 EMA Cross Below (Exit / Trail SL)", alerts["ema_exit"], [("Symbol","symbol"),("List","n500"),("CMP","cmp"),("EMA9","ema9"),("TrailSL","trail_sl"),("GapDate","gap_date"),("Reason","reason_text")])
    _tbl("Gap-Low Broken (Removed)", alerts["gap_broken"], [("Symbol","symbol"),("List","n500"),("CMP","cmp"),("GapLow","gap_low"),("GapDate","gap_date")])
    if ENABLE_N500_EMA_CROSS:
        _tbl("Nifty 500 — 9x15 EMA Golden Cross", alerts["n500_ema_cross"], [("Symbol","symbol"),("CMP","cmp"),("Day%","day_gain_pct"),("EMA9","ema9"),("EMA15","ema15"),("EMA50","ema50"),("EMA200","ema200"),("VolX","vol_ratio")])
    wl_rows = [{"symbol": s, **info} for s, info in sorted(watchlist.get("stocks", {}).items(), key=lambda kv: kv[1]["gap_date"], reverse=True)]
    _tbl("Active Gap-Up Watchlist", wl_rows, [("Symbol","symbol"),("Status","status"),("GapDate","gap_date"),("Days+","days_tracked"),("GapVol","gap_vol_ratio"),("GapLow","gap_low"),("SwingLow","swing_low"),("Saved Reason","gap_reason")])
    if failed_map:
        md.append(f"\n## Failed Symbols ({len(failed_map)})\n" + ", ".join(sorted(failed_map.keys())[:30]))
    if stale:
        md.append(f"\n## Stale Symbols ({len(stale)})\n" + ", ".join(stale[:40]))
    DETAILS_PATH.write_text("\n".join(md) + "\n", encoding="utf-8")
    with FAILED_CSV_PATH.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f); w.writerow(["Symbol", "Reason"])
        for sym, reason in sorted(failed_map.items()):
            w.writerow([sym, reason])

def main() -> None:
    run_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")
    watchlist = load_watchlist()
    symbols, n500_set, company_names, source_label, warnings = load_universe(watchlist)
    print(f"Scanning {len(symbols)} symbols from {source_label} ...")
    data_map, failed_map = download_all_with_retries(symbols)
    if not data_map:
        raise RuntimeError("Zero stock data downloaded from Yahoo Finance!")
    latest_dt = pd.Series([df.index[-1] for df in data_map.values()]).mode().iloc[0]
    alerts, stale, filtered, skipped_hr = analyze_universe(data_map, n500_set, company_names, watchlist, latest_dt)
    rstat = attach_reasons_and_events(alerts, watchlist, company_names)

    audit = {
        "candle_date": latest_dt.strftime("%Y-%m-%d"), "run_ist": run_ist, "source": source_label,
        "ok": len(data_map), "filtered": filtered, "skipped_high_risk": skipped_hr,
        "failed": len(failed_map), "stale": len(stale),
    }
    repo, branch = os.getenv("GITHUB_REPOSITORY", "").strip(), os.getenv("GITHUB_REF_NAME", "main").strip() or "main"
    details_url = f"https://github.com/{repo}/blob/{branch}/FULL_DETAILS.md" if repo else "FULL_DETAILS.md"

    write_full_details_md(alerts, audit, warnings, watchlist, failed_map, rstat, stale)
    report_md = build_simple_report_md(alerts, audit, warnings, len(watchlist.get("stocks", {})), details_url)
    REPORT_PATH.write_text(report_md, encoding="utf-8")
    g2 = _build_group2_rows(alerts)
    META_JSON_PATH.write_text(json.dumps({
        "candle_date": audit["candle_date"], "nice_date": _fmt_date_nice(audit["candle_date"]),
        "group1": len(alerts["fresh_gap_up"]), "group2": len(g2),
        "ready": len(alerts["ema_bounce"]), "watch": len(alerts["ema_touch"]),
        "exit": len(alerts["ema_exit"]), "has_signal": (len(alerts["fresh_gap_up"]) + len(g2)) > 0,
    }, indent=2), encoding="utf-8")
    save_watchlist(watchlist)

    summary_file = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as sf:
            sf.write(report_md)
    print(f"Done! OK={audit['ok']} Failed={audit['failed']} Stale={audit['stale']} | G1={len(alerts['fresh_gap_up'])} G2={len(g2)} | Src={rstat}")

if __name__ == "__main__":
    main()
