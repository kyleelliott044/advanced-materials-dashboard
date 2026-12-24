"""US advanced-materials stock screener with an options-market risk overlay.

For someone who buys SHARES. Price trend, momentum, and liquidity decide what
is worth researching.
Options prices can only hold a name back (borrow cost, downside-protection
price, unexplained volatility, inverted term structure) and size the position. No output is a buy signal.

    python scan_us_options.py              # scan, store, write CSV
    python scan_us_options.py --dry-run    # scan and CSV, no DB writes
    python scan_us_options.py evaluate     # did the labels and score work?

Best run on trading days around 15:30 New York time: free option quotes are
unusable when the market is closed.

Env: DATABASE_URL (required), BENCHMARK=XLB, RISK_BUDGET_PCT=1.0,
MAX_POSITION_PCT=10, MIN_ADV_M=1.0
Assumes a symbol with no exchange prefix is a US listing.
"""
import argparse
import math
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from statistics import NormalDist, median
from typing import Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import psycopg
import yfinance as yf
from psycopg.types.json import Jsonb

NY = ZoneInfo("America/New_York")
BENCHMARK = os.getenv("BENCHMARK", "XLB")
RISK_BUDGET_PCT = float(os.getenv("RISK_BUDGET_PCT", "1.0"))
MAX_POSITION_PCT = float(os.getenv("MAX_POSITION_PCT", "10"))
MIN_ADV_M = float(os.getenv("MIN_ADV_M", "1.0"))  # $ millions traded per day

# Judgment calls, not fitted values. Revisit them with `evaluate`.
MIN_DTE, MAX_DTE, TARGET_DTE = 10, 60, 30
# Up to 200 days: names on a Feb/May cycle can have nothing between 61 and 120.
BACK_MIN_DTE, BACK_MAX_DTE, BACK_TARGET_DTE = 61, 200, 90
TERM_INV_FLAG_PTS = 6.0       # front minus back ATM IV, and also
TERM_INV_RATIO = 1.10         # front at least 10% above back
CORR_GROUP = 0.70             # 120-day return correlation
ATR_STOP_MULT = 2.5
GEX_MAX_DTE, GEX_MAX_EXPIRIES = 90, 8
MIN_WALL_OI = 200             # contracts at a strike before it counts as a level
SCORE_VERSION = 2             # bump when the formula changes
MIN_CHAIN_OI = 200
MAX_ATM_SPREAD = 0.35         # (ask - bid) / mid
MAX_FEE_SPREAD = 0.15         # borrow estimate needs tighter quotes
BORROW_FLAG_PCT = 8.0         # median of >= 3 readings
BORROW_EXTREME_PCT = 25.0     # a single reading is enough
SKEW_FLAG_PCTILE = 80
SKEW_FLAG_MIN_PTS = 5.0
RICH_IV_RATIO = 1.35
EARNINGS_WAIT_DAYS = 14

STANCE_ORDER = ["CANDIDATE", "PRICE_ONLY", "WAIT_EARNINGS", "WATCH",
                "CAUTION", "TOO_NEW", "AVOID_TREND"]

TABLE = "equity_option_overlay"
COLUMNS = {
    "ticker": "text", "as_of": "date", "company_name": "text",
    "sub_sector": "text", "key_materials": "text", "stance": "text",
    "reasons": "text", "score": "double precision", "score_version": "integer",
    "adv_20d_m": "double precision", "trend_stack": "boolean",
    "atr14_pct": "double precision", "stop_ref": "double precision",
    "iv_term_slope": "double precision", "flag_term": "boolean",
    "moves_with": "text", "spot": "double precision",
    "pct_vs_50d": "double precision", "pct_vs_200d": "double precision",
    "pct_off_52w_high": "double precision", "rel_strength_pct": "double precision",
    "hv20_pct": "double precision", "hv60_pct": "double precision",
    "options_status": "text", "expiry_date": "date", "dte": "integer",
    "atm_iv_pct": "double precision", "move_30d_pct": "double precision",
    "floor_strike": "double precision", "floor_strength_pct": "double precision", "ceiling_strike": "double precision", "ceiling_strength_pct": "double precision",
    "net_gex_m": "double precision", "pos_gex_strike": "double precision",
    "neg_gex_strike": "double precision", "gamma_flip": "double precision",
    "gex_profile": "jsonb", "analytics": "jsonb",
    "put_skew_pts": "double precision", "skew_pctile": "double precision",
    "borrow_fee_pct": "double precision", "put_call_vol_ratio": "double precision",
     
    "unusual_activity": "text", "next_earnings_date": "date",
    "max_position_pct": "double precision", "flag_borrow": "boolean",
    "flag_skew": "boolean", "flag_rich_iv": "boolean",
}


# ---------------------------------------------------------------- helpers
def safe_float(val, default: float = 0.0) -> float:
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def rnd(val, digits: int = 2) -> Optional[float]:
    return None if val is None or not math.isfinite(val) else round(float(val), digits)


def clean_us_ticker(raw: str) -> Optional[str]:
    """Return the Yahoo symbol, or None for anything not clearly US."""
    t = raw.strip().upper()
    if ":" in t:
        prefix, t = (part.strip() for part in t.rsplit(":", 1))
        if prefix.replace(" ", "") not in {
            "NYSE", "NASDAQ", "NYSEAMERICAN", "AMEX", "NYSEARCA", "BATS", "CBOE"
        }:
            return None  # e.g. ASX:LYC must not become US symbol LYC
    if not re.fullmatch(r"[A-Z]{1,5}([.\-][AB])?", t):
        return None
    return t.replace(".", "-")  # class shares: MOG.A -> MOG-A


def with_retry(fn, tries: int = 3):
    for attempt in range(tries):
        try:
            return fn()
        except Exception:
            if attempt == tries - 1:
                raise
            time.sleep(2 ** (attempt + 1))


def daily_history(symbol: str, period: str = "2y") -> pd.DataFrame:
    def fetch():
        h = yf.Ticker(symbol).history(period=period, interval="1d")
        if h.empty:
            raise RuntimeError("empty price history (delisted or rate limited)")
        h = h.dropna(subset=["Close"])
        h.index = pd.DatetimeIndex(h.index.date)
        return h

    return with_retry(fetch)


def risk_free_rate() -> float:
    try:
        r = safe_float(daily_history("^IRX", "5d")["Close"].iloc[-1]) / 100
        if 0 < r < 0.15:
            return r
    except Exception:
        pass
    print("[WARN] T-bill yield unavailable; using 4.0%")
    return 0.04


def market_is_open() -> bool:
    now = datetime.now(NY)
    return now.weekday() < 5 and 9 * 60 + 45 <= now.hour * 60 + now.minute <= 16 * 60


