"""US advanced-materials stock screener with an options-market risk overlay.

For someone who buys SHARES. Price trend, momentum, and liquidity decide what
is worth researching. Options prices can only hold a name back (borrow cost,
downside-protection price, unexplained volatility / inverted term structure)
and size the position. No output is a buy signal.

    python us_materials_scanner.py              # scan, store, write CSV
    python us_materials_scanner.py --dry-run    # scan and CSV, no DB writes
    python us_materials_scanner.py evaluate     # did the labels & scores work?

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
from statistics import median
from typing import Optional
from zoneinfo import ZoneInfo

import pandas as pd
import psycopg
import yfinance as yf

NY = ZoneInfo("America/New_York")
BENCHMARK = os.getenv("BENCHMARK", "XLB")
RISK_BUDGET_PCT = float(os.getenv("RISK_BUDGET_PCT", "1.0"))
MAX_POSITION_PCT = float(os.getenv("MAX_POSITION_PCT", "10"))
MIN_ADV_M = float(os.getenv("MIN_ADV_M", "1.0"))

# Judgment calls, not fitted values. Revisit them with `evaluate`.
MIN_DTE, MAX_DTE, TARGET_DTE = 10, 60, 30
BACK_MIN_DTE, BACK_MAX_DTE, BACK_TARGET_DTE = 61, 120, 90
MIN_CHAIN_OI = 200
MAX_ATM_SPREAD = 0.35         # (ask - bid) / mid
MAX_FEE_SPREAD = 0.15         # borrow estimate needs tighter quotes
BORROW_FLAG_PCT = 8.0         # median of >= 3 readings
BORROW_EXTREME_PCT = 25.0     # a single reading is enough
SKEW_FLAG_PCTILE = 80
SKEW_FLAG_MIN_PTS = 5.0
RICH_IV_RATIO = 1.35
TERM_INV_FLAG_PTS = 6.0       # front ATM IV minus back ATM IV (vol pts)
EARNINGS_WAIT_DAYS = 14

STANCE_ORDER = [
    "CANDIDATE",
    "PRICE_ONLY",
    "WAIT_EARNINGS",
    "WATCH",
    "CAUTION",
    "TOO_NEW",
    "AVOID_TREND",
]

TABLE = "equity_option_overlay"
COLUMNS = {
    "ticker": "text",
    "as_of": "date",
    "company_name": "text",
    "sub_sector": "text",
    "key_materials": "text",
    "stance": "text",
    "score": "double precision",
    "reasons": "text",
    "spot": "double precision",
    "adv_20d_m": "double precision",
    "pct_vs_50d": "double precision",
    "pct_vs_200d": "double precision",
    "trend_stack": "boolean",
    "pct_off_52w_high": "double precision",
    "rel_strength_pct": "double precision",
    "atr14_pct": "double precision",
    "hv20_pct": "double precision",
    "hv60_pct": "double precision",
    "options_status": "text",
    "expiry_date": "date",
    "dte": "integer",
    "atm_iv_pct": "double precision",
    "iv_term_slope": "double precision",
    "move_30d_pct": "double precision",
    "range_low_30d": "double precision",
    "range_high_30d": "double precision",
    "put_skew_pts": "double precision",
    "skew_pctile": "double precision",
    "borrow_fee_pct": "double precision",
    "put_call_vol_ratio": "double precision",
    "big_put_oi_strike": "double precision",
    "big_call_oi_strike": "double precision",
    "unusual_activity": "text",
    "next_earnings_date": "date",
    "max_position_pct": "double precision",
    "flag_borrow": "boolean",
    "flag_skew": "boolean",
    "flag_rich_iv": "boolean",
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


def clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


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
                mid,
                (ask - bid) / mid,
                safe_float(row.get("openInterest")),
            )
    return out


def _chain_atm_iv(tk, exp_str: str, dte: int, spot: float, rate: float) -> Optional[float]:
    """Lightweight ATM IV helper used for back-month term-structure slope."""
    chain = with_retry(lambda: tk.option_chain(exp_str))
    calls, puts = chain.calls, chain.puts
    if calls.empty or puts.empty:
        return None
    c, p = quotes_by_strike(calls), quotes_by_strike(puts)
    atm = [
        k for k in c.keys() & p.keys()
        if abs(k / spot - 1) <= 0.08 and max(c[k][1], p[k][1]) <= MAX_ATM_SPREAD
    ]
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


def oi_wall(df: pd.DataFrame, lo: float, hi: float) -> Optional[float]:
    """Largest open-interest strike, only if it actually stands out."""
    band = df[(df["strike"] >= lo) & (df["strike"] <= hi)]
    oi = band["openInterest"].fillna(0)
    if oi.sum() <= 0 or oi.max() < 500 or oi.max() / oi.sum() < 0.20:
        return None
    return float(band.loc[oi.idxmax(), "strike"])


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
                    best = (
                        premium,
                        f"heavy ${row['strike']:g} {side} trading "
                        f"({vol:,.0f} vs {oi:,.0f} OI, ~${premium / 1e6:.1f}M): check news",
                    )
    return best[1] if best else None


def options_snapshot(tk, hist, calendar, spot, rate, today) -> dict:
    expiries = with_retry(lambda: tk.options) or ()
    if not expiries:
        return {"options_status": "none"}
    dated = [(e, datetime.strptime(e, "%Y-%m-%d").date()) for e in expiries]
    near = sorted(
        ((e, d, (d - today).days) for e, d in dated if MIN_DTE <= (d - today).days <= MAX_DTE),
        key=lambda x: abs(x[2] - TARGET_DTE),
    )
    back = sorted(
        ((e, d, (d - today).days) for e, d in dated if BACK_MIN_DTE <= (d - today).days <= BACK_MAX_DTE),
        key=lambda x: abs(x[2] - BACK_TARGET_DTE),
    )

    for exp_str, exp_dt, dte in near[:3]:
        chain = with_retry(lambda: tk.option_chain(exp_str))
        calls, puts = chain.calls, chain.puts
        if calls.empty or puts.empty:
            continue
        if calls["openInterest"].fillna(0).sum() + puts["openInterest"].fillna(0).sum() < MIN_CHAIN_OI:
            continue
        c, p = quotes_by_strike(calls), quotes_by_strike(puts)
        atm = [
            k for k in c.keys() & p.keys()
            if abs(k / spot - 1) <= 0.075 and max(c[k][1], p[k][1]) <= MAX_ATM_SPREAD
        ]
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
        otm = [
            s for s, q in p.items()
            if 0.80 <= s / spot <= 0.95 and s < k and q[1] <= 0.5 and q[2] >= 10
        ]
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
        if back:
            try:
                back_iv = _chain_atm_iv(tk, back[0][0], back[0][2], spot, rate)
                if back_iv is not None:
                    term_slope = (iv - back_iv) * 100
            except Exception:
                pass

        call_vol = calls["volume"].fillna(0).sum()
        put_vol = puts["volume"].fillna(0).sum()
        return {
            "options_status": "ok",
            "expiry_date": exp_dt,
            "dte": dte,
            "atm_iv_pct": rnd(iv * 100),
            "iv_term_slope": rnd(term_slope),
            "put_skew_pts": rnd(skew),
            "borrow_fee_pct": rnd(fee),
            "put_call_vol_ratio": rnd(put_vol / call_vol)
            if call_vol > 0 and call_vol + put_vol >= 200 else None,
            "big_put_oi_strike": oi_wall(puts, spot * 0.75, spot),
            "big_call_oi_strike": oi_wall(calls, spot, spot * 1.25),
            "unusual_activity": unusual_activity(calls, puts),
        }
    return {"options_status": "thin"}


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

    if "Volume" in hist:
        dollar_vol = (closes * hist["Volume"]).tail(20)
        row["adv_20d_m"] = rnd(dollar_vol.mean() / 1e6)

    if {"High", "Low"}.issubset(hist.columns) and len(hist) >= 15:
        prev_c = closes.shift(1)
        tr = pd.concat(
            [
                (hist["High"] - hist["Low"]).abs(),
                (hist["High"] - prev_c).abs(),
                (hist["Low"] - prev_c).abs(),
            ],
            axis=1,
        ).max(axis=1)
        atr14 = tr.tail(14).mean()
        if spot > 0:
            row["atr14_pct"] = rnd(atr14 / spot * 100)

    rets = (closes / closes.shift(1)).map(math.log).dropna()
    for n in (20, 60):
        row[f"hv{n}_pct"] = rnd(rets.tail(n).std() * math.sqrt(252) * 100)
    sma50 = closes.tail(50).mean() if len(closes) >= 50 else None
    sma200 = closes.tail(200).mean() if len(closes) >= 200 else None
    if sma50 is not None:
        row["pct_vs_50d"] = rnd((spot / sma50 - 1) * 100)
    if sma200 is not None:
        row["pct_vs_200d"] = rnd((spot / sma200 - 1) * 100)
    row["trend_stack"] = bool(sma50 is not None and sma200 is not None and spot > sma50 > sma200)
    row["pct_off_52w_high"] = rnd((spot / closes.tail(252).max() - 1) * 100)

    if len(closes) >= 127:
        # 6-month return skipping the latest month, minus the sector's.
        b = bench.reindex(closes.index, method="ffill")
        row["rel_strength_pct"] = rnd(
            ((closes.iloc[-22] / closes.iloc[-127]) - (b.iloc[-22] / b.iloc[-127])) * 100
        )

    try:
        calendar = tk.calendar or {}
    except Exception:
        calendar = {}
    upcoming = [
        d for d in calendar.get("Earnings Date") or []
        if isinstance(d, date) and d >= today
    ]
    row["next_earnings_date"] = min(upcoming) if upcoming else None

    try:
        row.update(options_snapshot(tk, hist, calendar, spot, rate, today))
    except Exception as exc:  # keep the price read even if options fail
        print(f"[WARN] {symbol} options: {exc}")
        row["options_status"] = "error"
    return row


# ---------------------------------------------------------------- judgement
def _conviction_score(r: dict) -> float:
    """Composite 0-100 score combining trend, RS, proximity to highs, and options risk."""
    score = 50.0
    vs50 = r.get("pct_vs_50d")
    vs200 = r.get("pct_vs_200d")
    rs = r.get("rel_strength_pct")
    off_high = r.get("pct_off_52w_high")

    if r.get("trend_stack"):
        score += 12.0
    if vs200 is not None:
        score += clamp(vs200 * 0.4, -15.0, 15.0)
    if vs50 is not None:
        score += clamp(vs50 * 0.3, -8.0, 8.0)
    if rs is not None:
        score += clamp(rs * 0.6, -18.0, 18.0)
    if off_high is not None:
        # Reward names consolidating within 15% of 52-week highs
        if off_high >= -15.0:
            score += 6.0
        elif off_high < -35.0:
            score -= 8.0

    # Options-market penalties (risk overlay can only penalize, never boost)
    if r.get("flag_borrow"):
        score -= 20.0
    if r.get("flag_skew"):
        score -= 10.0
    if r.get("flag_rich_iv"):
        score -= 10.0
    if (r.get("adv_20d_m") or 0) < MIN_ADV_M:
        score -= 8.0

    return round(clamp(score, 0.0, 100.0), 1)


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
            flags.append(f"options imply ~{level:.0f}%/yr borrow cost: verify with broker")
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
        term_slope = r.get("iv_term_slope")
        earnings_inside = days is not None and r["dte"] is not None and days <= r["dte"]

        rich_ratio = bool(iv and hv and iv / hv >= RICH_IV_RATIO and not earnings_inside)
        inverted_term = bool(
            term_slope is not None and term_slope >= TERM_INV_FLAG_PTS and not earnings_inside
        )
        r["flag_rich_iv"] = rich_ratio or inverted_term
        if rich_ratio:
            flags.append(f"IV {iv:.0f}% vs realised {hv:.0f}% with no earnings before expiry")
        elif inverted_term:
            flags.append(f"IV curve inverted (+{term_slope:.1f} pts front-vs-back) with no earnings: check catalyst")

        # Size off whichever is larger: what options expect or what just happened.
        sigma = max(iv or 0, hv)
        if sigma > 0:
            move = sigma * math.sqrt(TARGET_DTE / 365)
            r["move_30d_pct"] = rnd(move)
            r["range_low_30d"] = rnd(max(0, r["spot"] * (1 - move / 100)))
            r["range_high_30d"] = rnd(r["spot"] * (1 + move / 100))
            pos = RISK_BUDGET_PCT / move * 100
            r["max_position_pct"] = rnd(min(MAX_POSITION_PCT, pos), 1)

        r["score"] = _conviction_score(r)

        vs200, rs = r["pct_vs_200d"], r["rel_strength_pct"]
        if vs200 is None or rs is None:
            stance = "TOO_NEW"
        elif vs200 < 0 and rs < 0:
            stance = "AVOID_TREND"
            notes.append("below 200-day average and lagging sector")
        elif flags:
            stance = "CAUTION"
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
            notes.append(
                "stacked uptrend, beating sector, clean options"
                if r.get("trend_stack")
                else "uptrend, beating sector, no options warning"
            )

        if (r.get("adv_20d_m") or 0) < MIN_ADV_M:
            notes.append(f"low liquidity (~${r.get('adv_20d_m') or 0:.1f}M/d)")
        if days is not None and days <= 30:
            notes.append(f"earnings in {days}d")
        elif days is None:
            notes.append("earnings date unknown")
        if r["options_status"] == "ok" and fee_now is None:
            notes.append("quotes too wide to estimate borrow cost")
        if r["unusual_activity"]:
            notes.append(r["unusual_activity"])
        r["stance"], r["reasons"] = stance, "; ".join(flags + notes)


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
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {TABLE} ({cols}, "
        "scanned_at timestamptz, PRIMARY KEY (ticker, as_of))"
    )
    for n, t in COLUMNS.items():
        conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS {n} {t}")
    conn.execute(
        f"CREATE OR REPLACE VIEW {TABLE}_latest AS "
        f"SELECT DISTINCT ON (ticker) * FROM {TABLE} "
        f"WHERE as_of >= (SELECT max(as_of) FROM {TABLE}) - 4 "
        "ORDER BY ticker, as_of DESC"
    )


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
    sql = (
        f"INSERT INTO {TABLE} AS t ({', '.join(names)}, scanned_at) "
        f"VALUES ({', '.join(f'%({n})s' for n in names)}, now()) "
        f"ON CONFLICT (ticker, as_of) DO UPDATE SET {updates} "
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
            universe.append((
                symbol,
                {
                    "ticker": symbol,
                    "company_name": name,
                    "sub_sector": sub,
                    "key_materials": mats[:140],
                },
            ))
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
            print(
                f"[{i}/{len(universe)}] {symbol}: "
                f"{row['options_status'] if row else 'skipped (short or stale history)'}"
            )
        except Exception as exc:
            print(f"[{i}/{len(universe)}] {symbol}: FAILED {exc}")
        time.sleep(0.5)

    if not rows:
        print("Nothing analysed; database left untouched.")
        return 1
    if not dry_run:
        ensure_table(conn)
    classify(rows, load_history(conn))
    if not dry_run:
        save(conn, rows)

    df = pd.DataFrame(rows, columns=list(COLUMNS))
    df["_order"] = df["stance"].map(STANCE_ORDER.index)
    df = df.sort_values(["_order", "score", "rel_strength_pct"], ascending=[True, False, False]).drop(columns="_order")
    path = f"shortlist_{datetime.now(NY):%Y-%m-%d_%H%M}.csv"
    df.to_csv(path, index=False)

    print(
        f"\n{'TICKER':<7}{'STANCE':<15}{'SCORE':>6}{'PRICE':>9}{'vs SECT':>9}{'30d ±':>7}{'MAX POS':>9}  WHY"
    )
    for r in df.astype(object).where(df.notna(), None).to_dict("records"):
        num = lambda v, f: "-" if v is None else format(v, f)
        print(
            f"{r['ticker']:<7}{r['stance']:<15}{num(r['score'], '.1f'):>6}"
            f"{r['spot']:>9.2f}{num(r['rel_strength_pct'], '+.0f'):>8}%"
            f"{num(r['move_30d_pct'], '.0f'):>6}%{num(r['max_position_pct'], '.1f'):>8}%  {r['reasons']}"
        )

    coverage = len(rows) / len(universe)
    ok = sum(r["options_status"] == "ok" for r in rows)
    print(f"\n{len(rows)}/{len(universe)} analysed, {ok} with a usable options read. CSV: {path}")
    if coverage < 0.8:
        print("[WARN] Over 20% missing; peer comparisons are less reliable.")
        return 1
    return 0


def evaluate(conn, hold: int = 21) -> int:
    """Forward return minus benchmark, by stance, flag, and score quartile."""
    if conn.execute("SELECT to_regclass(%s)", (TABLE,)).fetchone()[0] is None:
        print("No history yet.")
        return 0
    recs = conn.execute(
        f"SELECT ticker, as_of, stance, score, flag_borrow, flag_skew, flag_rich_iv "
        f"FROM {TABLE} ORDER BY ticker, as_of"
    ).fetchall()
    df = pd.DataFrame(
        recs,
        columns=["ticker", "as_of", "stance", "score", "borrow", "skew", "rich_iv"],
    )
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
            i = closes.index.searchsorted(pd.Timestamp(rec["as_of"]), side="right")
            if i + hold >= len(closes):
                continue
            start, end = closes.index[i], closes.index[i + hold]
            excess = (closes.iloc[i + hold] / closes.iloc[i]) - (bench.asof(end) / bench.asof(start))
            results.append({**rec, "excess_pct": excess * 100})
    if not results:
        print(f"No reading is {hold} trading days old yet.")
        return 0

    out = pd.DataFrame(results)
    summary = lambda s: s.agg(
        n="size", mean="mean", median="median", beat_rate=lambda x: (x > 0).mean() * 100
    ).round(2)
    print(f"{hold}-day return minus {BENCHMARK} (%), {out['month'].nunique()} month(s)\n")
    print(summary(out.groupby("stance")["excess_pct"]).to_string())

    if out["score"].notna().sum() >= 20:
        out["score_q"] = pd.qcut(out["score"], 4, labels=["Q1 (low)", "Q2", "Q3", "Q4 (high)"], duplicates="drop")
        print("\nby composite score quartile:")
        print(summary(out.groupby("score_q", observed=False)["excess_pct"]).to_string())

    for flag in ("borrow", "skew", "rich_iv"):
        print(f"\nflag: {flag}")
        print(summary(out.groupby(flag)["excess_pct"]).to_string())
    print(
        "\nStocks in one sector move together, so n overstates the evidence. "
        "Treat under 12 months as anecdote."
    )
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
