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


def analyze_ticker_options(
    ticker: str,
    company_name: str,
    sub_sector: str,
    key_materials: str,
    session,
    stats: dict,
) -> List[dict]:
    tk = yf.Ticker(ticker, session=session)
    hist = tk.history(period="2mo", interval="1d")
    closes = (
        hist["Close"].dropna()
        if not hist.empty and "Close" in hist
        else pd.Series(dtype=float)
    )
    if len(closes) < 15:
        stats["history_empty"] += 1
        return []

    spot = safe_float(closes.iloc[-1], 0.0)
    if spot <= 0:
        stats["history_empty"] += 1
        return []

    log_rets = np.log(closes / closes.shift(1)).dropna()
    hv20 = (
        safe_float(log_rets.tail(20).std() * math.sqrt(252) * 100.0, 0.0)
        if len(log_rets) >= 5
        else 0.0
    )

    expiries = tk.options or ()
    if not expiries:
        stats["options_empty"] += 1
        return []

    today = date.today()
    valid_expiries = []
    for exp_str in expiries:
        exp_dt = datetime.strptime(exp_str, "%Y-%m-%d").date()
        dte = (exp_dt - today).days
        if 5 <= dte <= 60:
            valid_expiries.append((exp_str, exp_dt, dte))

    if not valid_expiries:
        stats["no_near_expiry"] += 1
        return []

    stats["chains_fetched"] += 1
    total_call_vol = 0
    total_put_vol = 0
    total_call_oi = 0
    total_put_oi = 0
    atm_iv_front: Optional[float] = None
    expected_move_pct: Optional[float] = None
    front_atm_call = None
    front_atm_put = None
    front_exp = valid_expiries[0]

    sweep_candidates: List[dict] = []
    oi_candidates: List[dict] = []

    for idx, (exp_str, exp_dt, dte) in enumerate(valid_expiries[:3]):
        chain = tk.option_chain(exp_str)
        calls = chain.calls.copy()
        puts = chain.puts.copy()

        total_call_vol += int(calls["volume"].fillna(0).sum()) if not calls.empty else 0
        total_put_vol += int(puts["volume"].fillna(0).sum()) if not puts.empty else 0
        total_call_oi += int(calls["openInterest"].fillna(0).sum()) if not calls.empty else 0
        total_put_oi += int(puts["openInterest"].fillna(0).sum()) if not puts.empty else 0

        if idx == 0 and not calls.empty and not puts.empty:
            front_atm_call = calls.iloc[(calls["strike"] - spot).abs().argsort()[:1]].iloc[0]
            front_atm_put = puts.iloc[(puts["strike"] - spot).abs().argsort()[:1]].iloc[0]

            c_iv = safe_float(front_atm_call.get("impliedVolatility"), 0.0) * 100.0
            p_iv = safe_float(front_atm_put.get("impliedVolatility"), 0.0) * 100.0
            valid_ivs = [v for v in (c_iv, p_iv) if 1.0 <= v <= 250.0]
            if valid_ivs:
                atm_iv_front = round(sum(valid_ivs) / len(valid_ivs), 2)

            c_bid = safe_float(front_atm_call.get("bid"), 0.0)
            c_ask = safe_float(front_atm_call.get("ask"), 0.0)
            c_mid = (c_bid + c_ask) / 2.0 if (c_bid > 0 and c_ask > 0) else safe_float(front_atm_call.get("lastPrice"), 0.0)

            p_bid = safe_float(front_atm_put.get("bid"), 0.0)
            p_ask = safe_float(front_atm_put.get("ask"), 0.0)
            p_mid = (p_bid + p_ask) / 2.0 if (p_bid > 0 and p_ask > 0) else safe_float(front_atm_put.get("lastPrice"), 0.0)

            if spot > 0 and (c_mid + p_mid) > 0:
                move = ((c_mid + p_mid) / spot) * 100.0
                if 0.1 <= move <= 100.0:
                    expected_move_pct = round(move, 2)

        for side, df in (("CALL", calls), ("PUT", puts)):
            if df.empty:
                continue
            df["vol"] = df["volume"].fillna(0).astype(int)
            df["oi"] = df["openInterest"].fillna(0).astype(int)
            near_money = df[
                (df["strike"] >= spot * 0.80) & (df["strike"] <= spot * 1.20)
            ].copy()
            if near_money.empty:
                continue

            # Tier 1: Live / Post-Close Unusual Vol/OI Sweep
            active = near_money[(near_money["vol"] >= 25) & (near_money["oi"] >= 5)].copy()
            if not active.empty:
                active["vol_oi"] = active["vol"] / active["oi"]
                sweeps = active[active["vol_oi"] >= 1.5].sort_values("vol_oi", ascending=False).head(2)
                for _, row in sweeps.iterrows():
                    vol_oi = round(safe_float(row["vol_oi"], 0.0), 2)
                    strike = safe_float(row["strike"], 0.0)
                    iv_pct = round(safe_float(row.get("impliedVolatility"), 0.0) * 100.0, 2)
                    sig_type = "Unusual Call Sweep" if side == "CALL" else "Unusual Put Sweep"
                    direction = "Bullish" if side == "CALL" else "Bearish"
                    rationale = (
                        f"[{sub_sector}] {int(row['vol']):,} vol vs {int(row['oi']):,} OI ({vol_oi}x) on "
                        f"${strike:g} {side} ({exp_str}, {dte} DTE); IV {iv_pct:.1f}% vs HV20 {hv20:.1f}%. "
                        f"Materials: {key_materials[:85]}."
                    )
                    sweep_candidates.append(
                        {
                            "ticker": ticker,
                            "company_name": company_name,
                            "spot_price": round(spot, 4),
                            "signal_type": sig_type,
                            "direction": direction,
                            "target_contract": str(row["contractSymbol"]),
                            "expiry_date": exp_dt,
                            "dte": dte,
                            "strike": strike,
                            "option_side": side,
                            "volume": int(row["vol"]),
                            "open_interest": int(row["oi"]),
                            "vol_oi_ratio": vol_oi,
                            "atm_iv_pct": atm_iv_front,
                            "hv20_pct": round(hv20, 2),
                            "expected_move_pct": expected_move_pct,
                            "rationale": rationale,
                        }
                    )

            # Tier 2: Open Interest Concentration (works when volume = 0 overnight)
            oi_walls = near_money[near_money["oi"] >= 25].sort_values("oi", ascending=False).head(1)
            for _, row in oi_walls.iterrows():
                strike = safe_float(row["strike"], 0.0)
                oi_val = int(row["oi"])
                vol_val = int(row["vol"])
                vol_oi = round(vol_val / oi_val, 2) if oi_val > 0 else 0.0
                iv_pct = round(safe_float(row.get("impliedVolatility"), 0.0) * 100.0, 2)
                sig_type = "Call OI Concentration" if side == "CALL" else "Put OI Support/Hedge"
                direction = "Bullish" if side == "CALL" else "Bearish"
                rationale = (
                    f"[{sub_sector}] {oi_val:,} open interest concentration at ${strike:g} {side} "
                    f"({exp_str}, {dte} DTE); IV {iv_pct:.1f}% vs HV20 {hv20:.1f}%. "
                    f"Materials: {key_materials[:85]}."
                )
                oi_candidates.append(
                    {
                        "ticker": ticker,
                        "company_name": company_name,
                        "spot_price": round(spot, 4),
                        "signal_type": sig_type,
                        "direction": direction,
                        "target_contract": str(row["contractSymbol"]),
                        "expiry_date": exp_dt,
                        "dte": dte,
                        "strike": strike,
                        "option_side": side,
                        "volume": vol_val,
                        "open_interest": oi_val,
                        "vol_oi_ratio": vol_oi,
                        "atm_iv_pct": atm_iv_front,
                        "hv20_pct": round(hv20, 2),
                        "expected_move_pct": expected_move_pct,
                        "rationale": rationale,
                    }
                )

    # Tier 3: Front-Month ATM IV vs HV20 Dislocation
    vol_candidates: List[dict] = []
    if atm_iv_front and atm_iv_front > 0 and hv20 > 0 and front_atm_call is not None:
        iv_spread = atm_iv_front - hv20
        exp_str, exp_dt, dte = front_exp
        if iv_spread <= -3.0:
            strike = safe_float(front_atm_call["strike"], spot)
            vol_candidates.append(
                {
                    "ticker": ticker,
                    "company_name": company_name,
                    "spot_price": round(spot, 4),
                    "signal_type": "Cheap IV vs HV20 Breakout",
                    "direction": "Bullish",
                    "target_contract": str(front_atm_call["contractSymbol"]),
                    "expiry_date": exp_dt,
                    "dte": dte,
                    "strike": strike,
                    "option_side": "CALL",
                    "volume": int(safe_float(front_atm_call.get("volume"), 0)),
                    "open_interest": int(safe_float(front_atm_call.get("openInterest"), 0)),
                    "vol_oi_ratio": 0.0,
                    "atm_iv_pct": atm_iv_front,
                    "hv20_pct": round(hv20, 2),
                    "expected_move_pct": expected_move_pct,
                    "rationale": (
                        f"[{sub_sector}] Front-month ATM IV ({atm_iv_front:.1f}%) trades {abs(iv_spread):.1f} pts BELOW "
                        f"20-day realized vol ({hv20:.1f}%) on ${strike:g} ({exp_str}, {dte} DTE)—underpriced swing convexity. "
                        f"Materials: {key_materials[:80]}."
                    ),
                }
            )
        elif iv_spread >= 6.0:
            ref_row = front_atm_put if front_atm_put is not None else front_atm_call
            strike = safe_float(ref_row["strike"], spot)
            vol_candidates.append(
                {
                    "ticker": ticker,
                    "company_name": company_name,
                    "spot_price": round(spot, 4),
                    "signal_type": "Elevated IV Premium",
                    "direction": "Neutral / Vol",
                    "target_contract": str(ref_row["contractSymbol"]),
                    "expiry_date": exp_dt,
                    "dte": dte,
                    "strike": strike,
                    "option_side": "PUT",
                    "volume": int(safe_float(ref_row.get("volume"), 0)),
                    "open_interest": int(safe_float(ref_row.get("openInterest"), 0)),
                    "vol_oi_ratio": 0.0,
                    "atm_iv_pct": atm_iv_front,
                    "hv20_pct": round(hv20, 2),
                    "expected_move_pct": expected_move_pct,
                    "rationale": (
                        f"[{sub_sector}] Front-month ATM IV ({atm_iv_front:.1f}%) carries a +{iv_spread:.1f} pt premium over "
                        f"HV20 ({hv20:.1f}%) into {exp_str} ({dte} DTE)—favorable for defined-risk credit spreads. "
                        f"Materials: {key_materials[:80]}."
                    ),
                }
            )

    chosen = sweep_candidates or oi_candidates or vol_candidates
    pcr = (
        round(total_put_vol / total_call_vol, 2)
        if total_call_vol > 0
        else (round(total_put_oi / total_call_oi, 2) if total_call_oi > 0 else None)
    )
    for c in chosen:
        c["put_call_vol_ratio"] = pcr

    chosen.sort(
        key=lambda x: (
            x["vol_oi_ratio"],
            x["open_interest"],
            abs((x["atm_iv_pct"] or 0) - (x["hv20_pct"] or 0)),
        ),
        reverse=True,
    )
    return chosen[:2]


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
        "total_vol_seen": 0,
        "total_oi_seen": 0,
    }
    try:
        us_materials_rows = get_us_advanced_materials_universe(conn)
        print(f"Scanning options chains for {len(us_materials_rows)} US advanced materials equities...")

        all_signals: List[dict] = []
        for raw_ticker, name, sub_sector, key_materials in us_materials_rows:
            ticker = clean_us_ticker(raw_ticker)
            if not ticker:
                stats["skipped_ticker"] += 1
                continue
            try:
                sigs = analyze_ticker_options(ticker, name, sub_sector, key_materials, session, stats)
                all_signals.extend(sigs)
                for s in sigs:
                    stats["total_vol_seen"] += s["volume"]
                    stats["total_oi_seen"] += s["open_interest"]
                if sigs:
                    print(
                        f"[SIGNAL] {ticker} (${sigs[0]['spot_price']:.2f}): {sigs[0]['signal_type']} | "
                        f"OI={sigs[0]['open_interest']:,} Vol={sigs[0]['volume']:,} IV={sigs[0]['atm_iv_pct']}%"
                    )
                time.sleep(0.35)
            except Exception as e:
                print(f"[WARN] {ticker}: {e}")

        print(f"Scan diagnostics: {stats}")

        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("DELETE FROM us_options_signals;")
                if all_signals:
                    cur.executemany(
                        """
                        INSERT INTO us_options_signals (
                          ticker, company_name, spot_price, signal_type, direction,
                          target_contract, expiry_date, dte, strike, option_side,
                          volume, open_interest, vol_oi_ratio, atm_iv_pct, hv20_pct,
                          expected_move_pct, put_call_vol_ratio, rationale, scanned_at
                        ) VALUES (
                          %(ticker)s, %(company_name)s, %(spot_price)s, %(signal_type)s, %(direction)s,
                          %(target_contract)s, %(expiry_date)s, %(dte)s, %(strike)s, %(option_side)s,
                          %(volume)s, %(open_interest)s, %(vol_oi_ratio)s, %(atm_iv_pct)s, %(hv20_pct)s,
                          %(expected_move_pct)s, %(put_call_vol_ratio)s, %(rationale)s, NOW()
                        );
                        """,
                        all_signals,
                    )
        print(f"Saved {len(all_signals)} US advanced materials options signals.")
    finally:
        conn.close()


if __name__ == "__main__":
    run_scanner()