# ---------------------------------------------------------------- option math
def black76(fwd, strike, t, r, sigma, is_call) -> float:
    vol = sigma * math.sqrt(t)
    d1 = math.log(fwd / strike) / vol + vol / 2
    d2 = d1 - vol
    cdf = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))
    if is_call:
        return math.exp(-r * t) * (fwd * cdf(d1) - strike * cdf(d2))
    return math.exp(-r * t) * (strike * cdf(-d2) - fwd * cdf(-d1))


def implied_vol(price, fwd, strike, t, r, is_call) -> Optional[float]:
    """Solved from the bid/ask mid; Yahoo's own IV field is unreliable."""
    lo, hi = 0.01, 5.0
    if not black76(fwd, strike, t, r, lo, is_call) <= price <= black76(fwd, strike, t, r, hi, is_call):
        return None
    for _ in range(60):
        mid = (lo + hi) / 2
        if black76(fwd, strike, t, r, mid, is_call) > price:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


def quotes_by_strike(df: pd.DataFrame) -> dict:
    """{strike: (mid, relative_spread, open_interest)} for two-sided quotes only."""
    out = {}
    for row in df.to_dict("records"):
        bid, ask = safe_float(row.get("bid")), safe_float(row.get("ask"))
        mid = (bid + ask) / 2
        if bid > 0 and ask >= bid and mid >= 0.10:
            out[safe_float(row["strike"])] = (
                mid, (ask - bid) / mid, safe_float(row.get("openInterest")))
    return out


def _chain_atm_iv(tk, exp_str, dte, spot, rate) -> Optional[float]:
    """ATM IV only, for the back month of the term structure."""
    chain = with_retry(lambda: tk.option_chain(exp_str))
    if chain.calls.empty or chain.puts.empty:
        return None
    c, p = quotes_by_strike(chain.calls), quotes_by_strike(chain.puts)
    atm = [k for k in c.keys() & p.keys()
           if abs(k / spot - 1) <= 0.08 and max(c[k][1], p[k][1]) <= MAX_ATM_SPREAD]
    if not atm:
        return None
    k = min(atm, key=lambda x: abs(x - spot))
    t = dte / 365
    fwd = k + (c[k][0] - p[k][0]) * math.exp(rate * t)
    if not 0.8 <= fwd / spot <= 1.1:
        return None
    return implied_vol(c[k][0], fwd, k, t, rate, True)


def expected_dividend(hist, calendar, today: date, expiry: date) -> float:
    """Dividend likely to go ex before expiry (announced, else by past cadence)."""
    if "Dividends" not in hist:
        return 0.0
    divs = hist["Dividends"][hist["Dividends"] > 0]
    if divs.empty:
        return 0.0
    amount, dates = float(divs.iloc[-1]), [d.date() for d in divs.index]
    announced = calendar.get("Ex-Dividend Date")
    if isinstance(announced, date) and today < announced <= expiry:
        return amount
    if len(dates) < 2 or (today - dates[-1]).days > 400:
        return 0.0
    gap = timedelta(days=max(25, int(median((b - a).days for a, b in zip(dates, dates[1:])))))
    nxt = dates[-1] + gap
    while nxt <= today - timedelta(days=10):  # tolerate a slightly late ex-date
        nxt += gap
    return amount if nxt <= expiry else 0.0


def gex_levels(chains, spot, sigma, rate) -> dict:
    """Floor, ceiling and gamma exposure from open interest.

    chains is [(dte, calls, puts)]. Signs follow the usual convention (dealers
    long calls, short puts), which public data cannot confirm. One volatility
    is used for every strike. Amounts are $ of hedging per 1% share move.
    """
    contracts = [(k, dte / 365, side, oi)
                 for dte, calls, puts in chains
                 for side, df in ((1, calls), (-1, puts))
                 for k, oi in zip(df["strike"], df["openInterest"].fillna(0))
                 if k > 0 and oi > 0]
    if not contracts:
        return {}

    def gamma_usd(price, strike, t, oi):
        vol = sigma * math.sqrt(t)
        d1 = (math.log(price / strike) + rate * t) / vol + vol / 2
        return oi * price * math.exp(-d1 * d1 / 2) / (vol * math.sqrt(2 * math.pi))
        # contract size 100 x a 1% move 0.01 cancels to 1

    gamma, held = {1: {}, -1: {}}, {1: {}, -1: {}}
    for k, t, side, oi in contracts:
        gamma[side][k] = gamma[side].get(k, 0) + gamma_usd(spot, k, t, oi)
        held[side][k] = held[side].get(k, 0) + oi

    def wall(side, inside):
        band = {k: v for k, v in gamma[side].items() if inside(k)}
        big = [k for k in band if held[side][k] >= MIN_WALL_OI]
        if not big:
            return None, None
        best = max(big, key=band.get)
        return float(best), rnd(100 * band[best] / sum(band.values()), 0)

    floor, floor_pct = wall(-1, lambda k: spot * 0.7 <= k < spot)
    ceiling, ceiling_pct = wall(1, lambda k: spot < k <= spot * 1.3)
    net = {k: gamma[1].get(k, 0) - gamma[-1].get(k, 0) for k in gamma[1].keys() | gamma[-1].keys()}
    near = {k: v for k, v in net.items() if abs(k / spot - 1) <= 0.3}
    pos = max((k for k in near if near[k] > 0), key=near.get, default=None)
    neg = min((k for k in near if near[k] < 0), key=near.get, default=None)

    # Gamma flip: the share price at which total net exposure changes sign.
    grid = [spot * (0.7 + i / 100) for i in range(61)]
    totals = [sum(side * gamma_usd(s, k, t, oi) for k, t, side, oi in contracts) for s in grid]
    flips = [a + (b - a) * x / (x - y)
             for a, b, x, y in zip(grid, grid[1:], totals, totals[1:]) if x * y < 0]
    top = sorted((k for k in net if abs(k / spot - 1) <= 0.2), key=lambda k: -abs(net[k]))[:9]
    return {
        "floor_strike": floor, "floor_strength_pct": floor_pct,
        "ceiling_strike": ceiling, "ceiling_strength_pct": ceiling_pct,
        "net_gex_m": rnd(sum(net.values()) / 1e6, 3),
        "pos_gex_strike": None if pos is None else float(pos),
        "neg_gex_strike": None if neg is None else float(neg),
        "gamma_flip": rnd(min(flips, key=lambda f: abs(f - spot))) if flips else None,
        "gex_profile": [[float(k), round(float(net[k]) / 1e6, 3)] for k in sorted(top) if round(float(net[k]) / 1e6, 3)],
    }


