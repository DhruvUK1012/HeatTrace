"""read_api: HTTP API (or Lambda Function URL) -> this Lambda. Payload format 2.0.

The dashboard's only way into AWS. Its Next.js route handlers proxy here with
an x-api-key header; the browser never calls this directly.

    GET  /workers                          -> [Worker]
    GET  /zones                            -> [Zone]
    GET  /alerts?since=<unix s>            -> [Alert], newest first
    GET  /workers/{id}/history?hours=<1-24> -> [{ts, wbgt, t_air, rh}], oldest first
    POST /alerts/{id}/ack                  -> {alert_id, ack_ts}
    GET  /mom-log?date=YYYY-MM-DD          -> [{zone, hour_ts, max_wbgt, rest_triggered}]

Shapes match dashboard/lib/types.ts. Every query parameter is required: the
dashboard always sends them, so a missing one is a bug worth seeing.

Errors are JSON {"error": "..."}. 4xx is a bad request. 500 means the tables
hold something this code does not expect (or an AWS call failed); the message
names the item and field, plus the Lambda request id to find it in CloudWatch.

Env: READ_API_KEY (required; requests without a matching x-api-key get 401),
IOT_ENDPOINT (the ack publishes {"alert":0} to the buddy's hat).
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import time
from datetime import date as Date, datetime, timedelta, timezone
from urllib.parse import unquote

from boto3.dynamodb.conditions import Key

from shared import alerts, db

log = logging.getLogger()
log.setLevel(logging.INFO)

OFFLINE_SEC = 120          # no reading for 120 s -> offline (derived, never stored)
SGT = timezone(timedelta(hours=8))
STORED_STATUSES = {"ok", "alert", "resting", "escalated"}  # see shared/alerts.py
NEEDS_ACTION = {"alert", "escalated"}  # these stay visible even if the hat drops off


class HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class BadData(HttpError):
    """A table item is missing a field or holds a value this API can't serve."""

    def __init__(self, message: str):
        super().__init__(500, message)


# --------------------------------------------------------------------- entry

def handler(event, context=None):
    request_id = getattr(context, "aws_request_id", None)
    where = f" (read_api request {request_id})" if request_id else ""
    try:
        _check_key(event)
        method, path = _route_of(event)
        query = event.get("queryStringParameters") or {}
        now = int(time.time())
        return _json(200, _dispatch(method, path, query, now))
    except HttpError as e:
        if e.status >= 500:
            log.error("read_api %s: %s", event.get("rawPath"), e.message)
            return _json(e.status, {"error": e.message + where})
        return _json(e.status, {"error": e.message})
    except Exception as e:  # noqa: BLE001 - the trace goes to CloudWatch, not the caller
        log.exception("read_api failed for %s", event.get("rawPath"))
        return _json(500, {"error": f"read_api {type(e).__name__}: {e}{where}"})


def _dispatch(method: str, path: str, q: dict, now: int):
    if path == "/workers":
        _only(method, "GET")
        return list_workers(now)
    if path == "/zones":
        _only(method, "GET")
        return list_zones(now)
    if path == "/alerts":
        _only(method, "GET")
        return list_alerts(_int(q.get("since"), "since", lo=0))
    if path == "/mom-log":
        _only(method, "GET")
        return mom_log(_calendar_date(q.get("date")))
    m = re.fullmatch(r"/workers/([^/]+)/history", path)
    if m:
        _only(method, "GET")
        return history(unquote(m[1]), _int(q.get("hours"), "hours", lo=1, hi=24), now)
    m = re.fullmatch(r"/alerts/([^/]+)/ack", path)
    if m:
        _only(method, "POST")
        return ack(unquote(m[1]), now)
    raise HttpError(404, f"No route for {method} {path}.")


# ------------------------------------------------------------------- routes

def list_workers(now: int) -> list[dict]:
    return [_worker_out(w, now) for w in _scan("workers")]


