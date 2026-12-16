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

interface TickerSignalGroup {
  ticker: string;
  company_name: string;
  spot_price: number;
  atm_iv_pct: string | null;
  hv20_pct: string | null;
  expected_move_pct: string | null;
  put_call_vol_ratio: string | null;
  signals: OptionSignal[];
}

function groupByTicker(rows: OptionSignal[]): TickerSignalGroup[] {
  const map = new Map<string, TickerSignalGroup>();

  for (const row of rows) {
    const existing = map.get(row.ticker);
    if (existing) {
      existing.signals.push(row);
    } else {
      map.set(row.ticker, {
        ticker: row.ticker,
        company_name: row.company_name,
        spot_price: Number(row.spot_price),
        atm_iv_pct: row.atm_iv_pct,
        hv20_pct: row.hv20_pct,
        expected_move_pct: row.expected_move_pct,
        put_call_vol_ratio: row.put_call_vol_ratio,
        signals: [row],
      });
    }
  }

  return Array.from(map.values());
}

async function OptionsSignalsTable() {
  await connection();
  const sql = neon(process.env.DATABASE_URL!);

  const rows = (await sql`
    SELECT *
    FROM us_options_signals
    ORDER BY vol_oi_ratio DESC, open_interest DESC
    LIMIT 100;
  `.catch(() => [])) as OptionSignal[];

  const groups = groupByTicker(rows);
  const bullishCount = rows.filter((r) => r.direction === "Bullish").length;
  const bearishCount = rows.filter((r) => r.direction === "Bearish").length;
  const volCount = rows.filter((r) => r.direction === "Neutral / Vol").length;
  const latestScan = rows[0]?.scanned_at
    ? new Date(rows[0].scanned_at).toISOString().replace("T", " ").slice(0, 16) + " UTC"
    : "Not yet scanned";

  return (
    <>
      <div className="mb-6 flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold tracking-tight text-slate-100 font-mono">
            Trading Ideas — US Advanced Materials Options Signals
          </h1>
          <p className="mt-1 text-xs text-slate-400">
            {groups.length} US tickers ({rows.length} setups, &le;60 DTE) grouped by ticker and ranked by Vol/OI sweeps &amp; OI concentration. Last scan:{" "}
            <span className="font-mono text-slate-300">{latestScan}</span>
          </p>
        </div>
        <div className="flex flex-wrap gap-2.5 text-xs font-mono">
          <span className="rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-3 py-1.5 text-emerald-300">
            Bullish: {bullishCount}
          </span>
          <span className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-3 py-1.5 text-rose-300">
            Bearish: {bearishCount}
          </span>
          <span className="rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-1.5 text-amber-300">
            Vol / Neutral: {volCount}
          </span>
        </div>
      </div>

      <div className="overflow-x-auto rounded-xl border border-slate-800 bg-[#0d1320]">
        <table className="min-w-full text-xs">
          <thead className="bg-[#0b101b] text-left font-mono text-[11px] uppercase tracking-wider text-slate-400 border-b border-slate-800">
            <tr>
              <th className="px-4 py-3">US Ticker</th>
              <th className="px-4 py-3">Signal</th>
              <th className="px-4 py-3">Contract (DTE)</th>
              <th className="px-4 py-3 text-right">Vol / OI</th>
              <th className="px-4 py-3 text-right">ATM IV vs HV20</th>
              <th className="px-4 py-3 text-right">Impl. Move</th>
              <th className="px-4 py-3 text-right">P/C Ratio</th>
              <th className="px-4 py-3">Material Exposure &amp; Setup</th>
            </tr>
          </thead>

          {groups.length === 0 ? (
            <tbody>
              <tr>
                <td colSpan={8} className="px-4 py-10 text-center font-mono text-slate-400">
                  No US advanced materials options signals populated yet. Run{" "}
                  <code className="text-sky-400">python pipeline/scan_us_options.py</code> to refresh.
                </td>
              </tr>
            </tbody>
          ) : (
            groups.map((group, groupIdx) => (
              <tbody
                key={group.ticker}
                className={groupIdx > 0 ? "border-t border-slate-700/80" : ""}
              >
                {group.signals.map((row, idx) => (
                  <tr
                    key={row.id}
                    className={`hover:bg-slate-800/40 transition-colors ${
                      idx > 0 ? "border-t border-slate-800/50" : ""
                    }`}
                  >
                    {idx === 0 && (
                      <td
                        rowSpan={group.signals.length}
                        className="px-4 py-3 align-top font-mono font-semibold text-slate-100 border-r border-slate-800/60 bg-[#0b101b]/40"
                      >
                        <div className="flex items-center gap-2">
                          <Link href="/" className="text-sky-400 hover:underline">
                            {group.ticker}
                          </Link>
                          {group.signals.length > 1 && (
                            <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] font-normal text-slate-400">
                              {group.signals.length}
                            </span>
                          )}
                        </div>
                        <div className="mt-0.5 text-[11px] font-normal text-slate-400">
                          {Number.isFinite(group.spot_price) && group.spot_price > 0
                            ? `$${group.spot_price.toFixed(2)}`
                            : "—"}
                        </div>
                      </td>
                    )}

                    <td className="px-4 py-3">
                      <span
                        className={`inline-flex rounded-md px-2 py-0.5 font-mono text-[11px] font-medium ${
                          row.direction === "Bullish"
                            ? "bg-emerald-500/15 text-emerald-300 border border-emerald-500/30"
                            : row.direction === "Bearish"
                            ? "bg-rose-500/15 text-rose-300 border border-rose-500/30"
                            : "bg-amber-500/15 text-amber-300 border border-amber-500/30"
                        }`}
                      >
                        {row.signal_type}
                      </span>
                    </td>

                    <td className="px-4 py-3 font-mono text-slate-200">
                      ${Number(row.strike).toFixed(2)} {row.option_side}
                      <div className="text-[11px] text-slate-500">
                        {new Date(row.expiry_date).toISOString().slice(0, 10)} ({row.dte}d)
                      </div>
                    </td>

                    <td className="px-4 py-3 text-right font-mono font-semibold text-slate-100">
                      {Number(row.vol_oi_ratio) > 0
                        ? `${Number(row.vol_oi_ratio).toFixed(2)}x`
                        : "OI Wall"}
                      <div className="text-[11px] font-normal text-slate-400">
                        {row.volume.toLocaleString()} / {row.open_interest.toLocaleString()}
                      </div>
                    </td>

                    {idx === 0 && (
                      <>
                        <td
                          rowSpan={group.signals.length}
                          className="px-4 py-3 align-top text-right font-mono text-slate-200"
                        >
                          {group.atm_iv_pct ? `${group.atm_iv_pct}%` : "—"} /{" "}
                          <span className="text-slate-400">
                            {group.hv20_pct ? `${group.hv20_pct}%` : "—"}
                          </span>
                        </td>
                        <td
                          rowSpan={group.signals.length}
                          className="px-4 py-3 align-top text-right font-mono text-slate-200"
                        >
                          {group.expected_move_pct ? `±${group.expected_move_pct}%` : "—"}
                        </td>
                        <td
                          rowSpan={group.signals.length}
                          className="px-4 py-3 align-top text-right font-mono text-slate-300"
                        >
                          {group.put_call_vol_ratio ?? "—"}
                        </td>
                      </>
                    )}

                    <td className="px-4 py-3 max-w-md text-slate-300 leading-relaxed">
                      {row.rationale}
                    </td>
                  </tr>
                ))}
              </tbody>
            ))
          )}
        </table>
      </div>
    </>
  );
}