def unusual_activity(calls, puts) -> Optional[str]:
    """Large, new-looking volume. Buyer vs seller is unknowable from this data."""
    best = None
    for side, df in (("call", calls), ("put", puts)):
        for row in df.to_dict("records"):
            vol, oi = safe_float(row.get("volume")), safe_float(row.get("openInterest"))
            price = (safe_float(row.get("bid")) + safe_float(row.get("ask"))) / 2
            premium = vol * price * 100
            if vol >= 500 and vol >= 3 * max(oi, 1) and premium >= 250_000:
                if best is None or premium > best[0]:
                    best = (premium, f"heavy ${row['strike']:g} {side} trading "
                                     f"({vol:,.0f} vs {oi:,.0f} OI, ~${premium / 1e6:.1f}M): check news")
    return best[1] if best else None


def options_snapshot(tk, hist, calendar, spot, rate, today) -> dict:
    expiries = with_retry(lambda: tk.options) or ()
    if not expiries:
        return {"options_status": "none"}
    dated = [(e, datetime.strptime(e, "%Y-%m-%d").date()) for e in expiries]
    near = sorted(((e, d, (d - today).days) for e, d in dated
                   if MIN_DTE <= (d - today).days <= MAX_DTE),
                  key=lambda x: abs(x[2] - TARGET_DTE))

    back = sorted(((e, (d - today).days) for e, d in dated
                   if BACK_MIN_DTE <= (d - today).days <= BACK_MAX_DTE),
                  key=lambda x: abs(x[1] - BACK_TARGET_DTE))

    for exp_str, exp_dt, dte in near[:3]:
        chain = with_retry(lambda: tk.option_chain(exp_str))
        calls, puts = chain.calls, chain.puts
        if calls.empty or puts.empty:
            continue
        if calls["openInterest"].fillna(0).sum() + puts["openInterest"].fillna(0).sum() < MIN_CHAIN_OI:
            continue
        c, p = quotes_by_strike(calls), quotes_by_strike(puts)
        atm = [k for k in c.keys() & p.keys()
               if abs(k / spot - 1) <= 0.075
               and max(c[k][1], p[k][1]) <= MAX_ATM_SPREAD]
        if not atm:
            continue
        k = min(atm, key=lambda x: abs(x - spot))
        t = dte / 365
        # Put-call parity forward: absorbs dividends and borrow cost.
        fwd = k + (c[k][0] - p[k][0]) * math.exp(rate * t)
        if not 0.8 <= fwd / spot <= 1.1:
            continue
        iv = implied_vol(c[k][0], fwd, k, t, rate, True)
        if iv is None:
            continue

        skew = None
        otm = [s for s, q in p.items()
               if 0.80 <= s / spot <= 0.95 and s < k and q[1] <= 0.5 and q[2] >= 10]
        if otm:
            s = max(otm)  # closest to 95% moneyness
            put_iv = implied_vol(p[s][0], fwd, s, t, rate, False)
            if put_iv is not None:
                skew = (put_iv - iv) * 100

        fee = None
        if max(c[k][1], p[k][1]) <= MAX_FEE_SPREAD:
            ex_div = spot - expected_dividend(hist, calendar, today, exp_dt)
            fee = (rate - math.log(fwd / ex_div) / t) * 100

        term_slope = None
        for back_exp, back_dte in back[:2]:
            try:
                back_iv = _chain_atm_iv(tk, back_exp, back_dte, spot, rate)
            except Exception as exc:
                print(f"[WARN] back-month chain {back_exp}: {exc}")
                continue
            if back_iv is not None:
                term_slope = (iv - back_iv) * 100
                break

        gex = {}
        wanted = [(e, (d - today).days) for e, d in sorted(dated, key=lambda x: x[1])
                  if 1 <= (d - today).days <= GEX_MAX_DTE][:GEX_MAX_EXPIRIES]
        try:  # all expiries or none: a partial total would mislead
            chains = []
            for e, days_left in wanted:
                ch = chain if e == exp_str else with_retry(lambda: tk.option_chain(e))
                chains.append((days_left, ch.calls, ch.puts))
            gex = gex_levels(chains, spot, iv, rate)
        except Exception as exc:
            print(f"[WARN] gamma exposure: {exc}")

        call_vol = calls["volume"].fillna(0).sum()
        put_vol = puts["volume"].fillna(0).sum()
        return {
            "options_status": "ok", "expiry_date": exp_dt, "dte": dte,
            "atm_iv_pct": rnd(iv * 100), "put_skew_pts": rnd(skew),
            "borrow_fee_pct": rnd(fee), "iv_term_slope": rnd(term_slope),
            "put_call_vol_ratio": rnd(put_vol / call_vol)
            if call_vol > 0 and call_vol + put_vol >= 200 else None,
            **gex,
            "unusual_activity": unusual_activity(calls, puts),
        }
    return {"options_status": "thin"}


# ---------------------------------------------------------------- volatility surface
# Thresholds and blend weights are unfitted judgment calls: test them with `evaluate`.
N = NormalDist()
RICH_PCTILE, RICH_RATIO, BIG_EVENT_RATIO = 90, 1.35, 1.5


def _f(x, d=2):
    return None if x is None or not math.isfinite(x) else round(float(x), d)


def yang_zhang(h: pd.DataFrame, n: int):
    """Annualised volatility (%) using overnight gaps and intraday range."""
    x = h[["Open", "High", "Low", "Close"]].tail(n + 1)
    x = x[(x > 0).all(axis=1)]
    if len(x) < n + 1:
        return None
    o = np.log(x.Open / x.Close.shift()).iloc[1:]
    y = x.iloc[1:]
    u, d, c = np.log(y.High / y.Open), np.log(y.Low / y.Open), np.log(y.Close / y.Open)
    k = 0.34 / (1.34 + (n + 1) / (n - 1))
    var = o.var() + k * c.var() + (1 - k) * (u * (u - c) + d * (d - c)).mean()
    return math.sqrt(var * 252) * 100


def rv_forecast(h):
    """Blend of short, medium and long realised volatility (mean reversion)."""
    parts = [(w, v) for n, w in ((10, .3), (42, .4), (252, .3)) if (v := yang_zhang(h, n))]
    return sum(w * v for w, v in parts) / sum(w for w, _ in parts) if parts else None


