import math
import os
import time
from datetime import date, datetime
from typing import List, Optional

import numpy as np
import pandas as pd
import psycopg
import requests
import yfinance as yf


def clean_us_ticker(raw_ticker: str) -> Optional[str]:
    t = raw_ticker.strip().upper()
    if ":" in t:
        t = t.split(":")[-1].strip()
    if "." in t or not t.isalpha():
        return None
    return t


def safe_float(val, default: float = 0.0) -> float:
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def safe_opt_float(val, digits: int = 2) -> Optional[float]:
    try:
        f = float(val)
        return round(f, digits) if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def ensure_schema_columns(conn):
    with conn.cursor() as cur:
        cur.execute(
            """
            ALTER TABLE us_options_signals
              ADD COLUMN IF NOT EXISTS sub_sector TEXT,
              ADD COLUMN IF NOT EXISTS key_materials TEXT,
              ADD COLUMN IF NOT EXISTS pct_vs_50d NUMERIC,
              ADD COLUMN IF NOT EXISTS pct_off_52w_high NUMERIC,
              ADD COLUMN IF NOT EXISTS put_floor_strike NUMERIC,
              ADD COLUMN IF NOT EXISTS put_floor_oi INTEGER,
              ADD COLUMN IF NOT EXISTS call_ceiling_strike NUMERIC,
              ADD COLUMN IF NOT EXISTS call_ceiling_oi INTEGER,
              ADD COLUMN IF NOT EXISTS implied_low NUMERIC,
              ADD COLUMN IF NOT EXISTS implied_high NUMERIC,
              ADD COLUMN IF NOT EXISTS next_earnings_date DATE,
              ADD COLUMN IF NOT EXISTS earnings_before_expiry BOOLEAN DEFAULT FALSE;
            """
        )


