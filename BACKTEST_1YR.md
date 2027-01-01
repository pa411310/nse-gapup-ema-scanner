# 1-Year Portfolio Backtest v2 — Gap-Up & 9/15 EMA (2026-01-01 → 2026-12-31)
**Run Time:** 2027-01-01 23:56 IST | **Universe:** NIFTY500 (500) | **OK:** 499 | **Failed:** 1  
**Portfolio Config:** Capital **`₹100,000`** | Max Slots **`10`** (`₹10,000`/slot) | Risk Cap **`1.0%`** (`₹1,000`/trade) | Cost **`0.30%`** round-trip | Entry: `NEXT_OPEN`

## 1. Realistic 10-Slot Portfolio Showdown (₹100,000 Start)
| Scenario | Trades | Win% | End Capital | Net P&L | ROI% | Max DD% | PF | Ex-Apr P&L | Skipped (F/S/P)* |
|---|---|---|---|---|---|---|---|---|---|
| **1. Baseline (No Filter, Rule 4)** | 91 | 37.4% | ₹110,546 | **₹+10,546** | **+10.55%** | -5.80% | 1.58 | ₹-4,689 (-4.7%) | 0/72/7 |
| **2. Baseline + 50%@15%** | 91 | 37.4% | ₹109,105 | **₹+9,105** | **+9.11%** | -4.90% | 1.51 | ₹-4,434 (-4.4%) | 0/72/7 |
| **3. Risk≤8% (Rule 4)** | 69 | 40.6% | ₹114,492 | **₹+14,492** | **+14.49%** | -4.50% | 2.04 | ₹-2,037 (-2.0%) | 48/50/3 |
| **4. Risk≤8% & VolX<7x (Rule 4)** | 47 | 48.9% | ₹116,054 | **₹+16,054** | **+16.05%** | -4.04% | 3.16 | ₹-1,053 (-1.1%) | 72/48/3 |
| **5. Risk≤8% & VolX<7x + 50%@15%** | 47 | 48.9% | ₹114,530 | **₹+14,530** | **+14.53%** | -3.74% | 2.95 | ₹-388 (-0.4%) | 72/48/3 |
| **6. Risk≤8% & VolX<7x + 50%@20%** | 47 | 48.9% | ₹114,846 | **₹+14,846** | **+14.85%** | -4.04% | 2.99 | ₹-1,092 (-1.1%) | 72/48/3 |
_*Skipped = Filter / Slots Full / Share Price > Slot Budget (integer shares). TP partial exits filled on SL-first conservative bar order; SL lifted to breakeven next session._

> **Key Readout:** Highest ROI = **`4. Risk≤8% & VolX<7x (Rule 4)`** (`+16.05%`, Max DD `-4.04%`). Baseline Reel Rules = `+10.55%` (Max DD `-5.80%`, Ex-Apr `-4.7%`). Guarded + 50%@15% = `+14.85%` (Max DD `-4.04%`, Ex-Apr `-1.1%`, TP Hits: `7`).

## 2. Month-by-Month Realized/MTM Portfolio P&L (₹)
| Month | Baseline P&L (₹) | Baseline Eq (₹) | Guarded+50%@15% P&L (₹) | Guarded Eq (₹) |
|---|---|---|---|---|
| **2026-01** | ₹-320 | ₹99,680 | ₹-320 | ₹99,680 |
| **2026-02** | ₹+807 | ₹100,487 | ₹+693 | ₹100,373 |
| **2026-03** | ₹-3,871 | ₹96,616 | ₹-1,797 | ₹98,576 |
| **2026-04** | ₹+16,314 | ₹112,930 | ₹+16,945 | ₹115,520 |
| **2026-05** | ₹+3,468 | ₹116,399 | ₹-1,574 | ₹113,946 |
| **2026-06** | ₹-2,185 | ₹114,214 | ₹+0 | ₹113,946 |
| **2026-07** | ₹-911 | ₹113,302 | ₹+204 | ₹114,150 |
| **2026-08** | ₹+2,233 | ₹115,535 | ₹+0 | ₹114,150 |
| **2026-09** | ₹-3,781 | ₹111,754 | ₹-209 | ₹113,941 |
| **2026-10** | ₹-299 | ₹111,455 | ₹-299 | ₹113,641 |
| **2026-11** | ₹+928 | ₹112,383 | ₹+1,372 | ₹115,013 |
| **2026-12** | ₹-1,837 | ₹110,546 | ₹-167 | ₹114,846 |