def list_zones(now: int) -> list[dict]:
    """Live zone summary from the workers that are reporting right now.

    Every zone that has a worker is listed, so the dashboard's zone plates stay
    put when hats drop off. A zone with nobody online has worker_count 0 and
    null avg_wbgt / max_wbgt / band.
    """
    by_zone: dict[str, list[float]] = {}
    for w in _scan("workers"):
        zone = _req(w, "zone", "ht_workers", "worker_id")
        vals = by_zone.setdefault(zone, [])
        if _is_online(w, now):
            vals.append(float(_req(w, "wbgt", "ht_workers", "worker_id")))
    out = []
    for zone in sorted(by_zone):
        vals = by_zone[zone]
        if not vals:
            out.append({"zone": zone, "avg_wbgt": None, "max_wbgt": None,
                        "worker_count": 0, "band": None})
            continue
        avg = round(sum(vals) / len(vals), 1)
        out.append(
            {
                "zone": zone,
                "avg_wbgt": avg,
                "max_wbgt": round(max(vals), 1),
                "worker_count": len(vals),
                "band": band(avg),
            }
        )
    return out


def list_alerts(since: int) -> list[dict]:
    items = _query(
        "alerts",
        IndexName=db.ALERTS_GSI,
        KeyConditionExpression=Key("gsi_pk").eq(db.ALERTS_GSI_PK) & Key("raised_ts").gte(since),
        ScanIndexForward=False,
    )
    return [_alert_out(a) for a in items]


def history(worker_id: str, hours: int, now: int) -> list[dict]:
    if not alerts.get_worker(worker_id):
        raise HttpError(404, f"No worker with id {worker_id}.")
    items = _query(
        "readings",
        KeyConditionExpression=Key("worker_id").eq(worker_id)
        & Key("ts").between(now - hours * 3600, now),
        ProjectionExpression="worker_id, ts, wbgt_cloud, ta, rh",
    )
    return [
        {
            "ts": int(r["ts"]),
            "wbgt": _num(_req(r, "wbgt_cloud", "ht_readings", "worker_id", "ts")),
            "t_air": _num(_req(r, "ta", "ht_readings", "worker_id", "ts")),
            "rh": _num(_req(r, "rh", "ht_readings", "worker_id", "ts")),
        }
        for r in items
    ]


def ack(alert_id: str, now: int) -> dict:
    """Supervisor "Mark resting". Same code path as the hat button."""
    alert = alerts.get_alert(alert_id)
    if not alert:
        raise HttpError(404, f"No alert with id {alert_id}.")
    if alert.get("cleared_ts") is not None:
        raise HttpError(409, "This alert has already cleared.")
    if alert.get("ack_ts") is not None:  # idempotent: a second click returns the first ack
        return {"alert_id": alert_id, "ack_ts": int(alert["ack_ts"])}

    updated = alerts.ack_alert(alert_id, now)
    if updated is not None:
        return {"alert_id": alert_id, "ack_ts": int(updated["ack_ts"])}

    # The conditional write lost a race: someone acked or cleared it between
    # our read and the write. Re-read to report which.
    alert = alerts.get_alert(alert_id)
    if alert is None:
        raise BadData(f"Alert {alert_id} disappeared from ht_alerts while acknowledging it.")
    if alert.get("ack_ts") is not None:
        return {"alert_id": alert_id, "ack_ts": int(alert["ack_ts"])}
    if alert.get("cleared_ts") is not None:
        raise HttpError(409, "This alert has already cleared.")
    raise BadData(
        f"Acknowledging alert {alert_id} failed its condition, but the alert has"
        " neither ack_ts nor cleared_ts."
    )


