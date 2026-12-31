export type PnlPoint = { ts: number; pnl: number };

export function rebasePnlSeries(
  points: PnlPoint[],
  windowStart: number,
  now: number,
  absolute = false,
): PnlPoint[] {
  if (!points.length) {
    return [];
  }
  if (absolute) {
    return points;
  }

  let low = 0;
  let high = points.length;
  while (low < high) {
    const mid = Math.floor((low + high) / 2);
    if (points[mid].ts < windowStart) {
      low = mid + 1;
    } else {
      high = mid;
    }
  }

  const firstWindowIndex = low;
  const pointsInWindow = points.slice(firstWindowIndex);
  if (!pointsInWindow.length) {
    return [
      { ts: windowStart, pnl: 0 },
      { ts: now, pnl: 0 },
    ];
  }

  // If there is no candle before the window, rebase against the first in-window
  // value. Using 0 would plot absolute lifetime PnL (e.g. $23M) as a fake jump.
  const baseline =
    firstWindowIndex > 0 ? points[firstWindowIndex - 1].pnl : pointsInWindow[0].pnl;
  const rebased = pointsInWindow.map((point) => ({
    ts: point.ts,
    pnl: point.pnl - baseline,
  }));
  if (rebased[0].ts > windowStart) {
    return [{ ts: windowStart, pnl: 0 }, ...rebased];
  }
  return rebased;
}

// Keep endpoints and each bucket's extrema in chronological order. This bounds
// SVG work while preserving spikes. Exact statistics use the original series.
export function samplePnlChart(points: PnlPoint[], maxPoints = 500): PnlPoint[] {
  if (points.length <= maxPoints) return points;
  if (maxPoints < 4) throw new Error("Chart sampling requires at least four points");
  const buckets = Math.floor((maxPoints - 2) / 2);
  const result = [points[0]];
  for (let bucket = 0; bucket < buckets; bucket++) {
    const start = 1 + Math.floor(bucket * (points.length - 2) / buckets);
    const end = 1 + Math.floor((bucket + 1) * (points.length - 2) / buckets);
    let min = start;
    let max = start;
    for (let i = start + 1; i < end; i++) {
      if (points[i].pnl < points[min].pnl) min = i;
      if (points[i].pnl > points[max].pnl) max = i;
    }
    result.push(points[Math.min(min, max)]);
    if (min !== max) result.push(points[Math.max(min, max)]);
  }
  result.push(points[points.length - 1]);
  return result;
}
