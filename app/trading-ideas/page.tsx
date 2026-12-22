import { Suspense } from "react";
import Link from "next/link";
import { connection } from "next/server";
import { neon } from "@neondatabase/serverless";

type Stance =
  | "CANDIDATE" | "PRICE_ONLY" | "WAIT_EARNINGS" | "WATCH"
  | "CAUTION" | "TOO_NEW" | "AVOID_TREND";

interface Row {
  ticker: string;
  company_name: string;
  sub_sector: string | null;
  key_materials: string | null;
  stance: Stance;
  score: number | null;
  adv_20d_m: number | null;
  stop_ref: number | null;
  iv_term_slope: number | null;
  flag_term: boolean | null;
  reasons: string | null;
  spot: number;
  pct_vs_50d: number | null;
  pct_vs_200d: number | null;
  pct_off_52w_high: number | null;
  rel_strength_pct: number | null;
  hv20_pct: number | null;
  hv60_pct: number | null;
  options_status: "ok" | "thin" | "none" | "error";
  atm_iv_pct: number | null;
  move_30d_pct: number | null;
  floor_strike: number | null;
  floor_strength_pct: number | null;
  ceiling_strength_pct: number | null;
  net_gex_m: number | null;
  pos_gex_strike: number | null;
  neg_gex_strike: number | null;
  gamma_flip: number | null;
  gex_profile: [number, number][] | null;
  ceiling_strike: number | null;
  put_skew_pts: number | null;
  skew_pctile: number | null;
  borrow_fee_pct: number | null;
  put_call_vol_ratio: number | null;
  max_position_pct: number | null;
  flag_borrow: boolean | null;
  flag_skew: boolean | null;
  flag_rich_iv: boolean | null;
  as_of: string;
  next_earnings_date: string | null;
  scanned_at: string | Date;
}

const GREEN = "border-emerald-500/30 bg-emerald-500/10 text-emerald-300";
const SKY = "border-sky-500/30 bg-sky-500/10 text-sky-300";
const AMBER = "border-amber-500/30 bg-amber-500/10 text-amber-300";
const ROSE = "border-rose-500/30 bg-rose-500/10 text-rose-300";
const SLATE = "border-slate-700 bg-slate-800 text-slate-300";

// Display order matches this object's key order.
const STANCES: Record<Stance, { label: string; tone: string; meaning: string }> = {
  CANDIDATE: { label: "Research", tone: GREEN, meaning: "Uptrend, beating XLB, no options warning" },
  PRICE_ONLY: { label: "Price only", tone: SKY, meaning: "Uptrend, but no usable options data" },
  WAIT_EARNINGS: { label: "Wait for earnings", tone: AMBER, meaning: "Uptrend, earnings within 14 days" },
  WATCH: { label: "Watch", tone: SLATE, meaning: "Mixed trend, or too thinly traded" },
  CAUTION: { label: "Caution", tone: AMBER, meaning: "Options raise a warning to check first" },
  TOO_NEW: { label: "Too new", tone: SLATE, meaning: "Not enough price history" },
  AVOID_TREND: { label: "Avoid for now", tone: ROSE, meaning: "Below 200-day average and lagging XLB" },
};
const ORDER = Object.keys(STANCES) as Stance[];

const OPTIONS_STATUS = {
  thin: "Quotes too thin to read",
  none: "No listed options",
  error: "Options fetch failed",
};

const pct = (n: number | null, digits = 0) =>
  n == null ? "—" : `${n >= 0 ? "+" : ""}${n.toFixed(digits)}%`;
const usd = (n: number | null) => (n == null ? "—" : `$${n.toFixed(2)}`);
const num = (n: number | null, suffix = "") =>
  n == null ? "—" : `${n.toFixed(0)}${suffix}`;
const trendTone = (n: number | null) =>
  n == null ? "text-slate-400" : n >= 0 ? "text-emerald-300" : "text-rose-300";
const daysBetween = (from: string, to: string) =>
  Math.round((Date.parse(to) - Date.parse(from)) / 86_400_000);

