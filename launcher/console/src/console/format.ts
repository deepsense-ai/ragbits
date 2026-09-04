/** Pure display helpers for the console. No DOM, no fetch — everything here is unit-testable. */

/** "just now" / "4m ago" / "2h ago" / "3d ago". Future or unparsable stamps degrade gracefully. */
export function timeAgo(iso: string, now: Date): string {
  const at = new Date(iso).getTime();
  if (Number.isNaN(at)) return "—";
  const seconds = Math.floor((now.getTime() - at) / 1000);
  if (seconds < 60) return "just now";
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  return `${Math.floor(hours / 24)}d ago`;
}

/** 950 → "950", 12_340 → "12.3k", 4_200_000 → "4.2M". For metric tiles, not for tables. */
export function compactNumber(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  if (!Number.isFinite(value)) return "—";
  const abs = Math.abs(value);
  if (abs < 1000) return String(value);
  if (abs < 1_000_000) return `${trimmed(value / 1000)}k`;
  if (abs < 1_000_000_000) return `${trimmed(value / 1_000_000)}M`;
  return `${trimmed(value / 1_000_000_000)}B`;
}

const trimmed = (value: number): string => {
  const rounded = Math.round(value * 10) / 10;
  return Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1);
};

/** Spend, or an honest dash — an unpriced project must never read as a free one. */
export function formatCost(cost: number | null | undefined): string {
  if (cost === null || cost === undefined) return "—";
  if (cost > 0 && cost < 0.01) return "<$0.01";
  return `$${cost.toFixed(2)}`;
}

/**
 * Spend for something that also reports how much happened.
 *
 * A null cost means "could not be priced", which is only *unknown* if there was something to price.
 * With no turns at all there were no calls, so the spend is a known zero — and rendering a dash beside
 * a confident `0 conversations` is what makes a quiet project look broken rather than quiet.
 */
export function formatSpend(
  cost: number | null | undefined,
  turns: number | null | undefined,
): string {
  if ((cost === null || cost === undefined) && (turns ?? 0) === 0)
    return "$0.00";
  return formatCost(cost);
}

/**
 * Polyline points for a sparkline over `values`, scaled into `width` × `height` with `pad` kept
 * clear on every side. An all-zero series draws a flat baseline (a quiet hour is a real answer);
 * fewer than two points cannot make a line, so the result is ''.
 */
export function sparklinePoints(
  values: number[],
  width: number,
  height: number,
  pad = 2,
): string {
  if (values.length < 2) return "";
  const peak = Math.max(...values, 1);
  const innerWidth = width - pad * 2;
  const innerHeight = height - pad * 2;
  const step = innerWidth / (values.length - 1);
  return values
    .map((value, index) => {
      const x = pad + index * step;
      const y = pad + innerHeight * (1 - value / peak);
      return `${round1(x)},${round1(y)}`;
    })
    .join(" ");
}

const round1 = (value: number): number => Math.round(value * 10) / 10;

/** What a listing's footer says about where the operator is: "101–150 of 1,284", or nothing when
 *  there is nothing to page through. Shared, so the two listings count the same way. */
export function pageSummary(
  offset: number,
  shown: number,
  total: number,
): string {
  if (!total) return "";
  const first = offset + 1;
  const last = Math.min(offset + shown, total);
  return `${first}–${last} of ${total.toLocaleString()}`;
}
