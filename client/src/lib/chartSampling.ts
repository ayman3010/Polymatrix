// Display-only sampling; raw simulation and hover data remain unchanged.
export function extendUsdThrough<T extends { t: number; price: number | null }>(
  rows: T[],
  untilMs: number,
): T[] {
  if (!rows.length) return rows;
  const kept = rows.filter((row) => row.t <= untilMs);
  const last = [...kept].reverse().find((row) => row.price != null && Number.isFinite(row.price));
  if (!last) return kept;
  const head = kept.filter(
    (row) => row.t <= last.t || (row.price != null && Number.isFinite(row.price)),
  );
  if (head[head.length - 1].t >= untilMs) return head;
  return [...head, { ...last, t: untilMs }];
}

function mergeByTime<T extends { t: number }>(left: T[], right: T[]): T[] {
  const combined = new Map<number, T>();
  for (const row of left) combined.set(row.t, row);
  for (const row of right) combined.set(row.t, row);
  return Array.from(combined.keys()).sort((a, b) => a - b).map((stamp) => combined.get(stamp)!);
}

export function downsamplePlot<T extends { t: number }>(
  rows: T[],
  limit: number,
  keep: Set<number> = new Set(),
  valueOf?: (row: T) => number | null | undefined,
): T[] {
  if (rows.length <= limit) return rows;
  const mustTimes = new Set(keep);
  // Keep both sides of missing-data transitions and the quotes bracketing fills.
  for (let i=1;i<rows.length;i++) {
    if (valueOf && (valueOf(rows[i]) == null) !== (valueOf(rows[i-1]) == null)) {
      mustTimes.add(rows[i-1].t); mustTimes.add(rows[i].t);
    }
  }
  keep.forEach(t => {
    let lo=0,hi=rows.length;
    while(lo<hi){const mid=(lo+hi)>>>1;if(rows[mid].t<t)lo=mid+1;else hi=mid;}
    if(lo<rows.length)mustTimes.add(rows[lo].t);
    if(lo>0)mustTimes.add(rows[lo-1].t);
  });
  mustTimes.add(rows[0].t);
  mustTimes.add(rows[rows.length - 1].t);
  const must: T[] = [];
  const rest: T[] = [];
  for (const row of rows) {
    if (mustTimes.has(row.t)) must.push(row);
    else rest.push(row);
  }
  const budget = Math.max(limit - must.length, 2);
  if (rest.length <= budget) return mergeByTime(must, rest);

  const sampled: T[] = [];
  const bucketCount = Math.max(1, Math.floor(budget / 2));
  const bucketSize = rest.length / bucketCount;
  for (let bucket = 0; bucket < bucketCount; bucket += 1) {
    const start = Math.floor(bucket * bucketSize);
    const end = Math.min(rest.length, Math.floor((bucket + 1) * bucketSize));
    if (start >= end) continue;
    let minIndex = start;
    let maxIndex = start;
    let minValue = Infinity;
    let maxValue = -Infinity;
    for (let index = start; index < end; index += 1) {
      const value = valueOf ? valueOf(rest[index]) : rest[index].t;
      if (value == null || !Number.isFinite(value)) continue;
      if (value < minValue) {
        minValue = value;
        minIndex = index;
      }
      if (value > maxValue) {
        maxValue = value;
        maxIndex = index;
      }
    }
    if (!Number.isFinite(minValue)) {
      sampled.push(rest[start]);
      continue;
    }
    if (minIndex === maxIndex) sampled.push(rest[minIndex]);
    else if (minIndex < maxIndex) sampled.push(rest[minIndex], rest[maxIndex]);
    else sampled.push(rest[maxIndex], rest[minIndex]);
  }
  return mergeByTime(must, sampled);
}