def build_slice(chain, spot, rate, dte, implied_vol):
    """One expiry: parity forward plus an out-of-the-money smile."""
    def quotes(df):
        out = {}
        for r in df.to_dict("records"):
            b, a = r.get("bid") or 0, r.get("ask") or 0
            if b > 0 and a >= b and (a + b) / 2 >= 0.05:
                oi = r.get("openInterest")
                out[float(r["strike"])] = (float(b), float(a), 0 if pd.isna(oi) else float(oi))
        return out

    c, p, t = quotes(chain.calls), quotes(chain.puts), dte / 365
    near = sorted((k for k in c.keys() & p.keys() if abs(k / spot - 1) <= .08), key=lambda k: abs(k - spot))[:3]
    if not near:
        return None
    # Median of several strikes, so one bad quote cannot move the forward.
    fwd = median(k + (sum(c[k][:2]) - sum(p[k][:2])) / 2 * math.exp(rate * t) for k in near)
    if not .8 <= fwd / spot <= 1.15:
        return None
    pts = []
    for is_call, side in ((False, p), (True, c)):
        for k, (b, a, oi) in side.items():
            mid = (a + b) / 2
            spread = (a - b) / mid
            if (k >= fwd) != is_call or spread > .6 or oi < 5 or not .6 <= k / fwd <= 1.5:
                continue
            iv = implied_vol(mid, fwd, k, t, rate, is_call)
            if iv:
                delta = N.cdf((math.log(fwd / k) + iv * iv * t / 2) / (iv * math.sqrt(t)))
                pts.append((k, iv, delta, spread))
    if len(pts) < 3:
        return None
    return {"dte": dte, "t": t, "fwd": fwd, "pts": sorted(pts), "c": c, "p": p}


def _interp(x, xs, ys):
    """Linear interpolation that refuses to extrapolate."""
    if len(xs) < 2 or not min(xs) <= x <= max(xs):
        return None
    order = np.argsort(xs)
    return float(np.interp(x, np.array(xs)[order], np.array(ys)[order]))


def iv_at_strike(s, k):
    return _interp(k, [q[0] for q in s["pts"]], [q[1] for q in s["pts"]])


def iv_at_delta(s, delta):
    return _interp(delta, [q[2] for q in s["pts"]], [q[1] for q in s["pts"]])


def constant_maturity(slices, days):
    """ATM IV at a fixed horizon, interpolated in total variance."""
    pts = [(s["dte"], iv) for s in slices if (iv := iv_at_strike(s, s["fwd"]))]
    w = _interp(days, [d for d, _ in pts], [v * v * d for d, v in pts])
    if w:
        return math.sqrt(w / days) * 100
    close = [v for d, v in pts if abs(d - days) <= 7]
    return close[0] * 100 if close else None


def event_move(slices, earnings_dte):
    """Split two post-earnings expiries into everyday volatility and one jump (1 sd, %)."""
    if earnings_dte is None:
        return None
    after = [(s["t"], iv) for s in slices
             if s["dte"] > earnings_dte and (iv := iv_at_strike(s, s["fwd"]))][:2]
    if len(after) < 2:
        return None
    (t1, v1), (t2, v2) = after
    daily = (v2 * v2 * t2 - v1 * v1 * t1) / (t2 - t1)
    jump = v1 * v1 * t1 - daily * t1
    return math.sqrt(jump) * 100 if daily > 0 and jump > 0 else None


def past_earnings_move(tk, closes):
    """Median absolute one-session reaction to recent reports (%)."""
    try:
        stamps = tk.get_earnings_dates(limit=16).index
    except Exception as exc:
        print(f"[WARN] earnings history: {exc}")
        return None
    moves = []
    for ts in stamps:
        day = pd.Timestamp(ts.date())
        # After-close reports react next session; earlier ones the same day.
        i = closes.index.searchsorted(day, side="right" if ts.hour >= 12 else "left")
        if 0 < i < len(closes) and day < closes.index[-1]:
            moves.append(abs(closes.iloc[i] / closes.iloc[i - 1] - 1) * 100)
    return median(moves[:12]) if len(moves) >= 4 else None


def prob_below(s, level):
    """Market-priced (risk-neutral) chance of finishing below level, including skew slope."""
    iv, h = iv_at_strike(s, level), level * .01
    lo, hi = iv_at_strike(s, level - h), iv_at_strike(s, level + h)
    if not iv:
        return None
    slope = (hi - lo) / (2 * h) if lo and hi else 0
    d2 = (math.log(s["fwd"] / level) - iv * iv * s["t"] / 2) / (iv * math.sqrt(s["t"]))
    return min(100, max(0, 100 * (N.cdf(-d2) + level * N.pdf(d2) * math.sqrt(s["t"]) * slope)))


def hedge(slices, spot):
    """Executable cost: buy the put at the ask, sell the call at the bid."""
    pool = [s for s in slices if 45 <= s["dte"] <= 200]
    if not pool:
        return None
    s = min(pool, key=lambda x: abs(x["dte"] - 90))
    puts = [k for k in s["p"] if .90 <= k / spot <= .98]
    calls = [k for k in s["c"] if 1.05 <= k / spot <= 1.20]
    if not puts:
        return None
    kp = min(puts, key=lambda k: abs(k / spot - .95))
    out = {"dte": s["dte"], "put": kp, "put_cost_pct": _f(s["p"][kp][1] / spot * 100)}
    if calls:
        kc = min(calls, key=lambda k: abs(k / spot - 1.10))
        out.update(call=kc, collar_cost_pct=_f((s["p"][kp][1] - s["c"][kc][0]) / spot * 100))
    return out


def analytics(tk, hist, spot, rate, today, earnings, stop, implied_vol, retry):
    rv = rv_forecast(hist)
    out = {"rv_fcst": _f(rv), "yz21": _f(yang_zhang(hist, 21))}
    edte = (earnings - today).days if earnings else None
    dated = sorted(((datetime.strptime(e, "%Y-%m-%d").date() - today).days, e)
                   for e in (retry(lambda: tk.options) or ()))
    dated = [x for x in dated if 7 <= x[0] <= 220]
    if not dated:
        return out
    want = {min(dated, key=lambda x: abs(x[0] - d)) for d in (14, 30, 60, 90, 180)}
    if edte is not None:
        want |= set([x for x in dated if x[0] > edte][:2])
    slices, call_oi, put_oi = [], 0, 0
    for dte, exp in sorted(want):
        try:
            chain = retry(lambda: tk.option_chain(exp))
            call_oi += float(chain.calls.openInterest.fillna(0).sum())
            put_oi += float(chain.puts.openInterest.fillna(0).sum())
            if s := build_slice(chain, spot, rate, dte, implied_vol):
                slices.append(s)
        except Exception as exc:
            print(f"[WARN] analytics chain {exp}: {exc}")
    out.update(call_oi=call_oi, put_oi=put_oi, expiries="|".join(e for _, e in sorted(want)))
    if not slices:
        return out
    main = min(slices, key=lambda s: abs(s["dte"] - 30))
    iv30, iv90 = constant_maturity(slices, 30), constant_maturity(slices, 90)
    atm, put25, call25 = iv_at_strike(main, main["fwd"]), iv_at_delta(main, .75), iv_at_delta(main, .25)
    spread = median(q[3] for q in main["pts"])
    out.update(
        iv30=_f(iv30), iv90=_f(iv90),
        term=_f(iv30 - iv90) if iv30 and iv90 else None,
        vrp=_f(iv30 - rv) if iv30 and rv else None,
        rr25=_f((put25 - call25) * 100) if put25 and call25 else None,
        fly25=_f(((put25 + call25) / 2 - atm) * 100) if put25 and call25 and atm else None,
        event_move=_f(event_move(slices, edte)), earnings_dte=edte,
        past_move=_f(past_earnings_move(tk, hist.Close)) if edte is not None else None,
        p_below_stop=_f(prob_below(main, stop), 0) if stop else None,
        horizon=main["dte"], hedge=hedge(slices, spot),
        smile=[[_f(k / main["fwd"], 3), _f(v * 100, 1)] for k, v, _, _ in main["pts"]],
        curve=[[s["dte"], _f(v * 100, 1)] for s in slices if (v := iv_at_strike(s, s["fwd"]))],
        quality="A" if spread <= .15 else "B" if spread <= .35 else "C",
    )
    return out