def mom_log(day: Date) -> list[dict]:
    """Per zone per SGT hour: highest reading and whether an alert (rest) was raised."""
    start = int(datetime(day.year, day.month, day.day, tzinfo=SGT).timestamp())
    end = start + 86400 - 1

    rows: dict[tuple[str, int], dict] = {}
    for w in _scan("workers", ProjectionExpression="worker_id"):
        for r in _query(
            "readings",
            KeyConditionExpression=Key("worker_id").eq(w["worker_id"]) & Key("ts").between(start, end),
            ProjectionExpression="worker_id, ts, #z, wbgt_cloud",
            ExpressionAttributeNames={"#z": "zone"},
        ):
            zone = _req(r, "zone", "ht_readings", "worker_id", "ts")
            v = float(_req(r, "wbgt_cloud", "ht_readings", "worker_id", "ts"))
            hour_ts = _hour(int(r["ts"]), start)
            row = rows.get((zone, hour_ts))
            if row is None:
                rows[(zone, hour_ts)] = {
                    "zone": zone, "hour_ts": hour_ts, "max_wbgt": v, "rest_triggered": False,
                }
            elif v > row["max_wbgt"]:
                row["max_wbgt"] = v

    for a in _query(
        "alerts",
        IndexName=db.ALERTS_GSI,
        KeyConditionExpression=Key("gsi_pk").eq(db.ALERTS_GSI_PK)
        & Key("raised_ts").between(start, end),
    ):
        zone = _req(a, "zone", "ht_alerts", "alert_id")
        hour_ts = _hour(int(a["raised_ts"]), start)
        row = rows.get((zone, hour_ts))
        if row is None:
            # process_reading stores the reading before it raises the alert, so
            # this means the readings are gone (30-day TTL) or the zones differ.
            raise BadData(
                f"Alert {a['alert_id']} was raised in {zone} at {a['raised_ts']}, but"
                f" ht_readings has no reading for {zone} in that hour of {day.isoformat()}."
            )
        row["rest_triggered"] = True

    out = sorted(rows.values(), key=lambda r: (r["hour_ts"], r["zone"]))
    for r in out:
        r["max_wbgt"] = round(r["max_wbgt"], 1)
    return out


# ------------------------------------------------------------------ shaping

def band(wbgt: float) -> str:
    """Zone band (°C WBGT): safe <28, caution 28-30, high 31-33, critical >=34."""
    if wbgt < 28:
        return "safe"
    if wbgt < 31:
        return "caution"
    if wbgt < 34:
        return "high"
    return "critical"


def _is_online(w: dict, now: int) -> bool:
    return w.get("last_seen") is not None and now - int(w["last_seen"]) <= OFFLINE_SEC


def _worker_out(w: dict, now: int) -> dict:
    status = _req(w, "status", "ht_workers", "worker_id")
    if status not in STORED_STATUSES:
        raise BadData(
            f"ht_workers item {w['worker_id']} has status {status!r}; expected one of"
            f" {sorted(STORED_STATUSES)}."
        )
    if not _is_online(w, now) and status not in NEEDS_ACTION:
        status = "offline"

    # A seeded worker whose hat has never reported has no last_seen and no
    # readings: send nulls. Once last_seen is set, process_reading has written
    # all three readings alongside it, so they must be there.
    if w.get("last_seen") is None:
        wbgt = t_air = rh = last_seen = None
    else:
        last_seen = int(w["last_seen"])
        wbgt = _num(_req(w, "wbgt", "ht_workers", "worker_id"))
        t_air = _num(_req(w, "t_air", "ht_workers", "worker_id"))
        rh = _num(_req(w, "rh", "ht_workers", "worker_id"))

    return {
        "worker_id": w["worker_id"],
        "name": _req(w, "name", "ht_workers", "worker_id"),
        "zone": _req(w, "zone", "ht_workers", "worker_id"),
        "buddy_id": w.get("buddy_id"),  # None means unpaired
        "wbgt": wbgt,
        "t_air": t_air,
        "rh": rh,
        "status": status,
        "last_seen": last_seen,
    }


