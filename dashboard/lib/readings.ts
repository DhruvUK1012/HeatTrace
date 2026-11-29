import type { Worker } from "@/lib/types";

// Worker readings are null until the hat first reports. Show a dash then,
// never a made-up number.
export const NO_READING = "—";

export function degrees(v: number | null): string {
  return v === null ? NO_READING : `${v.toFixed(1)}°`;
}

export function percent(v: number | null): string {
  return v === null ? NO_READING : `${v}%`;
}

// For sorting by heat: a worker with no reading counts as the coolest.
export function heat(w: Worker): number {
  return w.wbgt ?? Number.NEGATIVE_INFINITY;
}

export function compareHeat(a: Worker, b: Worker): number {
  const x = heat(a);
  const y = heat(b);
  return x === y ? 0 : x < y ? -1 : 1;
}