def load_analytics_history(conn, table):
    """Earlier readings per ticker; empty before the column exists."""
    out = {}
    try:
        for t, d, a in conn.execute(f"SELECT ticker, as_of, analytics FROM {table} "
                                    "WHERE analytics IS NOT NULL AND as_of >= CURRENT_DATE - 400 "
                                    "ORDER BY ticker, as_of"):
            out.setdefault(t, []).append((d, a))
    except Exception as exc:
        print(f"[WARN] no analytics history: {exc}")
    return out


def enrich(rows, history, risk_budget):
    """Add own-history context, then tighten size or hold back. Never loosens."""
    for r in rows:
        a = r.get("analytics")
        if not a:
            continue
        past = [x for d, x in history.get(r["ticker"], []) if d < r["as_of"]]
        for key in ("iv30", "rr25"):
            own = [x[key] for x in past if x.get(key) is not None][-252:]
            if a.get(key) is not None and len(own) >= 60:
                a[f"{key}_pctile"] = _f(100 * sum(v < a[key] for v in own) / len(own), 0)
        # OI totals are comparable only over the identical set of expiries.
        if past and past[-1].get("expiries") == a.get("expiries"):
            for key in ("call_oi", "put_oi"):
                if past[-1].get(key):
                    a[f"{key}_chg"] = _f((a[key] / past[-1][key] - 1) * 100, 1)
        notes, days, jump = [], a.get("earnings_dte"), a.get("event_move")
        soon = days is not None and days <= 30
        iv, rv = a.get("iv30"), a.get("rv_fcst")
        trusted = a.get("quality") in ("A", "B")
        caps = []
        if trusted and max(iv or 0, rv or 0) > 0:
            caps.append(risk_budget / (max(iv or 0, rv or 0) * math.sqrt(30 / 365)) * 100)
        if trusted and soon and jump:
            caps.append(risk_budget / (BIG_EVENT_RATIO * jump) * 100)
            if a.get("past_move") and jump >= BIG_EVENT_RATIO * a["past_move"]:
                notes.append(f"options price a ±{jump:.0f}% earnings jump vs a ±{a['past_move']:.0f}% typical reaction")
        if caps and r["max_position_pct"] is not None:
            r["max_position_pct"] = round(min(r["max_position_pct"], *caps), 1)
        if (trusted and not soon and iv and rv and iv >= RICH_RATIO * rv
                and a.get("iv30_pctile", 0) >= RICH_PCTILE):
            notes.append("30-day IV is extreme for this stock and well above forecast: find the catalyst")
            if r["stance"] == "CANDIDATE":
                r["stance"] = "CAUTION"
        if notes:
            r["reasons"] = "; ".join(filter(None, [r["reasons"], *notes]))


def evaluate_vol(conn, table, fetch, hold=21):
    """Did IV or the realised-vol blend better predict what followed?"""
    errors, months = [], set()
    for ticker, readings in load_analytics_history(conn, table).items():
        try:
            closes = fetch(ticker, "2y")["Close"]
        except Exception as exc:
            print(f"[WARN] {ticker}: {exc}")
            continue
        for d, a in {(d.year, d.month): (d, a) for d, a in readings}.values():
            i = closes.index.searchsorted(pd.Timestamp(d), side="right") - 1
            if i < 0 or i + hold >= len(closes) or not (a.get("iv30") and a.get("rv_fcst")):
                continue
            real = np.log(closes.iloc[i:i + hold + 1]).diff().std() * math.sqrt(252) * 100
            errors.append((a["iv30"] - real, a["rv_fcst"] - real))
            months.add((d.year, d.month))
    if errors:
        e = np.array(errors)
        print(f"\nvolatility forecasts, {len(e)} reading(s), {len(months)} month(s), points")
        for name, col in (("IV30", 0), ("realised blend", 1)):
            print(f"  {name:<16}bias {e[:, col].mean():+.1f}  mean abs error {np.abs(e[:, col]).mean():.1f}")


