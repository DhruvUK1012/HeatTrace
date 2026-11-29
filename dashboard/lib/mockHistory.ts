import type { HistoryPoint, Worker } from "@/lib/types";
import { seeded } from "@/lib/seeded";

const STEP_S = 600; // one reading every 10 min is plenty for an 8 h chart

const round1 = (n: number) => Math.round(n * 10) / 10;

// A plausible working day: cooler and more humid early, warming toward the
// worker's current reading. The last point equals the live row exactly, and an
// offline worker's series stops at last_seen.
export function mockHistory(worker: Worker, hours: number): HistoryPoint[] {
  const { last_seen: end, wbgt, t_air, rh } = worker;
  if (end === null || wbgt === null || t_air === null || rh === null) {
    return []; // hat has never reported, so there is no history
  }
  const rand = seeded(worker.worker_id);
  const start = end - hours * 3600;
  const rise = 2.5 + rand() * 2; // how much hotter it got over the window
  const gap = t_air - wbgt; // air temp runs above WBGT

  const points: HistoryPoint[] = [];
  for (let ts = start; ts < end; ts += STEP_S) {
    const f = (ts - start) / (end - start); // 0 at start, 1 now
    const wobble = (rand() - 0.5) * 0.8;
    const w = wbgt - (1 - f) * rise + wobble;
    points.push({
      ts,
      wbgt: round1(w),
      t_air: round1(w + gap + (rand() - 0.5) * 0.4),
      rh: Math.round(rh + (1 - f) * 8 + (rand() - 0.5) * 3),
    });
  }
  points.push({ ts: end, wbgt, t_air, rh });
  return points;
}
