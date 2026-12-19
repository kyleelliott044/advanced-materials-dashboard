import { Suspense } from "react";
import Link from "next/link";
import { connection } from "next/server";
import { neon } from "@neondatabase/serverless";

interface EquityPositioningRow {
  id: number;
  ticker: string;
  company_name: string;
  sub_sector: string | null;
  key_materials: string | null;
  spot_price: string | number;
  signal_type: string;
  direction: "Bullish" | "Bearish" | "Neutral / Vol";
  dte: number;
  vol_oi_ratio: string | number | null;
  atm_iv_pct: string | number | null;
  hv20_pct: string | number | null;
  expected_move_pct: string | number | null;
  put_call_vol_ratio: string | number | null;
  pct_vs_50d: string | number | null;
  pct_off_52w_high: string | number | null;
  put_floor_strike: string | number | null;
  put_floor_oi: number | null;
  call_ceiling_strike: string | number | null;
  call_ceiling_oi: number | null;
  implied_low: string | number | null;
  implied_high: string | number | null;
  next_earnings_date: string | null;
  earnings_before_expiry: boolean | null;
  rationale: string;
  scanned_at: string;
}

function toNum(v: string | number | null | undefined): number | null {
  if (v == null || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

function fmtSignedPct(n: number | null): string {
  if (n == null) return "—";
  return `${n >= 0 ? "+" : ""}${n.toFixed(1)}%`;
}

function fmtPrice(n: number | null): string {
  if (n == null || n <= 0) return "—";
  return `$${n.toFixed(2)}`;
}

async function EquityPositioningTable() {
  await connection();
  const sql = neon(process.env.DATABASE_URL!);

  const rows = (await sql`
    SELECT *
    FROM us_options_signals
    ORDER BY
      CASE
        WHEN signal_type IN ('Call Accumulation', 'Hedging Spike') THEN 0
        WHEN earnings_before_expiry = TRUE OR signal_type IN ('Bullish Skew', 'Heavy Hedging', 'Event / IV Risk') THEN 1
        ELSE 2
      END,
      COALESCE(vol_oi_ratio, 0) DESC,
      COALESCE(open_interest, 0) DESC
    LIMIT 100;
  `.catch(() => [])) as EquityPositioningRow[];

  const bullishCount = rows.filter((r) => r.direction === "Bullish").length;
  const bearishCount = rows.filter((r) => r.direction === "Bearish").length;
  const eventCount = rows.filter(
    (r) => r.earnings_before_expiry || r.signal_type === "Event / IV Risk"
  ).length;

  const latestScan = rows[0]?.scanned_at
    ? new Date(rows[0].scanned_at).toISOString().replace("T", " ").slice(0, 16) + " UTC"
    : "Not yet scanned";

  return (
    <>
      <div className="mb-6 flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold tracking-tight text-slate-100 font-mono">
            Equity Positioning &amp; Catalyst Radar
          </h1>
          <p className="mt-1 text-xs text-slate-400">
            {rows.length} US advanced materials equities — options-implied support/resistance, ~30d price ranges, trend context &amp; earnings risk. Last scan:{" "}
            <span className="font-mono text-slate-300">{latestScan}</span>
          </p>
        </div>
        <div className="flex flex-wrap gap-2.5 text-xs font-mono">
          <span className="rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-3 py-1.5 text-emerald-300">
            Bullish Flow: {bullishCount}
          </span>
          <span className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-3 py-1.5 text-rose-300">
            Hedging / Bearish: {bearishCount}
          </span>
          <span className="rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-1.5 text-amber-300">
            Event / IV Alert: {eventCount}
          </span>
        </div>
      </div>

      <div className="overflow-x-auto rounded-xl border border-slate-800 bg-[#0d1320]">
        <table className="min-w-full divide-y divide-slate-800 text-xs">
          <thead className="bg-[#0b101b] text-left font-mono text-[11px] uppercase tracking-wider text-slate-400">
            <tr>
              <th className="px-4 py-3">Stock &amp; Price</th>
              <th className="px-4 py-3 text-right">Trend (50D / 52W)</th>
              <th className="px-4 py-3">Positioning</th>
              <th className="px-4 py-3">Put Floor &rarr; Call Ceiling</th>
              <th className="px-4 py-3 text-right">Implied Range</th>
              <th className="px-4 py-3">Event / IV Risk</th>
              <th className="px-4 py-3">Flow &amp; Material Context</th>
            </tr>
          </thead>

          <tbody className="divide-y divide-slate-800/70">
            {rows.map((row) => {
              const spot = toNum(row.spot_price);
              const vs50 = toNum(row.pct_vs_50d);
              const off52w = toNum(row.pct_off_52w_high);
              const putFloor = toNum(row.put_floor_strike);
              const callCeil = toNum(row.call_ceiling_strike);
              const impLow = toNum(row.implied_low);
              const impHigh = toNum(row.implied_high);
              const expMove = toNum(row.expected_move_pct);
              const atmIv = toNum(row.atm_iv_pct);
              const hv20 = toNum(row.hv20_pct);
              const pcr = toNum(row.put_call_vol_ratio);

              const floorDistPct =
                spot && putFloor ? ((putFloor / spot) - 1) * 100 : null;
              const ceilDistPct =
                spot && callCeil ? ((callCeil / spot) - 1) * 100 : null;

              const earnDateStr = row.next_earnings_date
                ? new Date(row.next_earnings_date).toISOString().slice(0, 10)
                : null;

              return (
                <tr key={row.id} className="hover:bg-slate-800/40 transition-colors">
                  {/* Stock & Price (Deep-links to Dossier Drawer) */}
                  <td className="px-4 py-3 align-top">
                    <Link
                      href={`/?ticker=${encodeURIComponent(row.ticker)}`}
                      className="font-mono text-sm font-bold text-sky-400 hover:underline"
                    >
                      {row.ticker}
                    </Link>
                    <div className="font-mono text-xs font-semibold text-slate-100 mt-0.5">
                      {fmtPrice(spot)}
                    </div>
                    <div className="text-[11px] text-slate-400 truncate max-w-[140px]">
                      {row.company_name}
                    </div>
                  </td>

                  {/* Trend: vs 50D SMA & % off 52W High */}
                  <td className="px-4 py-3 align-top text-right font-mono whitespace-nowrap">
                    <div
                      className={
                        vs50 == null
                          ? "text-slate-400"
                          : vs50 >= 0
                          ? "text-emerald-300 font-semibold"
                          : "text-rose-300 font-semibold"
                      }
                    >
                      {fmtSignedPct(vs50)}{" "}
                      <span className="text-[10px] font-normal text-slate-500">50D</span>
                    </div>
                    <div className="text-[11px] text-slate-400 mt-0.5">
                      {fmtSignedPct(off52w)}{" "}
                      <span className="text-[10px] text-slate-500">52W</span>
                    </div>
                  </td>

                  {/* Positioning Badge + P/C Ratio */}
                  <td className="px-4 py-3 align-top whitespace-nowrap">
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
                    <div className="mt-1 font-mono text-[11px] text-slate-400">
                      P/C: <span className="text-slate-200">{pcr != null ? pcr.toFixed(2) : "—"}</span>
                    </div>
                  </td>

                  {/* Put Floor -> Call Ceiling */}
                  <td className="px-4 py-3 align-top font-mono whitespace-nowrap">
                    <div className="flex items-center gap-1.5">
                      <span className="text-emerald-300 font-semibold">
                        {putFloor != null ? `$${putFloor.toFixed(0)}` : "—"}
                      </span>
                      <span className="text-slate-500">&rarr;</span>
                      <span className="text-rose-300 font-semibold">
                        {callCeil != null ? `$${callCeil.toFixed(0)}` : "—"}
                      </span>
                    </div>
                    <div className="text-[10px] text-slate-400 mt-0.5">
                      {floorDistPct != null ? `${floorDistPct.toFixed(1)}%` : "—"} /{" "}
                      {ceilDistPct != null ? `+${ceilDistPct.toFixed(1)}%` : "—"}
                    </div>
                  </td>

                  {/* Implied Price Range */}
                  <td className="px-4 py-3 align-top text-right font-mono whitespace-nowrap">
                    {impLow != null && impHigh != null ? (
                      <>
                        <div className="text-slate-100 font-semibold">
                          ${impLow.toFixed(0)} – ${impHigh.toFixed(0)}
                        </div>
                        <div className="text-[11px] text-slate-400 mt-0.5">
                          &plusmn;{expMove?.toFixed(1)}% ({row.dte}d)
                        </div>
                      </>
                    ) : (
                      <span className="text-slate-500">—</span>
                    )}
                  </td>

                  {/* Event / IV Risk */}
                  <td className="px-4 py-3 align-top font-mono whitespace-nowrap">
                    {earnDateStr ? (
                      <div className="mb-1">
                        <span
                          className={`inline-flex rounded px-1.5 py-0.5 text-[10px] font-semibold ${
                            row.earnings_before_expiry
                              ? "bg-amber-500/20 text-amber-300 border border-amber-500/40"
                              : "bg-slate-800 text-slate-300 border border-slate-700"
                          }`}
                        >
                          EARN {earnDateStr.slice(5)}
                        </span>
                      </div>
                    ) : (
                      <div className="text-[10px] text-slate-500 mb-1">No near earn</div>
                    )}
                    <div className="text-[11px] text-slate-300">
                      IV {atmIv != null ? `${atmIv.toFixed(0)}%` : "—"}
                      <span className="text-slate-500"> / </span>
                      <span className="text-slate-400">
                        HV {hv20 != null ? `${hv20.toFixed(0)}%` : "—"}
                      </span>
                    </div>
                  </td>

                  {/* Flow Note & T2 Material Context */}
                  <td className="px-4 py-3 align-top max-w-sm">
                    <div className="text-slate-200 leading-relaxed">{row.rationale}</div>
                    {(row.sub_sector || row.key_materials) && (
                      <div className="mt-1 text-[11px] text-slate-400 truncate max-w-sm">
                        <span className="text-sky-400/90">{row.sub_sector}</span>
                        {row.key_materials && row.key_materials !== row.sub_sector
                          ? ` • ${row.key_materials}`
                          : ""}
                      </div>
                    )}
                  </td>
                </tr>
              );
            })}

            {rows.length === 0 && (
              <tr>
                <td colSpan={7} className="px-4 py-10 text-center font-mono text-slate-400">
                  No equity positioning profiles populated yet. Run{" "}
                  <code className="text-sky-400">python pipeline/scan_us_options.py</code> to refresh.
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
            Equity Positioning Radar
          </span>
        </div>
      </header>

      <main className="mx-auto max-w-7xl px-6 py-8">
        <Suspense
          fallback={
            <div className="text-xs font-mono text-slate-400">
              Loading equity positioning &amp; options levels...
            </div>
          }
        >
          <EquityPositioningTable />
        </Suspense>
      </main>
    </div>
  );
}