# ---------------------------------------------------------------- per ticker
def analyze(symbol, meta, bench, rate) -> Optional[dict]:
    hist = daily_history(symbol)
    closes = hist["Close"]
    today = datetime.now(NY).date()
    if len(closes) < 30 or (today - closes.index[-1].date()).days > 5:
        return None  # too short, halted or stale
    spot = float(closes.iloc[-1])
    tk = yf.Ticker(symbol)

    row = dict.fromkeys(COLUMNS)
    row.update(meta, as_of=closes.index[-1].date(), spot=rnd(spot, 4))

    # Volume and range use completed sessions; a half-day bar would understate both.
    now = datetime.now(NY)
    done = hist.iloc[:-1] if closes.index[-1].date() == today and now.hour < 16 else hist
    row["adv_20d_m"] = rnd((done["Close"] * done["Volume"]).tail(20).mean() / 1e6)
    prev = done["Close"].shift(1)
    true_range = pd.concat([done["High"] - done["Low"], (done["High"] - prev).abs(),
                            (done["Low"] - prev).abs()], axis=1).max(axis=1)
    atr = true_range.tail(14).mean() / spot * 100
    row["atr14_pct"] = rnd(atr)
    row["stop_ref"] = rnd(spot * (1 - ATR_STOP_MULT * atr / 100)) if atr * ATR_STOP_MULT < 100 else None
    rets = (closes / closes.shift(1)).map(math.log).dropna()
    row["_rets"] = rets.tail(120)  # not stored; used for overlap
    for n in (20, 60):
        row[f"hv{n}_pct"] = rnd(rets.tail(n).std() * math.sqrt(252) * 100)
    for n in (50, 200):
        if len(closes) >= n:
            row[f"pct_vs_{n}d"] = rnd((spot / closes.tail(n).mean() - 1) * 100)
    row["trend_stack"] = bool(len(closes) >= 200
                              and spot > closes.tail(50).mean() > closes.tail(200).mean())
    row["pct_off_52w_high"] = rnd((spot / closes.tail(252).max() - 1) * 100)
    if len(closes) >= 127:
        # 6-month return skipping the latest month, minus the sector's.
        b = bench.reindex(closes.index, method="ffill")
        row["rel_strength_pct"] = rnd(
            ((closes.iloc[-22] / closes.iloc[-127]) - (b.iloc[-22] / b.iloc[-127])) * 100)

    try:
        calendar = tk.calendar or {}
    except Exception:
        calendar = {}
    upcoming = [d for d in calendar.get("Earnings Date") or []
                if isinstance(d, date) and d >= today]
    row["next_earnings_date"] = min(upcoming) if upcoming else None

    try:
        row.update(options_snapshot(tk, hist, calendar, spot, rate, today))
    except Exception as exc:  # keep the price read even if options fail
        print(f"[WARN] {symbol} options: {exc}")
        row["options_status"] = "error"
    try:
        row["analytics"] = analytics(tk, done, spot, rate, today, row["next_earnings_date"],
                                        row["stop_ref"], implied_vol, with_retry)
    except Exception as exc:
        print(f"[WARN] {symbol} analytics: {exc}")
    return row


# ---------------------------------------------------------------- judgement
def score_rows(rows: list) -> None:
    """0-100 peer percentile of three trend measures, minus risk penalties.

    Percentiles cannot pile up at a ceiling. Weights are unfitted.
    """
    cols = ["rel_strength_pct", "pct_vs_200d", "pct_off_52w_high"]
    base = pd.DataFrame(rows, columns=cols).astype(float).rank(pct=True).mean(axis=1, skipna=False) * 100
    for r, b in zip(rows, base):
        if pd.isna(b):
            continue  # too new to score
        penalty = (20 * r["flag_borrow"] + 10 * r["flag_skew"]
                   + 10 * (r["flag_rich_iv"] or r["flag_term"])
                   + 8 * ((r["adv_20d_m"] or 0) < MIN_ADV_M))
        r["score"], r["score_version"] = rnd(max(0.0, b - penalty), 1), SCORE_VERSION


def mark_overlap(rows: list) -> None:
    """Point each buyable name at a higher-ranked one that moves almost the same."""
    leaders = []
    buyable = [r for r in rows if r["stance"] in ("CANDIDATE", "PRICE_ONLY")]
    for r in sorted(buyable, key=lambda x: (STANCE_ORDER.index(x["stance"]), -(x["score"] or 0))):
        for lead in leaders:
            pair = pd.concat([r["_rets"], lead["_rets"]], axis=1, join="inner")
            corr = pair.iloc[:, 0].corr(pair.iloc[:, 1]) if len(pair) >= 60 else 0
            if corr >= CORR_GROUP:
                r["moves_with"] = f"{lead['ticker']} ({corr:.2f})"
                r["reasons"] += f"; moves with {r['moves_with']}: size the two as one position"
                break
        else:
            leaders.append(r)


def classify(rows: list, history: dict) -> None:
    peers = [r["put_skew_pts"] for r in rows if r["put_skew_pts"] is not None]
    for r in rows:
        past = [h for h in history.get(r["ticker"], []) if h[0] < r["as_of"]]
        flags, notes = [], []

        fee_now = r["borrow_fee_pct"]
        fees = [f for d, _, f in past if f is not None and (r["as_of"] - d).days <= 14][-4:]
        fees += [fee_now] if fee_now is not None else []
        confirmed = len(fees) >= 3 and median(fees) >= BORROW_FLAG_PCT
        extreme = fee_now is not None and fee_now >= BORROW_EXTREME_PCT
        r["flag_borrow"] = confirmed or extreme
        if r["flag_borrow"]:
            level = median(fees) if confirmed else fee_now
            flags.append(f"options imply ~{level:.0f}%/yr borrow cost: verify with your broker")
        elif fee_now is not None and fee_now >= BORROW_FLAG_PCT:
            notes.append(f"one reading implies ~{fee_now:.0f}% borrow cost (unconfirmed)")

        skew, r["flag_skew"] = r["put_skew_pts"], False
        own = [s for d, s, _ in past if s is not None and (r["as_of"] - d).days <= 365][-252:]
        ref, basis = (own, "own past year") if len(own) >= 60 else (peers, "peers today")
        if skew is not None and len(ref) >= 10:
            below, equal = sum(x < skew for x in ref), sum(x == skew for x in ref)
            r["skew_pctile"] = rnd(100 * (below + equal / 2) / len(ref), 0)
            r["flag_skew"] = r["skew_pctile"] >= SKEW_FLAG_PCTILE and skew >= SKEW_FLAG_MIN_PTS
            if r["flag_skew"]:
                flags.append(f"downside protection unusually dear (+{skew:.0f} vol pts vs {basis})")

        days = (r["next_earnings_date"] - r["as_of"]).days if r["next_earnings_date"] else None
        hv = max(r["hv20_pct"] or 0, r["hv60_pct"] or 0)
        iv = r["atm_iv_pct"]
        earnings_inside = days is not None and r["dte"] is not None and days <= r["dte"]
        r["flag_rich_iv"] = bool(iv and hv and iv / hv >= RICH_IV_RATIO and not earnings_inside)
        if r["flag_rich_iv"]:
            flags.append(f"IV {iv:.0f}% vs realised {hv:.0f}% with no known earnings before expiry: find out why")

        slope = r["iv_term_slope"]
        r["flag_term"] = bool(
            iv and slope is not None and slope >= TERM_INV_FLAG_PTS
            and iv >= TERM_INV_RATIO * (iv - slope) and not earnings_inside)
        if r["flag_term"]:
            flags.append(f"near-term IV {slope:.0f} pts above later months with no known "
                         "earnings before expiry: check for a catalyst")

        # Size off whichever is larger: what options expect or what just happened.
        sigma = max(iv or 0, hv)
        if sigma > 0:
            move = sigma * math.sqrt(TARGET_DTE / 365)
            r["move_30d_pct"] = rnd(move)
            r["max_position_pct"] = rnd(min(MAX_POSITION_PCT, RISK_BUDGET_PCT / move * 100), 1)

        vs200, rs = r["pct_vs_200d"], r["rel_strength_pct"]
        if vs200 is None or rs is None:
            stance = "TOO_NEW"
        elif vs200 < 0 and rs < 0:
            stance = "AVOID_TREND"
            notes.append("below 200-day average and lagging sector")
        elif flags:
            stance = "CAUTION"
        elif (r["adv_20d_m"] or 0) < MIN_ADV_M:
            stance = "WATCH"
        elif not (vs200 > 0 and rs > 0):
            stance = "WATCH"
            notes.append("trend and sector-relative strength disagree")
        elif days is not None and days <= EARNINGS_WAIT_DAYS:
            stance = "WAIT_EARNINGS"
        elif r["options_status"] != "ok":
            stance = "PRICE_ONLY"
            notes.append(f"uptrend; no usable options read ({r['options_status']})")
        else:
            stance = "CANDIDATE"
            notes.append(("stacked " if r["trend_stack"] else "") + "uptrend, beating sector, no options warning")

        if (r["adv_20d_m"] or 0) < MIN_ADV_M:
            notes.append(f"thinly traded (~${r['adv_20d_m'] or 0:.1f}M/day)")
        if days is not None and days <= 30:
            notes.append(f"earnings in {days}d")
        elif days is None:
            notes.append("earnings date unknown")
        if r["options_status"] == "ok" and fee_now is None:
            notes.append("quotes too wide to estimate borrow cost")
        if r["unusual_activity"]:
            notes.append(r["unusual_activity"])
        r["stance"], r["reasons"] = stance, "; ".join(flags + notes)
    score_rows(rows)
    mark_overlap(rows)