export default function TradingIdeasPage() {
  return (
    <div className="min-h-screen bg-[#090d16] text-slate-100">
      <header className="sticky top-0 z-40 border-b border-slate-800/80 bg-[#0b101b]/95 backdrop-blur">
        <div className="mx-auto flex h-14 max-w-7xl items-center justify-between px-6">
          <div className="flex items-center gap-4">
            <Link
              href="/"
              className="text-sm font-bold tracking-tight text-slate-100 hover:text-sky-400 transition"
            >
              Advanced Materials Intelligence
            </Link>
            <Link
              href="/"
              className="rounded-lg bg-slate-800/80 px-3 py-1.5 text-xs font-medium text-slate-300 hover:bg-slate-800 transition"
            >
              &larr; Back to Dashboard
            </Link>
          </div>
          <span className="rounded-lg border border-sky-500/30 bg-sky-500/10 px-3 py-1.5 text-xs font-medium text-sky-400">
            Trading Ideas
          </span>
        </div>
      </header>

      <main className="mx-auto max-w-7xl px-6 py-8">
        <Suspense
          fallback={
            <div className="text-xs font-mono text-slate-400">
              Loading US advanced materials options signals...
            </div>
          }
        >
          <OptionsSignalsTable />
        </Suspense>
      </main>
    </div>
  );
}
