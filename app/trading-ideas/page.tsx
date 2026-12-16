import { Suspense } from "react";
import Link from "next/link";
import { connection } from "next/server";
import { neon } from "@neondatabase/serverless";

interface OptionSignal {
  id: number;
  ticker: string;
  company_name: string;
  spot_price: string;
  signal_type: string;
  direction: "Bullish" | "Bearish" | "Neutral / Vol";
  target_contract: string;
  expiry_date: string;
  dte: number;
  strike: string;
  option_side: "CALL" | "PUT";
  volume: number;
  open_interest: number;
  vol_oi_ratio: string;
  atm_iv_pct: string | null;
  hv20_pct: string | null;
  expected_move_pct: string | null;
  put_call_vol_ratio: string | null;
  rationale: string;
  scanned_at: string;
}

async function OptionsSignalsTable() {
  await connection();
  const sql = neon(process.env.DATABASE_URL!);

  const rows = (await sql`
    SELECT *
    FROM us_options_signals
    ORDER BY vol_oi_ratio DESC, volume DESC
    LIMIT 60;
  `) as OptionSignal[];

  const bullishCount = rows.filter((r) => r.direction === "Bullish").length;
  const bearishCount = rows.filter((r) => r.direction === "Bearish").length;

  return (
    <>
      <div className="mb-6 flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900">
            Trading Ideas — US Advanced Materials Options Signals
          </h1>
          <p className="mt-1 text-sm text-slate-600">
            Short-term US-listed advanced materials setups filtered by unusual Volume/OI spikes (≤45 DTE), IV vs. 20-day realized volatility, and Put/Call skew.
          </p>
        </div>
        <div className="flex gap-3 text-xs font-medium">
          <span className="rounded-full border border-emerald-200 bg-emerald-50 px-3 py-1.5 text-emerald-700">
            Bullish Sweeps: {bullishCount}
          </span>
          <span className="rounded-full border border-rose-200 bg-rose-50 px-3 py-1.5 text-rose-700">
            Bearish Sweeps: {bearishCount}
          </span>
        </div>
      </div>

      <div className="overflow-x-auto rounded-xl border border-slate-200 bg-white shadow-sm">
        <table className="min-w-full divide-y divide-slate-200 text-sm">
          <thead className="bg-slate-50 text-left text-xs font-semibold uppercase tracking-wider text-slate-500">
            <tr>
              <th className="px-4 py-3">US Ticker</th>
              <th className="px-4 py-3">Signal</th>
              <th className="px-4 py-3">Contract (DTE)</th>
              <th className="px-4 py-3 text-right">Vol / OI</th>
              <th className="px-4 py-3 text-right">ATM IV vs HV20</th>
              <th className="px-4 py-3 text-right">Impl. Move</th>
              <th className="px-4 py-3 text-right">P/C Ratio</th>
              <th className="px-4 py-3">Setup Rationale</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {rows.map((row) => (
              <tr key={row.id} className="hover:bg-slate-50/80">
                <td className="px-4 py-3 font-semibold text-slate-900">
                  <Link href={`/stocks/${row.ticker}`} className="text-blue-600 hover:underline">
                    {row.ticker}
                  </Link>
                  <div className="text-xs font-normal text-slate-500">
                    ${Number(row.spot_price).toFixed(2)}
                  </div>
                </td>
                <td className="px-4 py-3">
                  <span
                    className={`inline-flex rounded-md px-2 py-0.5 text-xs font-medium ${
                      row.direction === "Bullish"
                        ? "bg-emerald-50 text-emerald-700"
                        : "bg-rose-50 text-rose-700"
                    }`}
                  >
                    {row.signal_type}
                  </span>
                </td>
                <td className="px-4 py-3 font-mono text-xs text-slate-700">
                  ${Number(row.strike).toFixed(2)} {row.option_side}
                  <div className="text-[11px] text-slate-400">
                    {new Date(row.expiry_date).toISOString().slice(0, 10)} ({row.dte}d)
                  </div>
                </td>
                <td className="px-4 py-3 text-right font-semibold text-slate-900">
                  {Number(row.vol_oi_ratio).toFixed(1)}x
                  <div className="text-[11px] font-normal text-slate-500">
                    {row.volume.toLocaleString()} / {row.open_interest.toLocaleString()}
                  </div>
                </td>
                <td className="px-4 py-3 text-right text-xs">
                  {row.atm_iv_pct ? `${row.atm_iv_pct}%` : "—"} /{" "}
                  <span className="text-slate-500">{row.hv20_pct ? `${row.hv20_pct}%` : "—"}</span>
                </td>
                <td className="px-4 py-3 text-right text-xs font-medium text-slate-700">
                  {row.expected_move_pct ? `±${row.expected_move_pct}%` : "—"}
                </td>
                <td className="px-4 py-3 text-right text-xs text-slate-600">
                  {row.put_call_vol_ratio ?? "—"}
                </td>
                <td className="px-4 py-3 max-w-md text-xs text-slate-600">{row.rationale}</td>
              </tr>
            ))}
            {rows.length === 0 && (
              <tr>
                <td colSpan={8} className="px-4 py-10 text-center text-slate-500">
                  No US options signals populated yet. Run <code>pipeline/scan_us_options.py</code> to refresh.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </>
  );
}

export default function TradingIdeasPage() {
  return (
    <main className="mx-auto max-w-7xl px-6 py-8">
      <Suspense
        fallback={
          <div className="rounded-xl border border-slate-200 bg-white p-8 text-sm text-slate-500">
            Loading live US advanced materials options signals...
          </div>
        }
      >
        <OptionsSignalsTable />
      </Suspense>
    </main>
  );
}
