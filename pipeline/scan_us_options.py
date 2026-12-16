import math
import os
import time
from datetime import date, datetime
from typing import List, Optional

import numpy as np
import psycopg
import yfinance as yf


def is_us_ticker(ticker: str) -> bool:
    """Strictly allow US-listed tickers (no foreign exchange dot suffixes like .PA, .DE, .TW, .T)."""
    t = ticker.strip().upper()
    return "." not in t and t.isalpha()


def get_us_advanced_materials_universe(conn) -> List[tuple]:
    """
    Pulls ONLY US-listed companies from your tracked advanced materials universe,
    along with their primary sub-sector and top linked T2 materials.
    """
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


def analyze_ticker_options(
    ticker: str,
    company_name: str,
    sub_sector: str,
    key_materials: str,
) -> List[dict]:
    tk = yf.Ticker(ticker)
    hist = tk.history(period="2mo", interval="1d")
    if hist.empty or len(hist) < 21:
        return []

    spot = float(hist["Close"].iloc[-1])
    log_rets = np.log(hist["Close"] / hist["Close"].shift(1)).dropna()
    hv20 = float(log_rets.tail(20).std() * math.sqrt(252) * 100.0)

    expiries = tk.options or ()
    today = date.today()
    valid_expiries = []
    for exp_str in expiries:
        exp_dt = datetime.strptime(exp_str, "%Y-%m-%d").date()
        dte = (exp_dt - today).days
        if 1 <= dte <= 45:
            valid_expiries.append((exp_str, exp_dt, dte))

    if not valid_expiries:
        return []

    total_call_vol = 0
    total_put_vol = 0
    atm_iv_front: Optional[float] = None
    expected_move_pct: Optional[float] = None
    candidates: List[dict] = []

    for idx, (exp_str, exp_dt, dte) in enumerate(valid_expiries[:3]):
        chain = tk.option_chain(exp_str)
        calls = chain.calls.copy()
        puts = chain.puts.copy()

        total_call_vol += int(calls["volume"].fillna(0).sum())
        total_put_vol += int(puts["volume"].fillna(0).sum())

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
            # Threshold tuned for mid/large-cap advanced materials liquidity
            liq = df[
                (df["vol"] >= 100)
                & (df["oi"] >= 15)
                & (df["strike"] >= spot * 0.80)
                & (df["strike"] <= spot * 1.20)
            ].copy()
            if liq.empty:
                continue
            liq["vol_oi"] = liq["vol"] / liq["oi"]
            unusual = liq[liq["vol_oi"] >= 2.0].sort_values("vol_oi", ascending=False).head(2)

            for _, row in unusual.iterrows():
                vol_oi = round(float(row["vol_oi"]), 2)
                strike = float(row["strike"])
                c_sym = str(row["contractSymbol"])
                iv_pct = round(float(row.get("impliedVolatility") or 0) * 100.0, 2)

                sig_type = "Unusual Call Sweep" if side == "CALL" else "Unusual Put Sweep"
                direction = "Bullish" if side == "CALL" else "Bearish"
                rationale = (
                    f"[{sub_sector}] {int(row['vol']):,} vol vs {int(row['oi']):,} OI ({vol_oi}x) on "
                    f"${strike:g} {side} ({exp_str}, {dte} DTE); IV {iv_pct:.1f}% vs HV20 {hv20:.1f}%. "
                    f"Exposure: {key_materials[:90]}."
                )

                candidates.append(
                    {
                        "ticker": ticker,
                        "company_name": company_name,
                        "spot_price": round(spot, 4),
                        "signal_type": sig_type,
                        "direction": direction,
                        "target_contract": c_sym,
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

    pcr = round(total_put_vol / total_call_vol, 2) if total_call_vol > 0 else None
    for c in candidates:
        c["put_call_vol_ratio"] = pcr

    candidates.sort(key=lambda x: x["vol_oi_ratio"], reverse=True)
    return candidates[:2]


def run_scanner():
    db_url = os.environ["DATABASE_URL"]
    conn = psycopg.connect(db_url, autocommit=True)
    try:
        us_materials_rows = get_us_advanced_materials_universe(conn)
        print(f"Scanning options chains for {len(us_materials_rows)} US advanced materials equities...")

        all_signals: List[dict] = []
        for ticker, name, sub_sector, key_materials in us_materials_rows:
            if not is_us_ticker(ticker):
                continue
            try:
                sigs = analyze_ticker_options(ticker, name, sub_sector, key_materials)
                all_signals.extend(sigs)
                if sigs:
                    print(f"[SIGNAL] {ticker}: {len(sigs)} setup(s) | top Vol/OI={sigs[0]['vol_oi_ratio']}x")
                time.sleep(0.35)
            except Exception as e:
                print(f"[WARN] {ticker}: {e}")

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
