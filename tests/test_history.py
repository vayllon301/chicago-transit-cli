import time

import pytest

from chicago_transit import history, train
from chicago_transit.errors import MissingAPIKey, NotFound, UpstreamError


def _train(run, next_map_id, direction="Kimball-bound", delayed=False):
    return {
        "line": "Brown", "run": run, "destination": "Kimball", "direction": direction,
        "next_station": None, "next_map_id": next_map_id, "next_stop_id": None, "next_arrival": None,
        "due": False, "delayed": delayed, "lat": 41.88, "lon": -87.63, "heading": 0,
    }


def _seed(db):
    """30 polls a minute apart, with an outage between minutes 19 and 26."""
    conn = history.connect(db)
    base = int(time.time()) - 3600
    plan = {
        "401": {3: "40730", 4: "40730", 5: "40730", 6: "40460", 7: "40460"},
        "402": {14: "40730", 15: "40730", 16: "40460"},
        "403": {15: "40730", 16: "40730", 17: "40460"},
        "404": {26: "40730", 27: "40730", 28: "40460"},
    }
    for minute in range(30):
        if 20 <= minute <= 25:
            continue
        trains = [_train(run, stops[minute], delayed=(run == "402")) for run, stops in plan.items() if minute in stops]
        history._store(conn, base + 60 * minute, "brn", {"as_of": None, "count": len(trains), "trains": trains}, None)
    conn.close()
    return base


def test_headways_and_outages(tmp_path):
    db = tmp_path / "h.sqlite"
    base = _seed(db)
    result = history.headways("Washington/Wells", "brown", since="2h", db_path=db)
    assert result["typical_interval_s"] == 60
    d = result["directions"]["Kimball-bound"]
    assert d["trains_passed"] == 4
    assert d["headways"] == 2 and d["skipped_over_outages"] == 1
    assert d["median_min"] == 5.5 and d["max_min"] == 10.0 and d["bunched_under_2min"] == 1
    assert d["longest_gaps"][0]["minutes"] == 10.0
    assert base > 0


def test_summary(tmp_path):
    db = tmp_path / "h.sqlite"
    _seed(db)
    result = history.summary(since="2h", db_path=db)
    assert result["polls"] == 24 and result["polls_ok"] == 24
    assert len(result["outages"]) == 1
    brown = result["lines"]["Brown"]
    assert brown["distinct_runs"] == 4 and brown["max_trains_in_service"] == 2
    assert 0 < brown["delayed_share"] < 1


def test_missing_db(tmp_path):
    with pytest.raises(NotFound):
        history.summary(db_path=tmp_path / "none.sqlite")


def test_record_one_poll(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(train, "positions", lambda lines, ttl: {"as_of": "x", "count": 1, "trains": [_train("9", "40730")]})
    result = history.record(db_path=tmp_path / "r.sqlite", interval=60, max_polls=1, on_poll=seen.append)
    assert result["polls"] == 1 and result["ok"] == 1 and seen[0]["trains"] == 1
    conn = history.connect(tmp_path / "r.sqlite")
    assert conn.execute("SELECT COUNT(*) FROM train_obs").fetchone()[0] == 1


def test_record_stops_on_bad_key(tmp_path, monkeypatch):
    def boom(lines, ttl):
        raise UpstreamError("CTA Train Tracker", "rejected", code="101")

    monkeypatch.setattr(train, "positions", boom)
    with pytest.raises(UpstreamError):
        history.record(db_path=tmp_path / "r.sqlite", interval=60, max_polls=5)
    conn = history.connect(tmp_path / "r.sqlite")
    assert conn.execute("SELECT ok FROM polls").fetchall()[0][0] == 0


def test_record_guards(tmp_path, no_keys):
    with pytest.raises(ValueError):
        history.record(db_path=tmp_path / "r.sqlite", interval=5)
    with pytest.raises(MissingAPIKey):
        history.record(db_path=tmp_path / "r.sqlite", interval=60)


def test_summary_counts_only_polls_that_asked_for_the_line(tmp_path):
    db = tmp_path / "h.sqlite"
    conn = history.connect(db)
    now = int(time.time()) - 600
    history._store(conn, now, "brn", {"as_of": None, "count": 1, "trains": [_train("1", "40730")]}, None)
    red = dict(_train("2", "41660"), line="Red")
    history._store(conn, now + 60, "red", {"as_of": None, "count": 1, "trains": [red]}, None)
    conn.close()
    result = history.summary(since="1h", db_path=db)
    assert result["lines"]["Brown"]["avg_trains_in_service"] == 1.0
    assert result["lines"]["Red"]["avg_trains_in_service"] == 1.0


def test_queries_do_not_write_to_the_database(tmp_path):
    import sqlite3

    foreign = tmp_path / "other.sqlite"
    conn = sqlite3.connect(foreign)
    conn.execute("CREATE TABLE mine(x)")
    conn.commit()
    conn.close()
    with pytest.raises(NotFound, match="not a chicago-transit history database"):
        history.summary(db_path=foreign)
    conn = sqlite3.connect(foreign)
    assert [r[0] for r in conn.execute("SELECT name FROM sqlite_master")] == ["mine"]
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    conn.close()

    db = tmp_path / "h.sqlite"
    _seed(db)
    before = db.read_bytes()
    history.summary(since="2h", db_path=db)
    history.headways("Washington/Wells", "brown", since="2h", db_path=db)
    assert db.read_bytes() == before


def test_headways_do_not_load_every_observation(tmp_path):
    import tracemalloc

    db = tmp_path / "h.sqlite"
    conn = history.connect(db)
    base = int(time.time()) - 7200
    for minute in range(100):
        cur = conn.execute("INSERT INTO polls(ts, ok, lines, n_trains) VALUES (?, 1, 'brn', 600)", (base + 60 * minute,))
        conn.executemany(
            "INSERT INTO train_obs(poll_id, ts, line, run, direction, next_map_id, due, delayed)"
            " VALUES (?, ?, 'Brown', ?, 'Kimball-bound', '40460', 0, 0)",
            [(cur.lastrowid, base + 60 * minute, str(run)) for run in range(600)],
        )
    conn.commit()
    conn.close()
    history.headways("Washington/Wells", "brown", since="3h", db_path=db)  # warm the station index
    tracemalloc.start()
    history.headways("Washington/Wells", "brown", since="3h", db_path=db)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert peak < 2_000_000  # 60,000 rows held at once take about 15 MB


@pytest.mark.parametrize("interval", [float("nan"), float("inf")])
def test_record_rejects_non_finite_interval(tmp_path, monkeypatch, interval):
    monkeypatch.setattr(train, "positions", lambda lines, ttl: {"as_of": "x", "count": 0, "trains": []})
    with pytest.raises(ValueError):
        history.record(db_path=tmp_path / "r.sqlite", interval=interval, max_polls=2)
