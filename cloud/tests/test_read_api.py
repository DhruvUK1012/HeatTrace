"""read_api on moto tables: routes, shapes (dashboard/lib/types.ts), auth, errors."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from conftest import load_handler

from shared import alerts, db

api = load_handler("read_api")
KEY = "test-key"
SGT = timezone(timedelta(hours=8))


@pytest.fixture(autouse=True)
def api_key(monkeypatch):
    monkeypatch.setenv("READ_API_KEY", KEY)


def call(method, path, query=None, key=KEY, stage="$default"):
    event = {
        "version": "2.0",
        "rawPath": path,
        "queryStringParameters": query,
        "headers": {"x-api-key": key} if key is not None else {},
        "requestContext": {"http": {"method": method}, "stage": stage},
    }
    res = api.handler(event)
    assert res["headers"]["content-type"] == "application/json"
    return res["statusCode"], json.loads(res["body"])


def put_worker(wid, **fields):
    db.table("workers").put_item(Item=db.to_dynamo({"worker_id": wid, **fields}))


def put_alert(alert_id, wid, zone, raised_ts, **fields):
    db.table("alerts").put_item(
        Item=db.to_dynamo(
            {"alert_id": alert_id, "gsi_pk": "ALL", "worker_id": wid, "zone": zone,
             "wbgt": 32.4, "raised_ts": raised_ts, **fields}
        )
    )


def put_reading(wid, ts, wbgt, zone="Z2", ta=31.0, rh=70.0):
    db.table("readings").put_item(
        Item=db.to_dynamo({"worker_id": wid, "ts": ts, "zone": zone, "wbgt_cloud": wbgt,
                           "ta": ta, "rh": rh})
    )


@pytest.fixture
def now(monkeypatch):
    t = 1_800_000_000
    monkeypatch.setattr(api.time, "time", lambda: t)
    return t


# ---------------------------------------------------------------- auth

def test_rejects_missing_and_wrong_key(aws):
    assert call("GET", "/workers", key=None)[0] == 401
    assert call("GET", "/workers", key="nope")[0] == 401


def test_fails_closed_without_configured_key(aws, monkeypatch):
    monkeypatch.delenv("READ_API_KEY")
    status, body = call("GET", "/workers")
    assert status == 500 and "READ_API_KEY" in body["error"]


def test_unknown_route_and_wrong_method(aws):
    assert call("GET", "/nope")[0] == 404
    assert call("POST", "/workers")[0] == 405
    assert call("GET", "/alerts/A-1/ack")[0] == 405


def test_strips_named_stage_prefix(seed):
    assert call("GET", "/prod/workers", stage="prod")[0] == 200


def test_rejects_payload_format_1(aws):
    res = api.handler({"httpMethod": "GET", "path": "/workers", "headers": {"x-api-key": KEY}})
    assert res["statusCode"] == 500 and "payload format 2.0" in json.loads(res["body"])["error"]


def test_unexpected_error_names_type_and_request_id(aws, monkeypatch):
    def boom(now):
        raise RuntimeError("table gone")

    monkeypatch.setattr(api, "list_workers", boom)
    event = {"version": "2.0", "rawPath": "/workers", "headers": {"x-api-key": KEY},
             "requestContext": {"http": {"method": "GET"}, "stage": "$default"}}
    ctx = type("Ctx", (), {"aws_request_id": "req-123"})()
    res = api.handler(event, ctx)
    body = json.loads(res["body"])
    assert res["statusCode"] == 500
    assert "RuntimeError: table gone" in body["error"] and "req-123" in body["error"]


# ------------------------------------------------------------- workers

def test_workers_shape_and_derived_offline(aws, now):
    put_worker("W01", name="Lim", zone="Z3", buddy_id="W02", wbgt=29.04, t_air=31.2,
               rh=70, status="ok", last_seen=now - 10, rolling=[29.0], open_alert_id=None)
    put_worker("W02", name="Tan", zone="Z3", buddy_id="W01", wbgt=28.0, t_air=30.0,
               rh=65, status="ok", last_seen=now - 121)
    put_worker("W03", name="Faizal", zone="Z2", wbgt=33.0, t_air=34.0, rh=70,
               status="escalated", last_seen=now - 600)
    put_worker("W04", name="Rajesh", zone="Z2", buddy_id="W03", status="ok")  # seeded, never reported

    status, body = call("GET", "/workers")
    assert status == 200
    by = {w["worker_id"]: w for w in body}
    assert set(by["W01"]) == {"worker_id", "name", "zone", "buddy_id", "wbgt", "t_air",
                              "rh", "status", "last_seen"}
    assert by["W01"]["status"] == "ok" and by["W01"]["wbgt"] == 29.0
    assert by["W02"]["status"] == "offline"
    assert by["W03"]["status"] == "escalated"  # needs action beats offline
    assert by["W04"] == {"worker_id": "W04", "name": "Rajesh", "zone": "Z2", "buddy_id": "W03",
                         "wbgt": None, "t_air": None, "rh": None, "status": "offline",
                         "last_seen": None}


@pytest.mark.parametrize("missing", ["name", "zone", "status", "wbgt", "t_air", "rh"])
def test_workers_missing_field_is_an_error(aws, now, missing):
    w = dict(name="Lim", zone="Z3", wbgt=29.0, t_air=31.0, rh=70, status="ok", last_seen=now)
    del w[missing]
    put_worker("W01", **w)
    status, body = call("GET", "/workers")
    assert status == 500 and "W01" in body["error"] and missing in body["error"]


def test_workers_unknown_stored_status_is_an_error(aws, now):
    put_worker("W01", name="Lim", zone="Z3", wbgt=29.0, t_air=31.0, rh=70, status="offline",
               last_seen=now)
    status, body = call("GET", "/workers")
    assert status == 500 and "'offline'" in body["error"]


# --------------------------------------------------------------- zones

def test_zones_from_online_workers_with_band_from_avg(aws, now):
    put_worker("W05", zone="Z1", wbgt=29.4, status="ok", last_seen=now)
    put_worker("W06", zone="Z1", wbgt=34.2, status="alert", last_seen=now)
    put_worker("W07", zone="Z4", wbgt=27.6, status="ok", last_seen=now)
    put_worker("W08", zone="Z4", wbgt=40.0, status="ok", last_seen=now - 500)  # offline
    put_worker("W09", zone="Z5", wbgt=30.0, status="ok", last_seen=now - 500)  # zone all offline

    status, body = call("GET", "/zones")
    assert status == 200
    assert body == [
        {"zone": "Z1", "avg_wbgt": 31.8, "max_wbgt": 34.2, "worker_count": 2, "band": "high"},
        {"zone": "Z4", "avg_wbgt": 27.6, "max_wbgt": 27.6, "worker_count": 1, "band": "safe"},
        {"zone": "Z5", "avg_wbgt": None, "max_wbgt": None, "worker_count": 0, "band": None},
    ]


@pytest.mark.parametrize("v,b", [(27.9, "safe"), (28, "caution"), (30.9, "caution"),
                                 (31, "high"), (33.9, "high"), (34, "critical")])
def test_band_edges(v, b):
    assert api.band(v) == b


# -------------------------------------------------------------- alerts

def test_alerts_since_newest_first_with_nulls(aws):
    put_alert("A-W03-100", "W03", "Z2", 100)
    put_alert("A-W03-200", "W03", "Z2", 200, ack_ts=230)
    put_alert("A-W05-300", "W05", "Z1", 300, escalated_ts=900)

    status, body = call("GET", "/alerts", {"since": "150"})
    assert status == 200
    assert [a["alert_id"] for a in body] == ["A-W05-300", "A-W03-200"]
    assert body[1] == {"alert_id": "A-W03-200", "worker_id": "W03", "zone": "Z2", "wbgt": 32.4,
                       "raised_ts": 200, "ack_ts": 230, "escalated_ts": None, "cleared_ts": None}
    assert len(call("GET", "/alerts", {"since": "0"})[1]) == 3
    assert "gsi_pk" not in body[0]


def test_alert_missing_zone_is_an_error(aws):
    db.table("alerts").put_item(Item=db.to_dynamo(
        {"alert_id": "A-1", "gsi_pk": "ALL", "worker_id": "W03", "wbgt": 32.0, "raised_ts": 100}))
    status, body = call("GET", "/alerts", {"since": "0"})
    assert status == 500 and "A-1" in body["error"] and "zone" in body["error"]


@pytest.mark.parametrize("since", [None, "", "-1", "abc", "1.5"])
def test_alerts_bad_since(aws, since):
    assert call("GET", "/alerts", None if since is None else {"since": since})[0] == 400


# ------------------------------------------------------------- history

def test_history_window_and_shape(aws, now):
    put_worker("W01", zone="Z3")
    put_reading("W01", now - 9 * 3600, 30.0)  # outside 8 h
    put_reading("W01", now - 3600, 31.04, ta=33.0, rh=71)
    put_reading("W01", now - 60, 32.0)
    put_reading("W02", now - 60, 99.0)  # other worker

    status, body = call("GET", "/workers/W01/history", {"hours": "8"})
    assert status == 200
    assert body == [
        {"ts": now - 3600, "wbgt": 31.0, "t_air": 33.0, "rh": 71.0},
        {"ts": now - 60, "wbgt": 32.0, "t_air": 31.0, "rh": 70.0},
    ]
    assert len(call("GET", "/workers/W01/history", {"hours": "10"})[1]) == 3


def test_history_errors(aws):
    assert call("GET", "/workers/W99/history", {"hours": "8"})[0] == 404
    put_worker("W01")
    assert call("GET", "/workers/W01/history")[0] == 400  # hours is required
    assert call("GET", "/workers/W01/history", {"hours": "0"})[0] == 400
    assert call("GET", "/workers/W01/history", {"hours": "25"})[0] == 400


# ----------------------------------------------------------------- ack

def test_ack_runs_shared_lifecycle(seed, now):
    put_alert("A-W03-1", "W03", "Z2", now - 120)
    db.table("workers").update_item(
        Key={"worker_id": "W03"}, UpdateExpression="SET #s = :a, open_alert_id = :id",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":a": "alert", ":id": "A-W03-1"},
    )

    status, body = call("POST", "/alerts/A-W03-1/ack")
    assert status == 200 and body == {"alert_id": "A-W03-1", "ack_ts": now}
    assert alerts.get_worker("W03")["status"] == "resting"
    assert ("heattrace/W04/cmd", {"alert": 0}) in seed["published"]  # buddy stands down

    # Second click is idempotent and keeps the first ack time.
    assert call("POST", "/alerts/A-W03-1/ack") == (200, {"alert_id": "A-W03-1", "ack_ts": now})


def test_ack_errors(aws):
    assert call("POST", "/alerts/A-nope/ack")[0] == 404
    put_alert("A-W03-1", "W03", "Z2", 100, ack_ts=200, cleared_ts=1200)
    status, body = call("POST", "/alerts/A-W03-1/ack")
    assert status == 409 and "cleared" in body["error"]


def test_ack_url_encoded_id(seed, now):
    put_alert("A W03", "W03", "Z2", now - 60)
    assert call("POST", "/alerts/A%20W03/ack")[0] == 200


# ------------------------------------------------------------- mom-log

def sgt(y, m, d, h, mi=0):
    return int(datetime(y, m, d, h, mi, tzinfo=SGT).timestamp())


def test_mom_log_per_zone_per_sgt_hour(aws):
    put_worker("W03", zone="Z2")
    put_worker("W05", zone="Z1")
    put_reading("W03", sgt(2026, 11, 15, 9, 5), 30.1, zone="Z2")
    put_reading("W03", sgt(2026, 11, 15, 9, 55), 31.26, zone="Z2")
    put_reading("W05", sgt(2026, 11, 15, 9, 30), 29.0, zone="Z1")
    put_reading("W03", sgt(2026, 11, 15, 10, 0), 32.5, zone="Z2")
    put_reading("W03", sgt(2026, 11, 14, 23, 59), 40.0, zone="Z2")  # previous SGT day
    put_reading("W03", sgt(2026, 11, 16, 0, 0), 40.0, zone="Z2")    # next SGT day
    put_alert("A-W03-x", "W03", "Z2", sgt(2026, 11, 15, 10, 20))

    status, body = call("GET", "/mom-log", {"date": "2026-11-15"})
    assert status == 200
    assert body == [
        {"zone": "Z1", "hour_ts": sgt(2026, 11, 15, 9), "max_wbgt": 29.0, "rest_triggered": False},
        {"zone": "Z2", "hour_ts": sgt(2026, 11, 15, 9), "max_wbgt": 31.3, "rest_triggered": False},
        {"zone": "Z2", "hour_ts": sgt(2026, 11, 15, 10), "max_wbgt": 32.5, "rest_triggered": True},
    ]


@pytest.mark.parametrize("d", [None, "", "2026-02-30", "15-11-2026", "2026-1-5", "today"])
def test_mom_log_bad_date(aws, d):
    assert call("GET", "/mom-log", None if d is None else {"date": d})[0] == 400


def test_mom_log_alert_without_readings_is_an_error(aws):
    put_worker("W03", zone="Z2")
    put_alert("A-W03-x", "W03", "Z2", sgt(2026, 11, 15, 10, 20))
    status, body = call("GET", "/mom-log", {"date": "2026-11-15"})
    assert status == 500 and "A-W03-x" in body["error"]