def get_us_advanced_materials_universe(conn) -> List[tuple]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
              e.ticker,
              e.company_name,
              COALESCE(e.sub_sector, 'Advanced Materials') AS sub_sector,
              COALESCE(
                STRING_AGG(DISTINCT m.canonical_name, ', ' ORDER BY m.canonical_name)
                  FILTER (WHERE m.tier = 'T2'),
                e.sub_sector,
                'Advanced Materials'
              ) AS key_materials
            FROM equities_universe e
            LEFT JOIN company_material_links cml
              ON cml.ticker = e.ticker AND cml.role = 'sells'
            LEFT JOIN materials m
              ON m.id = cml.material_id
            WHERE e.ticker !~ '\\.'
            GROUP BY e.ticker, e.company_name, e.sub_sector, e.market_cap_usd
            ORDER BY e.market_cap_usd DESC NULLS LAST, e.ticker ASC;
            """
        )
        return cur.fetchall()


def build_yf_session():
    try:
        from curl_cffi import requests as cffi_requests
        return cffi_requests.Session(impersonate="chrome")
    except Exception:
        s = requests.Session()
        s.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                )
            }
        )
        return s


def get_next_earnings_date(tk: yf.Ticker, today: date) -> Optional[date]:
    try:
        cal = tk.get_calendar()
        if not cal:
            return None
        raw_dates = None
        if isinstance(cal, dict):
            raw_dates = cal.get("Earnings Date")
        elif isinstance(cal, pd.DataFrame) and "Earnings Date" in cal.index:
            raw_dates = cal.loc["Earnings Date"].tolist()

        if not raw_dates:
            return None
        if not isinstance(raw_dates, (list, tuple)):
            raw_dates = [raw_dates]

        upcoming: List[date] = []
        for item in raw_dates:
            dt: Optional[date] = None
            if isinstance(item, datetime):
                dt = item.date()
            elif isinstance(item, date):
                dt = item
            elif isinstance(item, pd.Timestamp):
                dt = item.date()
            elif isinstance(item, str):
                try:
                    dt = datetime.strptime(item[:10], "%Y-%m-%d").date()
                except ValueError:
                    dt = None
            if dt and dt >= today:
                upcoming.append(dt)
        return min(upcoming) if upcoming else None
    except Exception:
        return None


def analyze_ticker_equity_positioning(
    ticker: str,
    company_name: str,
    sub_sector: str,
    key_materials: str,
    session,
    stats: dict,
) -> Optional[dict]:
    tk = yf.Ticker(ticker, session=session)
    hist = tk.history(period="1y", interval="1d")
    closes = (
        hist["Close"].dropna()
        if not hist.empty and "Close" in hist
        else pd.Series(dtype=float)
    )
    if len(closes) < 20:
        stats["history_empty"] += 1
        return None

    spot = safe_float(closes.iloc[-1], 0.0)
    if spot <= 0:
        stats["history_empty"] += 1
        return None

    # 1. Equity Trend Context (vs 50D SMA & 52W High)
    sma50 = safe_float(closes.tail(50).mean(), 0.0) if len(closes) >= 20 else 0.0
    pct_vs_50d = safe_opt_float(((spot / sma50) - 1.0) * 100.0, 2) if sma50 > 0 else None

    high_52w = safe_float(closes.max(), 0.0)
    pct_off_52w_high = safe_opt_float(((spot / high_52w) - 1.0) * 100.0, 2) if high_52w > 0 else None

    log_rets = np.log(closes / closes.shift(1)).dropna()
    hv20 = (
        safe_float(log_rets.tail(20).std() * math.sqrt(252) * 100.0, 0.0)
        if len(log_rets) >= 5
        else 0.0
    )

    expiries = tk.options or ()
    if not expiries:
        stats["options_empty"] += 1
        return None

    today = date.today()
    valid_expiries = []
    for exp_str in expiries:
        exp_dt = datetime.strptime(exp_str, "%Y-%m-%d").date()
        dte = (exp_dt - today).days
        if 7 <= dte <= 65:
            valid_expiries.append((exp_str, exp_dt, dte))

    if not valid_expiries:
        stats["no_near_expiry"] += 1
        return None

    stats["chains_fetched"] += 1

    # Pick an expiry closest to ~30 DTE for clean implied-range & ATM IV readings
    ref_exp = min(valid_expiries, key=lambda x: abs(x[2] - 30))
    ref_exp_str, ref_exp_dt, ref_dte = ref_exp

    next_earnings = get_next_earnings_date(tk, today)
    earnings_before_expiry = bool(next_earnings and next_earnings <= ref_exp_dt)

    total_call_vol = 0
    total_put_vol = 0
    total_call_oi = 0
    total_put_oi = 0

    atm_iv_ref: Optional[float] = None
    expected_move_pct: Optional[float] = None
    implied_low: Optional[float] = None
    implied_high: Optional[float] = None

    # Aggregate OI by strike across near-term chains to find institutional Put Floor & Call Ceiling
    put_oi_by_strike: dict[float, int] = {}
    call_oi_by_strike: dict[float, int] = {}

    best_call_sweep: Optional[dict] = None
    best_put_sweep: Optional[dict] = None
    fallback_contract = f"{ticker}_{ref_exp_str}"

    # Scan up to 3 expiries, always including the ~30 DTE reference expiry
    scan_expiries = [ref_exp] + [e for e in valid_expiries if e[0] != ref_exp_str][:2]

    for exp_str, exp_dt, dte in scan_expiries:
        chain = tk.option_chain(exp_str)
        calls = chain.calls.copy()
        puts = chain.puts.copy()

        total_call_vol += int(calls["volume"].fillna(0).sum()) if not calls.empty else 0
        total_put_vol += int(puts["volume"].fillna(0).sum()) if not puts.empty else 0
        total_call_oi += int(calls["openInterest"].fillna(0).sum()) if not calls.empty else 0
        total_put_oi += int(puts["openInterest"].fillna(0).sum()) if not puts.empty else 0

        # Compute ATM IV & Implied Price Range on the ~30 DTE reference expiry
        if exp_str == ref_exp_str and not calls.empty and not puts.empty:
            atm_call = calls.iloc[(calls["strike"] - spot).abs().argsort()[:1]].iloc[0]
            atm_put = puts.iloc[(puts["strike"] - spot).abs().argsort()[:1]].iloc[0]
            fallback_contract = str(atm_call.get("contractSymbol") or fallback_contract)

            c_iv = safe_float(atm_call.get("impliedVolatility"), 0.0) * 100.0
            p_iv = safe_float(atm_put.get("impliedVolatility"), 0.0) * 100.0
            valid_ivs = [v for v in (c_iv, p_iv) if 1.0 <= v <= 250.0]
            if valid_ivs:
                atm_iv_ref = round(sum(valid_ivs) / len(valid_ivs), 2)

            c_bid = safe_float(atm_call.get("bid"), 0.0)
            c_ask = safe_float(atm_call.get("ask"), 0.0)
            c_mid = (c_bid + c_ask) / 2.0 if (c_bid > 0 and c_ask > 0) else safe_float(atm_call.get("lastPrice"), 0.0)

            p_bid = safe_float(atm_put.get("bid"), 0.0)
            p_ask = safe_float(atm_put.get("ask"), 0.0)
            p_mid = (p_bid + p_ask) / 2.0 if (p_bid > 0 and p_ask > 0) else safe_float(atm_put.get("lastPrice"), 0.0)

            if spot > 0 and (c_mid + p_mid) > 0:
                move = ((c_mid + p_mid) / spot) * 100.0
                if 0.5 <= move <= 80.0:
                    expected_move_pct = round(move, 2)
                    implied_low = round(spot * (1.0 - move / 100.0), 2)
                    implied_high = round(spot * (1.0 + move / 100.0), 2)

        # Accumulate Put Floor (<= spot) & Call Ceiling (>= spot) within ±25% of spot
        if not puts.empty:
            puts["vol"] = puts["volume"].fillna(0).astype(int)
            puts["oi"] = puts["openInterest"].fillna(0).astype(int)
            floor_band = puts[(puts["strike"] >= spot * 0.75) & (puts["strike"] <= spot * 1.01)]
            for _, r in floor_band.iterrows():
                st = safe_float(r["strike"], 0.0)
                if st > 0 and int(r["oi"]) > 0:
                    put_oi_by_strike[st] = put_oi_by_strike.get(st, 0) + int(r["oi"])

            active_puts = puts[
                (puts["strike"] >= spot * 0.80)
                & (puts["strike"] <= spot * 1.10)
                & (puts["vol"] >= 30)
                & (puts["oi"] >= 10)
            ].copy()
            if not active_puts.empty:
                active_puts["vol_oi"] = active_puts["vol"] / active_puts["oi"]
                top_p = active_puts[active_puts["vol_oi"] >= 1.5].sort_values("vol_oi", ascending=False).head(1)
                if not top_p.empty:
                    row = top_p.iloc[0]
                    cand = {
                        "vol_oi": round(safe_float(row["vol_oi"], 0.0), 2),
                        "vol": int(row["vol"]),
                        "oi": int(row["oi"]),
                        "strike": safe_float(row["strike"], spot),
                        "contract": str(row["contractSymbol"]),
                        "exp_dt": exp_dt,
                        "dte": dte,
                    }
                    if not best_put_sweep or cand["vol_oi"] > best_put_sweep["vol_oi"]:
                        best_put_sweep = cand

        if not calls.empty:
            calls["vol"] = calls["volume"].fillna(0).astype(int)
            calls["oi"] = calls["openInterest"].fillna(0).astype(int)
            ceil_band = calls[(calls["strike"] >= spot * 0.99) & (calls["strike"] <= spot * 1.25)]
            for _, r in ceil_band.iterrows():
                st = safe_float(r["strike"], 0.0)
                if st > 0 and int(r["oi"]) > 0:
                    call_oi_by_strike[st] = call_oi_by_strike.get(st, 0) + int(r["oi"])

            active_calls = calls[
                (calls["strike"] >= spot * 0.90)
                & (calls["strike"] <= spot * 1.20)
                & (calls["vol"] >= 30)
                & (calls["oi"] >= 10)
            ].copy()
            if not active_calls.empty:
                active_calls["vol_oi"] = active_calls["vol"] / active_calls["oi"]
                top_c = active_calls[active_calls["vol_oi"] >= 1.5].sort_values("vol_oi", ascending=False).head(1)
                if not top_c.empty:
                    row = top_c.iloc[0]
                    cand = {
                        "vol_oi": round(safe_float(row["vol_oi"], 0.0), 2),
                        "vol": int(row["vol"]),
                        "oi": int(row["oi"]),
                        "strike": safe_float(row["strike"], spot),
                        "contract": str(row["contractSymbol"]),
                        "exp_dt": exp_dt,
                        "dte": dte,
                    }
                    if not best_call_sweep or cand["vol_oi"] > best_call_sweep["vol_oi"]:
                        best_call_sweep = cand

    put_floor_strike, put_floor_oi = (
        max(put_oi_by_strike.items(), key=lambda kv: kv[1])
        if put_oi_by_strike
        else (None, 0)
    )
    call_ceiling_strike, call_ceiling_oi = (
        max(call_oi_by_strike.items(), key=lambda kv: kv[1])
        if call_oi_by_strike
        else (None, 0)
    )

    pcr = (
        round(total_put_vol / total_call_vol, 2)
        if total_call_vol > 0
        else (round(total_put_oi / total_call_oi, 2) if total_call_oi > 0 else None)
    )
    iv_spread = (atm_iv_ref - hv20) if (atm_iv_ref is not None and hv20 > 0) else 0.0

    # Classify Equity Positioning Signal (1 clean signal per stock)
    target_contract = fallback_contract
    target_expiry = ref_exp_dt
    target_dte = ref_dte
    target_strike = round(spot, 2)
    option_side = "CALL"
    sig_vol = total_call_vol + total_put_vol
    sig_oi = total_call_oi + total_put_oi
    sig_vol_oi = 0.0

    if best_call_sweep and (not best_put_sweep or best_call_sweep["vol_oi"] >= best_put_sweep["vol_oi"]):
        signal_type = "Call Accumulation"
        direction = "Bullish"
        target_contract = best_call_sweep["contract"]
        target_expiry = best_call_sweep["exp_dt"]
        target_dte = best_call_sweep["dte"]
        target_strike = best_call_sweep["strike"]
        option_side = "CALL"
        sig_vol = best_call_sweep["vol"]
        sig_oi = best_call_sweep["oi"]
        sig_vol_oi = best_call_sweep["vol_oi"]
        flow_note = (
            f"Fresh call sweep ({sig_vol:,} vol vs {sig_oi:,} OI, {sig_vol_oi}x) at "
            f"${target_strike:g} ({target_dte}d)."
        )
    elif best_put_sweep:
        signal_type = "Hedging Spike"
        direction = "Bearish"
        target_contract = best_put_sweep["contract"]
        target_expiry = best_put_sweep["exp_dt"]
        target_dte = best_put_sweep["dte"]
        target_strike = best_put_sweep["strike"]
        option_side = "PUT"
        sig_vol = best_put_sweep["vol"]
        sig_oi = best_put_sweep["oi"]
        sig_vol_oi = best_put_sweep["vol_oi"]
        flow_note = (
            f"Fresh put hedging spike ({sig_vol:,} vol vs {sig_oi:,} OI, {sig_vol_oi}x) at "
            f"${target_strike:g} ({target_dte}d)."
        )
    elif pcr is not None and pcr <= 0.65:
        signal_type = "Bullish Skew"
        direction = "Bullish"
        flow_note = f"Call-heavy positioning (P/C {pcr:.2f}) across near-term expiries."
    elif pcr is not None and pcr >= 1.25:
        signal_type = "Heavy Hedging"
        direction = "Bearish"
        option_side = "PUT"
        flow_note = f"Elevated put hedging (P/C {pcr:.2f})—caution before adding shares."
    elif iv_spread >= 8.0:
        signal_type = "Event / IV Risk"
        direction = "Neutral / Vol"
        flow_note = (
            f"ATM IV ({atm_iv_ref:.1f}%) sits +{iv_spread:.1f} pts above HV20 ({hv20:.1f}%)—"
            + ("earnings event priced in." if earnings_before_expiry else "unannounced catalyst/volatility priced in.")
        )
    elif iv_spread <= -3.0:
        signal_type = "Quiet / Low Vol"
        direction = "Neutral / Vol"
        flow_note = (
            f"ATM IV ({atm_iv_ref:.1f}%) trades {abs(iv_spread):.1f} pts below HV20 ({hv20:.1f}%)—"
            "calm options pricing relative to recent share movement."
        )
    else:
        signal_type = "Balanced Flow"
        direction = "Neutral / Vol"
        flow_note = "Balanced positioning with no unusual hedging or sweep activity."

    return {
        "ticker": ticker,
        "company_name": company_name,
        "sub_sector": sub_sector,
        "key_materials": key_materials[:140],
        "spot_price": round(spot, 4),
        "signal_type": signal_type,
        "direction": direction,
        "target_contract": target_contract,
        "expiry_date": target_expiry,
        "dte": target_dte,
        "strike": target_strike,
        "option_side": option_side,
        "volume": sig_vol,
        "open_interest": sig_oi,
        "vol_oi_ratio": sig_vol_oi,
        "atm_iv_pct": atm_iv_ref,
        "hv20_pct": round(hv20, 2),
        "expected_move_pct": expected_move_pct,
        "put_call_vol_ratio": pcr,
        "pct_vs_50d": pct_vs_50d,
        "pct_off_52w_high": pct_off_52w_high,
        "put_floor_strike": put_floor_strike,
        "put_floor_oi": put_floor_oi,
        "call_ceiling_strike": call_ceiling_strike,
        "call_ceiling_oi": call_ceiling_oi,
        "implied_low": implied_low,
        "implied_high": implied_high,
        "next_earnings_date": next_earnings,
        "earnings_before_expiry": earnings_before_expiry,
        "rationale": flow_note,
    }


def run_scanner():
    db_url = os.environ["DATABASE_URL"]
    conn = psycopg.connect(db_url, autocommit=True)
    session = build_yf_session()
    stats = {
        "skipped_ticker": 0,
        "history_empty": 0,
        "options_empty": 0,
        "no_near_expiry": 0,
        "chains_fetched": 0,
    }
    try:
        ensure_schema_columns(conn)
        us_materials_rows = get_us_advanced_materials_universe(conn)
        print(f"Scanning equity positioning & options levels for {len(us_materials_rows)} US advanced materials equities...")

        all_rows: List[dict] = []
        for raw_ticker, name, sub_sector, key_materials in us_materials_rows:
            ticker = clean_us_ticker(raw_ticker)
            if not ticker:
                stats["skipped_ticker"] += 1
                continue
            try:
                row = analyze_ticker_equity_positioning(
                    ticker, name, sub_sector, key_materials, session, stats
                )
                if row:
                    all_rows.append(row)
                    print(
                        f"[OK] {ticker} (${row['spot_price']:.2f}): {row['signal_type']} | "
                        f"Floor={row['put_floor_strike']} Ceil={row['call_ceiling_strike']} "
                        f"Move=±{row['expected_move_pct']}% Earn={row['next_earnings_date']}"
                    )
                time.sleep(0.35)
            except Exception as e:
                print(f"[WARN] {ticker}: {e}")

        print(f"Scan diagnostics: {stats}")

        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("DELETE FROM us_options_signals;")
                if all_rows:
                    cur.executemany(
                        """
                        INSERT INTO us_options_signals (
                          ticker, company_name, sub_sector, key_materials, spot_price,
                          signal_type, direction, target_contract, expiry_date, dte,
                          strike, option_side, volume, open_interest, vol_oi_ratio,
                          atm_iv_pct, hv20_pct, expected_move_pct, put_call_vol_ratio,
                          pct_vs_50d, pct_off_52w_high, put_floor_strike, put_floor_oi,
                          call_ceiling_strike, call_ceiling_oi, implied_low, implied_high,
                          next_earnings_date, earnings_before_expiry, rationale, scanned_at
                        ) VALUES (
                          %(ticker)s, %(company_name)s, %(sub_sector)s, %(key_materials)s, %(spot_price)s,
                          %(signal_type)s, %(direction)s, %(target_contract)s, %(expiry_date)s, %(dte)s,
                          %(strike)s, %(option_side)s, %(volume)s, %(open_interest)s, %(vol_oi_ratio)s,
                          %(atm_iv_pct)s, %(hv20_pct)s, %(expected_move_pct)s, %(put_call_vol_ratio)s,
                          %(pct_vs_50d)s, %(pct_off_52w_high)s, %(put_floor_strike)s, %(put_floor_oi)s,
                          %(call_ceiling_strike)s, %(call_ceiling_oi)s, %(implied_low)s, %(implied_high)s,
                          %(next_earnings_date)s, %(earnings_before_expiry)s, %(rationale)s, NOW()
                        );
                        """,
                        all_rows,
                    )
        print(f"Saved {len(all_rows)} US advanced materials equity positioning profiles.")
    finally:
        conn.close()


if __name__ == "__main__":
    run_scanner()