# ---------------------------------------------------------------- database
def load_universe(conn) -> list:
    return conn.execute(
        """
        SELECT e.ticker, e.company_name,
               COALESCE(e.sub_sector, 'Advanced Materials'),
               COALESCE(STRING_AGG(DISTINCT m.canonical_name, ', ' ORDER BY m.canonical_name)
                          FILTER (WHERE m.tier = 'T2'),
                        e.sub_sector, 'Advanced Materials')
        FROM equities_universe e
        LEFT JOIN company_material_links cml ON cml.ticker = e.ticker AND cml.role = 'sells'
        LEFT JOIN materials m ON m.id = cml.material_id
        GROUP BY e.ticker, e.company_name, e.sub_sector, e.market_cap_usd
        ORDER BY e.market_cap_usd DESC NULLS LAST, e.ticker
        """
    ).fetchall()


def ensure_table(conn) -> None:
    cols = ", ".join(f"{n} {t}" for n, t in COLUMNS.items())
    conn.execute(f"CREATE TABLE IF NOT EXISTS {TABLE} ({cols}, "
                 "scanned_at timestamptz, PRIMARY KEY (ticker, as_of))")
    for name, kind in COLUMNS.items():  # migrate tables from older versions
        conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS {name} {kind}")
    conn.execute(
        f"CREATE OR REPLACE VIEW {TABLE}_latest AS "
        f"SELECT DISTINCT ON (ticker) * FROM {TABLE} "
        f"WHERE as_of >= (SELECT max(as_of) FROM {TABLE}) - 4 "
        "ORDER BY ticker, as_of DESC")


def load_history(conn) -> dict:
    if conn.execute("SELECT to_regclass(%s)", (TABLE,)).fetchone()[0] is None:
        return {}
    out: dict = {}
    for ticker, as_of, skew, fee in conn.execute(
        f"SELECT ticker, as_of, put_skew_pts, borrow_fee_pct FROM {TABLE} "
        "WHERE as_of >= CURRENT_DATE - 400 ORDER BY ticker, as_of"
    ):
        out.setdefault(ticker, []).append((as_of, skew, fee))
    return out


def save(conn, rows: list) -> None:
    """Upsert only. A failed run can never erase earlier results."""
    names = list(COLUMNS)
    updates = ", ".join(f"{n} = EXCLUDED.{n}" for n in names + ["scanned_at"])
    rows = [{**r, "gex_profile": None if r["gex_profile"] is None else Jsonb(r["gex_profile"]),
             "analytics": None if r["analytics"] is None else Jsonb(r["analytics"])}
            for r in rows]
    sql = (
        f"INSERT INTO {TABLE} AS t ({', '.join(names)}, scanned_at) "
        f"VALUES ({', '.join(f'%({n})s' for n in names)}, now()) "
        f"ON CONFLICT (ticker, as_of) DO UPDATE SET {updates} "
        # An after-hours rerun must not overwrite a good intraday options read.
        "WHERE EXCLUDED.options_status = 'ok' OR t.options_status <> 'ok'"
    )
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(sql, rows)


# ---------------------------------------------------------------- commands
def scan(conn, dry_run: bool) -> int:
    if not market_is_open():
        print("[WARN] Market looks closed: expect many 'thin' options reads.")
    universe, seen = [], set()
    skipped = []
    for raw, name, sub, mats in load_universe(conn):
        symbol = clean_us_ticker(raw)
        if not symbol:
            skipped.append(raw)
        elif symbol not in seen:
            seen.add(symbol)
            universe.append((symbol, {"ticker": symbol, "company_name": name,
                                      "sub_sector": sub, "key_materials": mats[:140]}))
    if skipped:
        print(f"Skipped as non-US or unrecognised: {', '.join(skipped)}")
    if not universe:
        print("No US tickers found.")
        return 1

    bench = daily_history(BENCHMARK)["Close"]
    rate = risk_free_rate()
    rows = []
    for i, (symbol, meta) in enumerate(universe, 1):
        try:
            row = analyze(symbol, meta, bench, rate)
            if row:
                rows.append(row)
            print(f"[{i}/{len(universe)}] {symbol}: "
                  f"{row['options_status'] if row else 'skipped (short or stale history)'}")
        except Exception as exc:
            print(f"[{i}/{len(universe)}] {symbol}: FAILED {exc}")
        time.sleep(0.5)

    if not rows:
        print("Nothing analysed; database left untouched.")
        return 1
    if not dry_run:
        ensure_table(conn)
    classify(rows, load_history(conn))
    enrich(rows, load_analytics_history(conn, TABLE), RISK_BUDGET_PCT)
    if not dry_run:
        save(conn, rows)

    df = pd.DataFrame(rows, columns=list(COLUMNS))
    df["_order"] = df["stance"].map(STANCE_ORDER.index)
    df = df.sort_values(["_order", "score"], ascending=[True, False]).drop(columns="_order")
    path = f"shortlist_{datetime.now(NY):%Y-%m-%d_%H%M}.csv"
    df.to_csv(path, index=False)

    print(f"\n{'TICKER':<7}{'STANCE':<15}{'SCORE':>6}{'PRICE':>9}{'vs SECT':>9}{'30d ±':>7}{'FLOOR':>9}{'CEILING':>9}{'GEX $M':>9}{'MAX POS':>9}{'STOP REF':>10}  WHY")
    for r in df.astype(object).where(df.notna(), None).to_dict("records"):
        num = lambda v, f: "-" if v is None else format(v, f)
        print(f"{r['ticker']:<7}{r['stance']:<15}{num(r['score'], '.0f'):>6}{r['spot']:>9.2f}"
              f"{num(r['rel_strength_pct'], '+.0f'):>8}%{num(r['move_30d_pct'], '.0f'):>6}%{num(r['floor_strike'], 'g'):>9}{num(r['ceiling_strike'], 'g'):>9}{num(r['net_gex_m'], '+.2f'):>9}"
              f"{num(r['max_position_pct'], '.1f'):>8}%{num(r['stop_ref'], '.2f'):>10}  {r['reasons']}")

    coverage = len(rows) / len(universe)
    ok = sum(r["options_status"] == "ok" for r in rows)
    print(f"\n{len(rows)}/{len(universe)} analysed, {ok} with a usable options read. CSV: {path}")
    if coverage < 0.8:
        print("[WARN] Over 20% missing; peer comparisons are less reliable.")
        return 1
    return 0


