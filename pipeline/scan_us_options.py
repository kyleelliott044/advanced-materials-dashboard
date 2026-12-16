import math
import os
import time
from datetime import date, datetime
from typing import List, Optional

import numpy as np
import psycopg
import requests
import yfinance as yf


def clean_us_ticker(raw_ticker: str) -> Optional[str]:
    t = raw_ticker.strip().upper()
    if ":" in t:
        t = t.split(":")[-1].strip()
    # Exclude foreign exchange suffixes (.PA, .DE, .TW, .T, .L, .TO)
    if "." in t or not t.isalpha():
        return None
    return t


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
    if hist.empty or len(hist) < 15:
        stats["history_empty"] += 1
        return []

    spot = float(hist["Close"].iloc[-1])
    log_rets = np.log(hist["Close"] / hist["Close"].shift(1)).dropna()
    hv20 = float(log_rets.tail(20).std() * math.sqrt(252) * 100.0) if len(log_rets) >= 5 else 0.0

    expiries = tk.options or ()
    if not expiries:
        stats["options_empty"] += 1
        return []

    today = date.today()
    valid_expiries = []
    for exp_str in expiries:
        exp_dt = datetime.strptime(exp_str, "%Y-%m-%d").date()
        dte = (exp_dt - today).days
        if 1 <= dte <= 60:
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
    sweep_candidates: List[dict] = []
    oi_candidates: List[dict] = []

    for idx, (exp_str, exp_dt, dte) in enumerate(valid_expiries[:3]):
        chain = tk.option_chain(exp_str)
        calls = chain.calls.copy()
        puts = chain.puts.copy()

        total_call_vol += int(calls["volume"].fillna(0).sum())
        total_put_vol += int(puts["volume"].fillna(0).sum())
        total_call_oi += int(calls["openInterest"].fillna(0).sum())
        total_put_oi += int(puts["openInterest"].fillna(0).sum())

        if idx == 0 and not calls.empty and not puts.empty:
            atm_call = calls.iloc[(calls["strike"] - spot).abs().argsort()[:1]].iloc[0]
            atm_put = puts.iloc[(puts["strike"] - spot).abs().argsort()[:1]].iloc[0]
            c_iv = float(atm_call.get("impliedVolatility") or 0) * 100.0
            p_iv = float(atm_put.get("impliedVolatility") or 0) * 100.0
            if c_iv > 0 and p_iv > 0:
                atm_iv_front = round((c_iv + p_iv) / 2.0, 2)
            c_mid = (float(atm_call.get("bid") or 0) + float(atm_call.get("ask") or 0)) / 2.0 or float(
                atm_call.get("lastPrice") or 0
            )
            p_mid = (float(atm_put.get("bid") or 0) + float(atm_put.get("ask") or 0)) / 2.0 or float(
                atm_put.get("lastPrice") or 0
            )
            if spot > 0 and (c_mid + p_mid) > 0:
                expected_move_pct = round(((c_mid + p_mid) / spot) * 100.0, 2)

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
            active = near_money[(near_money["vol"] >= 40) & (near_money["oi"] >= 10)].copy()
            if not active.empty:
                active["vol_oi"] = active["vol"] / active["oi"]
                sweeps = active[active["vol_oi"] >= 1.5].sort_values("vol_oi", ascending=False).head(2)
                for _, row in sweeps.iterrows():
                    vol_oi = round(float(row["vol_oi"]), 2)
                    strike = float(row["strike"])
                    iv_pct = round(float(row.get("impliedVolatility") or 0) * 100.0, 2)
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

            # Tier 2: Open Interest Concentration (works 24/7 even when overnight volume = 0)
            oi_walls = near_money[near_money["oi"] >= 50].sort_values("oi", ascending=False).head(1)
            for _, row in oi_walls.iterrows():
                strike = float(row["strike"])
                oi_val = int(row["oi"])
                vol_val = int(row["vol"])
                vol_oi = round(vol_val / oi_val, 2) if oi_val > 0 else 0.0
                iv_pct = round(float(row.get("impliedVolatility") or 0) * 100.0, 2)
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

    chosen = sweep_candidates if sweep_candidates else oi_candidates
    pcr = (
        round(total_put_vol / total_call_vol, 2)
        if total_call_vol > 0
        else (round(total_put_oi / total_call_oi, 2) if total_call_oi > 0 else None)
    )
    for c in chosen:
        c["put_call_vol_ratio"] = pcr

    chosen.sort(key=lambda x: (x["vol_oi_ratio"], x["open_interest"]), reverse=True)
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
                if sigs:
                    print(
                        f"[SIGNAL] {ticker}: {sigs[0]['signal_type']} | "
                        f"OI={sigs[0]['open_interest']:,} Vol={sigs[0]['volume']:,}"
                    )
                time.sleep(0.4)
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