## 3. Signal Quality Breakdown (All Candidate Trades — Unconstrained)
| Segment | Trades | Win% | Avg Net% | PF |
|---|---|---|---|---|
| Grade A (Risk ≤ 8% & VolX < 7x) — Rule 4 | 98 | 50.0% | +2.83% | 2.71 |
| Grade A — 50% @ +15% + Trail | 98 | 50.0% | +2.79% | 2.68 |
| Grade A — 50% @ +20% + Trail | 98 | 50.0% | +2.83% | 2.71 |
| High Risk Only (Risk > 8%) | 48 | 37.5% | +3.04% | 2.12 |
| Climax Vol Only (VolX ≥ 7x) | 40 | 25.0% | -0.82% | 0.73 |
| All Trades — Rule 4 Full Exit | 170 | 43.5% | +2.49% | 2.2 |
| All Trades — 50% @ +15% + Trail | 170 | 43.5% | +2.20% | 2.06 |
| All Trades — 50% @ +20% + Trail | 170 | 43.5% | +2.29% | 2.1 |

## 4. Top 15 Winners — Rule 4 vs Partial Exit (+15% / +20%)
| Month | Grd | Symbol | Risk% | VolX | Max% | Rule4% | P15% | P20% |
|---|---|---|---|---|---|---|---|---|
| 2026-04 | B | **STLTECH** | 31.14% | 0.8x | +138.6% | +107.70% | +62.30% | +66.52% |
| 2026-04 | B | **ADANIENT** | 9.69% | 1.76x | +39.9% | +32.08% | +23.39% | +25.89% |
| 2026-04 | A | **DEEPAKFERT** | 5.96% | 1.17x | +37.4% | +27.63% | +21.16% | +23.66% |
| 2026-04 | A | **ANGELONE** | 5.21% | 1.05x | +37.0% | +26.72% | +20.71% | +23.21% |
| 2026-04 | A | **GROWW** | 6.33% | 1.1x | +38.1% | +26.71% | +20.70% | +23.20% |
| 2026-04 | B | **CEMPRO** | 15.21% | 2.57x | +45.6% | +26.50% | +20.60% | +23.10% |
| 2026-04 | A | **RPOWER** | 6.93% | 1.31x | +36.0% | +25.17% | +19.94% | +22.44% |
| 2026-04 | B | **OLAELEC** | 19.55% | 3.57x | +45.8% | +24.35% | +19.53% | +22.03% |
| 2026-04 | A | **ENGINERSIN** | 5.3% | 2.12x | +34.2% | +24.20% | +19.45% | +21.95% |
| 2026-04 | A | **RAILTEL** | 5.73% | 1.35x | +32.1% | +23.42% | +19.06% | +21.56% |
| 2026-04 | A | **APTUS** | 6.86% | 1.19x | +33.4% | +21.59% | +18.15% | +20.65% |
| 2026-05 | B | **HFCL** | 16.37% | 3.15x | +46.4% | +20.90% | +17.80% | +20.30% |
| 2026-04 | A | **ADANIPORTS** | 1.86% | 2.46x | +27.8% | +20.73% | +17.71% | +20.21% |
| 2026-05 | B | **WOCKPHARMA** | 5.12% | 11.84x | +53.2% | +19.88% | +20.67% | +20.67% |
| 2026-04 | A | **TATAINVEST** | 6.53% | 0.96x | +28.1% | +19.21% | +16.96% | +19.46% |

## 5. Worst 10 Losers — Did v3 Guards Catch Them?
| Month | Grd | Symbol | Risk% | VolX | Rule4% | Caught? |
|---|---|---|---|---|---|---|
| 2026-09 | C | WELCORP | 22.3% | 11.71x | -14.19% | **YES (Skipped)** |
| 2026-02 | C | AVANTIFEED | 32.18% | 7.32x | -11.27% | **YES (Skipped)** |
| 2026-02 | B | ADANIPOWER | 9.46% | 3.33x | -9.76% | **YES (Skipped)** |
| 2026-02 | B | KALYANKJIL | 17.3% | 0.79x | -9.05% | **YES (Skipped)** |
| 2026-06 | C | PTCIL | 9.66% | 10.78x | -6.83% | **YES (Skipped)** |
| 2026-02 | A | JINDALSAW | 7.08% | 0.32x | -6.75% | **NO (Grade A)** |
| 2026-09 | B | GRAPHITE | 6.12% | 12.87x | -6.42% | **YES (Skipped)** |
| 2026-11 | B | VOGL | 6.03% | 8.2x | -6.33% | **YES (Skipped)** |
| 2026-04 | A | ANANTRAJ | 5.97% | 0.97x | -6.27% | **NO (Grade A)** |
| 2026-02 | A | BSOFT | 2.8% | 1.53x | -6.13% | **NO (Grade A)** |

## Audit — Failed Symbols (1)
Saved in `failed_backtest_symbols.csv`: BAGMANE

> **Note:** Past simulated performance does not guarantee future results. DP charges on very small ₹10k delivery sells (~₹15.93/sell on Zerodha) can raise actual cost slightly above 0.30%. Backtest ignores circuit-lock fills and survivorship bias from current symbol lists.