def evaluate(conn, hold: int = 21) -> int:
    """Forward return minus benchmark by label, flag and score; one reading per ticker per month."""
    if conn.execute("SELECT to_regclass(%s)", (TABLE,)).fetchone()[0] is None:
        print("No history yet.")
        return 0
    ensure_table(conn)  # older tables lack the newer columns
    recs = conn.execute(
        f"SELECT ticker, as_of, stance, flag_borrow, flag_skew, flag_rich_iv, "
        f"flag_term, CASE WHEN score_version = {SCORE_VERSION} THEN score END, spot, floor_strike, ceiling_strike, move_30d_pct "
        f"FROM {TABLE} ORDER BY ticker, as_of").fetchall()
    df = pd.DataFrame(recs, columns=["ticker", "as_of", "stance", "borrow", "skew", "rich_iv", "term", "score",
                 "spot", "floor", "ceiling", "move"])
    if df.empty:
        print("No history yet.")
        return 0
    df["month"] = pd.to_datetime(df["as_of"]).dt.to_period("M")
    df = df.drop_duplicates(["ticker", "month"])
    bench = daily_history(BENCHMARK, "5y")["Close"]

    results = []
    for ticker, group in df.groupby("ticker"):
        try:
            closes = daily_history(ticker, "5y")["Close"]
        except Exception as exc:
            print(f"[WARN] {ticker}: {exc} (dropping it flatters results if delisted)")
            continue
        for rec in group.to_dict("records"):
            # Enter at the next session's close to avoid look-ahead.
            i = closes.index.searchsorted(pd.Timestamp(rec["as_of"]), side="right")
            if i + hold >= len(closes):
                continue
            start, end = closes.index[i], closes.index[i + hold]
            excess = (closes.iloc[i + hold] / closes.iloc[i]) - (bench.asof(end) / bench.asof(start))
            result = {**rec, "excess_pct": excess * 100}
            if pd.notna(rec["floor"]) and pd.notna(rec["ceiling"]) and rec["move"] > 0:
                # Ratios, so later splits and dividend adjustments cancel out.
                path = closes.iloc[i:i + hold] / closes.iloc[i - 1]  # 21 sessions after as_of
                low, high = rec["floor"] / rec["spot"], rec["ceiling"] / rec["spot"]
                # Odds for any level this far away, given the stock's volatility.
                cdf = lambda x: 0.5 * (1 + math.erf(x / (rec["move"] / 100) / math.sqrt(2)))
                result.update(odds_below=cdf(math.log(low)), odds_above=1 - cdf(math.log(high)),
                              end_below=path.iloc[-1] < low, end_above=path.iloc[-1] > high,
                              touch_below=path.min() < low, touch_above=path.max() > high)
            results.append(result)
    if not results:
        print(f"No reading is {hold} trading days old yet.")
        return 0

    out = pd.DataFrame(results)
    summary = lambda s: s.agg(n="size", mean="mean", median="median",
                              beat_rate=lambda x: (x > 0).mean() * 100).round(2)
    print(f"{hold}-day return minus {BENCHMARK} (%), {out['month'].nunique()} month(s)\n")
    print(summary(out.groupby("stance")["excess_pct"]).to_string())
    scored = out.dropna(subset=["score"]).copy()
    scored = scored[scored.groupby("month")["score"].transform("size") >= 10]
    if not scored.empty:
        # Rank inside each month so market regimes are not mixed together.
        pctile = scored.groupby("month")["score"].rank(pct=True)
        scored["quartile"] = pd.cut(pctile, [0, .25, .5, .75, 1], labels=["Q1 low", "Q2", "Q3", "Q4 high"])
        print("\nby score quartile")
        print(summary(scored.groupby("quartile", observed=True)["excess_pct"]).to_string())
        ic = pd.Series([g["score"].rank().corr(g["excess_pct"].rank())
                        for _, g in scored.groupby("month")])
        print(f"mean monthly rank correlation, score vs return: {ic.mean():+.3f} "
              f"({len(ic)} month(s), positive in {(ic > 0).sum()})")

    for flag in ("borrow", "skew", "rich_iv", "term"):
        print(f"\nflag: {flag}")
        print(summary(out.groupby(flag)["excess_pct"]).to_string())
    if "end_below" in out:
        band = out.dropna(subset=["end_below"])
        print(f"\nfloor and ceiling, {len(band)} reading(s); useful levels get beaten less often than distance implies")
        for name, col in (("finished below floor", "end_below"), ("finished above ceiling", "end_above"),
                          ("closed below floor at any point", "touch_below"),
                          ("closed above ceiling at any point", "touch_above")):
            print(f"  {name:<34}{band[col].astype(float).mean() * 100:5.1f}%")
        for side in ("below", "above"):
            print(f"  distance alone implies finishing {side}: {band[f'odds_{side}'].mean() * 100:.1f}%")
    evaluate_vol(conn, TABLE, daily_history, hold)
    print("\nStocks in one sector move together, so n overstates the evidence. "
          "Treat under 12 months as anecdote.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", nargs="?", default="scan", choices=["scan", "evaluate"])
    parser.add_argument("--dry-run", action="store_true", help="scan without writing to the DB")
    args = parser.parse_args()
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
        return evaluate(conn) if args.command == "evaluate" else scan(conn, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