def _alert_out(a: dict) -> dict:
    def ts(k):
        return int(a[k]) if a.get(k) is not None else None

    return {
        "alert_id": a["alert_id"],
        "worker_id": _req(a, "worker_id", "ht_alerts", "alert_id"),
        "zone": _req(a, "zone", "ht_alerts", "alert_id"),
        "wbgt": _num(_req(a, "wbgt", "ht_alerts", "alert_id")),
        "raised_ts": int(a["raised_ts"]),
        "ack_ts": ts("ack_ts"),
        "escalated_ts": ts("escalated_ts"),
        "cleared_ts": ts("cleared_ts"),
    }


def _req(item: dict, field: str, table: str, *key_fields: str):
    """item[field], or a 500 naming the table item that lacks it."""
    v = item.get(field)
    if v is None or v == "":
        key = ", ".join(f"{k}={item.get(k)!r}" for k in key_fields)
        raise BadData(f"{table} item ({key}) has no {field}.")
    return v


def _num(v) -> float:
    return round(float(v), 1)


def _hour(ts: int, day_start: int) -> int:
    return day_start + (ts - day_start) // 3600 * 3600


# --------------------------------------------------------------------- dynamo

def _scan(kind: str, **kwargs) -> list[dict]:
    tbl = db.table(kind)
    out: list[dict] = []
    while True:
        res = tbl.scan(**kwargs)
        out.extend(db.from_dynamo(i) for i in res["Items"])
        if "LastEvaluatedKey" not in res:
            return out
        kwargs["ExclusiveStartKey"] = res["LastEvaluatedKey"]


def _query(kind: str, **kwargs) -> list[dict]:
    tbl = db.table(kind)
    out: list[dict] = []
    while True:
        res = tbl.query(**kwargs)
        out.extend(db.from_dynamo(i) for i in res["Items"])
        if "LastEvaluatedKey" not in res:
            return out
        kwargs["ExclusiveStartKey"] = res["LastEvaluatedKey"]


# ----------------------------------------------------------------- request

def _check_key(event) -> None:
    expected = os.environ.get("READ_API_KEY")
    if not expected:
        raise HttpError(500, "READ_API_KEY is not set on the read_api Lambda.")
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    if not hmac.compare_digest(headers.get("x-api-key", ""), expected):
        raise HttpError(401, "Missing or wrong x-api-key.")


def _route_of(event) -> tuple[str, str]:
    """Method and path from a payload 2.0 event, minus any named stage prefix."""
    if event.get("version") != "2.0":
        raise HttpError(
            500,
            f"read_api expects payload format 2.0, got version {event.get('version')!r}."
            " Set the API Gateway integration's payload format version to 2.0.",
        )
    ctx = event["requestContext"]
    method = ctx["http"]["method"].upper()
    path = event["rawPath"]
    stage = ctx.get("stage")
    if stage and stage != "$default" and path.startswith(f"/{stage}/"):
        path = path[len(stage) + 1:]
    return method, path.rstrip("/") or "/"


def _only(method: str, allowed: str) -> None:
    if method != allowed:
        raise HttpError(405, f"Use {allowed} for this route.")


def _int(raw, name: str, lo: int, hi: int | None = None) -> int:
    span = f"from {lo} to {hi}" if hi is not None else f"{lo} or more"
    if raw is None or raw == "":
        raise HttpError(400, f"{name} is required: a whole number {span}.")
    if not re.fullmatch(r"\d+", raw) or int(raw) < lo or (hi is not None and int(raw) > hi):
        raise HttpError(400, f"{name} must be a whole number {span}, got {raw!r}.")
    return int(raw)


def _calendar_date(raw) -> Date:
    if not raw:
        raise HttpError(400, "date is required, written like 2026-11-15 (SGT).")
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            raise ValueError
        return Date.fromisoformat(raw)
    except ValueError:
        raise HttpError(400, f"date must be a real day written like 2026-11-15, got {raw!r}.")


def _json(status: int, body) -> dict:
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json", "cache-control": "no-store"},
        "body": json.dumps(body, separators=(",", ":")),
    }