function Gex({ r }: { r: Row }) {
  if (r.net_gex_m == null) return <div className="text-slate-500">—</div>;
  const bars = r.gex_profile ?? [];
  const max = Math.max(...bars.map(([, v]) => Math.abs(v)), 0.001);
  return (
    <div className="w-52">
      <div className={`font-semibold ${trendTone(r.net_gex_m)}`}>
        {r.net_gex_m >= 0 ? "Positive" : "Negative"} {r.net_gex_m >= 0 ? "+" : "-"}$
        {Math.abs(r.net_gex_m).toFixed(2)}M per 1%
      </div>
      <div className="text-slate-400">Flip {usd(r.gamma_flip)}</div>
      <div className="text-emerald-300">Top positive {usd(r.pos_gex_strike)}</div>
      <div className="text-rose-300">Top negative {usd(r.neg_gex_strike)}</div>
      {r.pos_gex_strike != null && r.neg_gex_strike != null && (
        <div className="text-slate-400">
          Spread {usd(Math.abs(r.pos_gex_strike - r.neg_gex_strike))}
        </div>
      )}
      <ul className="mt-1" aria-label="Net gamma exposure by strike, in millions">
        {bars.map(([strike, v]) => (
          <li key={strike} className="flex items-center gap-1 text-[10px]" title={`$${v}M`}>
            <span className="w-10 text-right text-slate-400">{strike}</span>
            <span className="flex w-20 justify-end">
              {v < 0 && <span className="h-2 bg-rose-400" style={{ width: `${(-v / max) * 100}%` }} />}
            </span>
            <span className="flex w-20 border-l border-slate-600">
              {v > 0 && <span className="h-2 bg-emerald-400" style={{ width: `${(v / max) * 100}%` }} />}
            </span>
            <span className="sr-only">{v} million</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

function Notice({ children }: { children: React.ReactNode }) {
  return (
    <p className={`mb-4 rounded-lg border px-4 py-3 text-xs ${AMBER}`}>{children}</p>
  );
}

async function EquityTable() {
  await connection();

  let rows: Row[];
  try {
    const sql = neon(process.env.DATABASE_URL!);
    // Dates are cast to text so the server's time zone cannot shift them.
    rows = (await sql`
      SELECT ticker, company_name, sub_sector, key_materials, stance, reasons, spot,
             pct_vs_50d, pct_vs_200d, pct_off_52w_high, rel_strength_pct,
             hv20_pct, hv60_pct, options_status, atm_iv_pct, move_30d_pct,
             floor_strike, ceiling_strike, floor_strength_pct, ceiling_strength_pct,
             net_gex_m, pos_gex_strike, neg_gex_strike, gamma_flip, gex_profile, put_skew_pts, skew_pctile,
             borrow_fee_pct, put_call_vol_ratio, max_position_pct, flag_borrow, flag_skew,
             flag_rich_iv, scanned_at, score, adv_20d_m, stop_ref,
             iv_term_slope, flag_term,
             as_of::text AS as_of,
             next_earnings_date::text AS next_earnings_date
      FROM equity_option_overlay_latest
    `) as Row[];
  } catch (error) {
    console.error("equity_option_overlay_latest query failed", error);
    // 42P01: no table or view yet. 42703: created by an older scanner.
    const missing = ["42P01", "42703"].includes((error as { code?: string }).code ?? "");
    return (
      <Notice>
        {missing
          ? "Scan results are missing or out of date. Run python pipeline/scan_us_options.py once to update them."
          : "Couldn’t load scan results. Check DATABASE_URL and the server log, then reload."}
      </Notice>
    );
  }

  if (rows.length === 0) {
    return <Notice>No scan results yet. Run python pipeline/scan_us_options.py.</Notice>;
  }

  rows.sort(
    (a, b) =>
      ORDER.indexOf(a.stance) - ORDER.indexOf(b.stance) ||
      (b.score ?? -1) - (a.score ?? -1) ||
      (b.rel_strength_pct ?? -Infinity) - (a.rel_strength_pct ?? -Infinity)
  );

  const newest = rows.map((r) => r.as_of).sort().at(-1)!;
  const lastScan = new Date(Math.max(...rows.map((r) => new Date(r.scanned_at).getTime())))
    .toISOString()
    .replace("T", " ")
    .slice(0, 16);
  const age = daysBetween(newest, new Date().toISOString().slice(0, 10));

  return (
    <>
      {age > 4 && (
        <Notice>
          These prices are from {newest}, {age} days ago. Check that the scanner is still running.
        </Notice>
      )}
      <p className="mb-3 text-xs text-slate-400">
        {rows.length} stocks, last scanned {lastScan} UTC
      </p>

      <dl className="mb-5 grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
        {ORDER.map((key) => (
          <div key={key} className="text-[11px]">
            <dt className={`inline-flex rounded border px-2 py-0.5 font-semibold ${STANCES[key].tone}`}>
              {STANCES[key].label}: {rows.filter((r) => r.stance === key).length}
            </dt>
            <dd className="mt-1 text-slate-400">{STANCES[key].meaning}</dd>
          </div>
        ))}
      </dl>

      <div className="overflow-x-auto rounded-xl border border-slate-800 bg-[#0d1320]">
        <table className="min-w-full divide-y divide-slate-800 text-xs">
          <thead className="bg-[#0b101b] text-left text-[11px] text-slate-400">
            <tr>
              {["Stock", "Verdict", "Trend", "Levels and sizing", "Gamma exposure", "Options read", "Why"].map((h) => (
                <th key={h} scope="col" className="px-4 py-3 font-medium">{h}</th>
              ))}
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800/70">
            {rows.map((r) => {
              const stance = STANCES[r.stance];
              const toEarnings = r.next_earnings_date
                ? daysBetween(r.as_of, r.next_earnings_date)
                : null;
              const hv = Math.max(r.hv20_pct ?? 0, r.hv60_pct ?? 0) || null;
              // The scanner stores Yahoo's MOG-A; the dossier uses MOG.A.
              const dossier = r.ticker.replace(/-([AB])$/, ".$1");

              return (
                <tr key={r.ticker} className="align-top hover:bg-slate-800/40">
                  <td className="px-4 py-3 whitespace-nowrap">
                    <Link
                      href={`/?ticker=${encodeURIComponent(dossier)}`}
                      className="font-mono text-sm font-bold text-sky-400 hover:underline"
                    >
                      {r.ticker}
                    </Link>
                    <div className="font-mono font-semibold text-slate-100">{usd(r.spot)}</div>
                    <div className="max-w-[140px] truncate text-[11px] text-slate-400">
                      {r.company_name}
                    </div>
                    {r.adv_20d_m != null && (
                      <div className="text-[11px] text-slate-400">${r.adv_20d_m.toFixed(1)}M/day</div>
                    )}
                    {r.as_of !== newest && (
                      <div className="text-[11px] text-amber-300">Old: {r.as_of}</div>
                    )}
                  </td>

                  <td className="px-4 py-3 whitespace-nowrap">
                    <span className={`inline-flex rounded-md border px-2 py-0.5 text-[11px] font-semibold ${stance.tone}`}>
                      {stance.label}
                    </span>
                    <div className="mt-1 font-mono text-[11px] text-slate-400">
                      Score {num(r.score)}
                    </div>
                  </td>

                  <td className="px-4 py-3 font-mono whitespace-nowrap">
                    <div className={`font-semibold ${trendTone(r.rel_strength_pct)}`}>
                      {pct(r.rel_strength_pct)} vs XLB
                    </div>
                    <div className={trendTone(r.pct_vs_200d)}>{pct(r.pct_vs_200d)} vs 200-day</div>
                    <div className="text-slate-400">{pct(r.pct_vs_50d)} vs 50-day</div>
                    <div className="text-slate-400">{pct(r.pct_off_52w_high)} from high</div>
                  </td>

                  <td className="px-4 py-3 font-mono whitespace-nowrap">
                    <div className="font-semibold text-rose-300">
                      Floor {usd(r.floor_strike)}
                      {r.floor_strike != null && ` (${pct((r.floor_strike / r.spot - 1) * 100)})`}
                    </div>
                    <div className="font-semibold text-emerald-300">
                      Ceiling {usd(r.ceiling_strike)}
                      {r.ceiling_strike != null && ` (${pct((r.ceiling_strike / r.spot - 1) * 100)})`}
                    </div>
                    <div className="text-slate-400">
                      Strength {num(r.floor_strength_pct, "%")} / {num(r.ceiling_strength_pct, "%")}
                    </div>
                    <div className="text-slate-400">Typical 30d move ±{num(r.move_30d_pct, "%")}</div>
                    <div className="text-slate-200">
                      Max size {r.max_position_pct == null ? "—" : `${r.max_position_pct}%`}
                    </div>
                    <div className="text-slate-400">Stop ref. {usd(r.stop_ref)}</div>
                    <div className={toEarnings != null && toEarnings <= 14 ? "text-amber-300" : "text-slate-400"}>
                      {toEarnings == null
                        ? "Earnings date unknown"
                        : `Earnings in ${toEarnings}d`}
                    </div>
                  </td>

                  <td className="px-4 py-3 font-mono whitespace-nowrap">
                    <Gex r={r} />
                  </td>

                  <td className="px-4 py-3 font-mono whitespace-nowrap text-slate-300">
                    {r.options_status !== "ok" ? (
                      <div className="text-slate-500">{OPTIONS_STATUS[r.options_status]}</div>
                    ) : (
                      <>
                        <div className={r.flag_rich_iv ? "text-amber-300" : ""}>
                          Implied {num(r.atm_iv_pct, "%")}, actual {num(hv, "%")}
                        </div>
                        <div className={r.flag_term ? "text-amber-300" : ""}>
                          Near vs later IV{" "}
                          {r.iv_term_slope == null
                            ? "—"
                            : `${r.iv_term_slope >= 0 ? "+" : ""}${r.iv_term_slope.toFixed(1)} pts`}
                        </div>
                        <div className={r.flag_skew ? "text-amber-300" : ""}>
                          Put skew {num(r.put_skew_pts, " pts")}
                          {r.skew_pctile != null && ` (pctile ${r.skew_pctile})`}
                        </div>
                        <div className={r.flag_borrow ? "text-rose-300" : ""}>
                          Borrow est. {num(r.borrow_fee_pct, "%")}
                        </div>
                        <div className="text-slate-400">
                          Put/call {r.put_call_vol_ratio?.toFixed(2) ?? "—"}
                        </div>
                      </>
                    )}
                  </td>

                  <td className="min-w-[260px] max-w-sm px-4 py-3">
                    <ul className="space-y-1 text-slate-200">
                      {r.reasons?.split("; ").map((reason) => <li key={reason}>{reason}</li>)}
                    </ul>
                    <div className="mt-2 max-w-sm truncate text-[11px] text-slate-400">
                      <span className="text-sky-400/90">{r.sub_sector}</span>
                      {r.key_materials && r.key_materials !== r.sub_sector && `, ${r.key_materials}`}
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      <p className="mt-4 max-w-prose text-[11px] text-slate-400">
        “Research” means worth investigating, not a buy signal. Valuation, debt and material
        prices are not assessed. Floor and ceiling are the put and call
        strikes carrying the most gamma; strength is that strike’s share of its side. Gamma exposure
        assumes dealers are long calls and short puts, which public data cannot confirm. Score (0 to 100) ranks trend strength against the other stocks
        in that scan, less risk penalties. Stop ref. is a volatility-based reference price; a
        gap can jump past it. Max size follows the scanner’s risk settings and applies per
        stock, not to your whole materials exposure.
      </p>
    </>
  );
}

export default function TradingIdeasPage() {
  return (
    <div className="min-h-screen bg-[#090d16] text-slate-100">
      <header className="sticky top-0 z-40 border-b border-slate-800/80 bg-[#0b101b]/95 backdrop-blur">
        <div className="mx-auto flex h-14 max-w-7xl items-center justify-between gap-3 px-6">
          <Link href="/" className="text-sm font-bold tracking-tight text-slate-100 transition hover:text-sky-400">
            Advanced Materials Intelligence
          </Link>
          <Link
            href="/"
            className="rounded-lg bg-slate-800/80 px-3 py-1.5 text-xs font-medium text-slate-300 transition hover:bg-slate-800"
          >
            Back to dashboard
          </Link>
        </div>
      </header>

      <main className="mx-auto max-w-7xl px-6 py-8">
        <h1 className="mb-1 font-mono text-xl font-bold tracking-tight">Stock research radar</h1>
        <p className="mb-5 text-xs text-slate-400">
          US advanced materials shares, grouped by verdict, then ranked by score.
        </p>
        <Suspense fallback={<div className="font-mono text-xs text-slate-400">Loading scan results…</div>}>
          <EquityTable />
        </Suspense>
      </main>
    </div>
  );
}
