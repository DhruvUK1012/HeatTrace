// Types for the HeatTrace dashboard, matching the data contract.
// All timestamps are Unix seconds, UTC.

export type WorkerStatus =
  | "ok"
  | "alert"
  | "resting"
  | "escalated"
  | "offline";

export type ZoneBand = "safe" | "caution" | "high" | "critical";

// GET /workers (one row per worker)
export interface Worker {
  worker_id: string; // e.g. "W01"
  name: string;
  zone: string; // e.g. "Z3"
  buddy_id: string | null; // null if unpaired
  // The next four are null for a worker whose hat has never reported.
  wbgt: number | null; // estimated WBGT, °C
  t_air: number | null; // air temperature, °C
  rh: number | null; // relative humidity, %
  status: WorkerStatus; // computed by the cloud, never by the dashboard
  last_seen: number | null; // Unix seconds
}

// GET /zones (one row per zone)
export interface Zone {
  zone: string;
  // The next three are null when no worker in the zone is reporting
  // (worker_count is then 0).
  avg_wbgt: number | null;
  max_wbgt: number | null;
  worker_count: number;
  band: ZoneBand | null; // computed by the cloud
}

// GET /alerts?since=<ts>
export interface Alert {
  alert_id: string;
  worker_id: string;
  zone: string;
  wbgt: number;
  raised_ts: number;
  ack_ts: number | null;
  escalated_ts: number | null;
  cleared_ts: number | null;
}

// GET /mom-log?date=YYYY-MM-DD (one row per zone per hour, SGT day)
// Field names are the dashboard's proposal; the guide does not fix them.
// Agree them with the cloud team before the read_api route is written.
export interface MomRow {
  zone: string;
  hour_ts: number; // Unix seconds at the start of the hour
  max_wbgt: number; // highest WBGT reading in the zone that hour
  rest_triggered: boolean; // a rest break was triggered in the zone that hour
}

// GET /api/wind (dashboard-only, from NEA via data.gov.sg)
export interface Wind {
  knots: number;
  station: string; // NEA station name, e.g. "Changi"
  ts: number; // Unix seconds of the NEA reading
}

// GET /workers/{id}/history?hours=8
export interface HistoryPoint {
  ts: number;
  wbgt: number;
  t_air: number;
  rh: number;
}