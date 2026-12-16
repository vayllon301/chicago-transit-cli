"""Trip ranking, walking limits, accessibility confidence, the 'L' timetable, saved trips, init and --watch."""

from __future__ import annotations

import io
import json
import random
import zipfile
from datetime import datetime, timedelta

import httpx
import pytest

from chicago_transit import (
    cli,
    compact,
    config,
    gtfs,
    net,
    onboard,
    stations,
    timetable,
    timeutil,
    train,
    trip,
)
from chicago_transit.errors import Ambiguous, ConfigError, MissingAPIKey, NotFound

from .conftest import load
from .test_metra import at, schedule_zip
from .test_trip import _call, _empty_alerts

NOW = datetime(2026, 12, 7, 8, 0, tzinfo=timeutil.CHICAGO)  # Monday
L_ONLY = {"include_metra": False, "include_alerts": False}

HOWARD, BELMONT, FULLERTON, ADDISON_BROWN = "40900", "41320", "41220", "41440"


def ts(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


def platform(map_id: str, line: str) -> str:
    """A platform id of the station that the line uses."""
    st = stations.index().by_map_id[map_id]
    return next(s.stop_id for s in st.stops if line in s.lines)


def clock(minutes: float) -> str:
    total = round(minutes * 60)
    return f"{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"


def sync_timetable(http, trips: list[tuple[str, str, str, list[tuple[str, float]]]], *, end: str = "20261231") -> None:
    """Serve and sync a GTFS zip. Each trip: (line, service, headsign, [(map_id, minutes after midnight)])."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("stops.txt", "stop_id,stop_name,stop_lat,stop_lon,location_type,wheelchair_boarding\n1850,Clark & Lake,41.8857,-87.6309,0,1\n")
        zf.writestr("trips.txt", "route_id,service_id,trip_id\n22,WK,bus\n" + "".join(f"{ln},{svc},t{i}\n" for i, (ln, svc, _, _) in enumerate(trips)))
        rows = [
            f"t{i},{clock(m)},{clock(m)},{platform(mid, ln)},{seq},{head}\n"
            for i, (ln, _, head, stops) in enumerate(trips)
            for seq, (mid, m) in enumerate(stops, start=1)
        ]
        zf.writestr("stop_times.txt", "trip_id,arrival_time,departure_time,stop_id,stop_sequence,stop_headsign\n" + "".join(rows))
        zf.writestr(
            "calendar.txt",
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            f"WK,1,1,1,1,1,0,0,20261201,{end}\nSU,0,0,0,0,0,0,1,20261201,{end}\n",
        )
        zf.writestr("calendar_dates.txt", "service_id,date,exception_type\nWK,20261225,2\nSU,20261225,1\n")
    http.add("/google_transit.zip", httpx.Response(200, content=buf.getvalue()))
    gtfs.sync()


def red_south(*starts: float, service: str = "WK") -> list:
    return [("Red", service, "95th/Dan Ryan", [(HOWARD, m), (BELMONT, m + 20), (FULLERTON, m + 24)]) for m in starts]


# -- ranking ----------------------------------------------------------------------------------


def eta(line: str, dest: str, minute: int, platform_id: str) -> dict:
    return {
        "staId": HOWARD, "stpId": platform_id, "staNm": "Howard", "stpDe": "x", "rn": "1", "rt": line, "destNm": dest, "trDr": "5",
        "prdt": "2026-12-07T08:00:00", "arrT": f"2026-12-07T08:{minute:02d}:00", "isApp": "0", "isSch": "0", "isDly": "0", "isFlt": "0",
    }


@pytest.fixture
def purple_late_red_soon(http):
    etas = [eta("Red", "95th/Dan Ryan", 3, "30174"), eta("P", "Loop", 20, "30176")]

    def respond(request):
        wanted = [e for e in etas if e["rt"] == request.url.params.get("rt")]
        return {"ctatt": {"tmst": "2026-12-07T08:00:00", "errCd": "0", "errNm": None, "eta": wanted}}

    http.add("/ttarrivals.aspx", respond)


@pytest.mark.parametrize("max_options", [1, 3])
def test_earliest_arrival_ranks_first(purple_late_red_soon, max_options):
    # The Purple Express is the shorter ride, but its next train is 17 minutes behind the Red Line's.
    res = trip.plan_trip(HOWARD, BELMONT, max_options=max_options, now=NOW, **L_ONLY)
    first = res["options"][0]
    assert first["legs"][0]["line"] == "Red"
    assert first["arrive_at"] == min(o["arrive_at"] for o in res["options"])


def test_preferences_rank_by_transfers_and_walking(no_keys):
    for prefer, field in (("fewest-transfers", "transfers"), ("least-walking", "walk_minutes")):
        res = trip.plan_trip("41.9484,-87.6553", "Midway", prefer=prefer, now=NOW, **L_ONLY)
        values = [round(o[field]) for o in res["options"]]
        assert values and values == sorted(values)
    with pytest.raises(ValueError, match="Unknown preference"):
        trip.plan_trip(HOWARD, BELMONT, prefer="scenic", now=NOW, **L_ONLY)


# -- walking limit ----------------------------------------------------------------------------


def test_explicit_walking_limit_is_hard(http, no_keys, monkeypatch):
    http.add("/alerts.aspx", _empty_alerts())
    for limit in (2, 3, 6):
        res = trip.plan_trip("40260", "Midway", accessible=True, max_walk_minutes=limit, include_metra=False, now=NOW)
        assert all(lg["minutes"] <= limit for o in res["options"] for lg in o["legs"] if lg["mode"] == "walk")

    # A saved place may pin a station beyond the default range, but not beyond a limit the caller set.
    monkeypatch.setenv("CHICAGO_TRANSIT_PLACES", json.dumps({"far": {"lat": 41.9484, "lon": -87.6553, "station": "Midway"}}))
    pinned = trip.plan_trip("far", "Clark/Lake", now=NOW, **L_ONLY)
    assert next(lg for lg in pinned["options"][0]["legs"] if lg["mode"] == "train")["from_station"] == "Midway"
    limited = trip.plan_trip("far", "Clark/Lake", max_walk_minutes=10, now=NOW, **L_ONLY)
    assert limited["options"] and limited["options"][0]["walk_minutes"] <= 10
    assert any("farther than the walking limit" in n for n in limited["notes"])


# -- accessibility confidence -----------------------------------------------------------------


def test_accessibility_is_unknown_when_alerts_fail(http, no_keys, capsys):
    http.add("/alerts.aspx", httpx.Response(503))
    args = {"origin": "Clark/Lake", "destination": "Midway", "accessible": True, "include_metra": False}
    res = trip.plan_trip(**args, now=NOW)
    acc = res["options"][0]["accessibility"]
    assert acc["all_accessible"] is None and "unavailable" in acc["unverified"][0]
    _, mcp = _call("plan_trip", args)
    option = mcp.structured_content["options"][0]
    assert option["accessible"] is None and option["accessible_unknown_because"]
    assert cli.main(["trip", "Clark/Lake", "Midway", "--accessible", "--no-metra"]) == 0
    out = capsys.readouterr().out
    assert "not confirmed" in out and "no reported elevator outages" not in out


def test_known_barrier_beats_unknown_and_later_trips_are_unconfirmed(http, no_keys):
    http.add("/alerts.aspx", _empty_alerts())
    assert trip.plan_trip("Clark/Lake", "Midway", include_metra=False, now=NOW)["options"][0]["accessibility"]["all_accessible"] is True
    later = trip.plan_trip("Clark/Lake", "Midway", depart_at="tomorrow 08:00", include_metra=False, now=NOW)
    assert later["options"][0]["accessibility"]["all_accessible"] is None
    non_ada = trip.plan_trip(ADDISON_BROWN, "40730", now=NOW, **L_ONLY)  # ADA status is static
    ada = [stations.index().by_map_id[m].ada for m in (ADDISON_BROWN, "40730")]
    assert non_ada["options"][0]["accessibility"]["all_accessible"] is (None if all(ada) else False)


def test_alert_window_decides_for_later_trips():
    alert = {"start": "2026-12-10T00:00:00-06:00", "end": "2026-12-12T00:00:00-06:00"}
    day = lambda d, h=12: datetime(2026, 12, d, h, tzinfo=timeutil.CHICAGO)  # noqa: E731
    assert [trip._in_effect(alert, day(d)) for d in (9, 10, 12, 13)] == [False, True, True, False]
    assert trip._in_effect({**alert, "open_ended": True}, day(20))
    assert trip._in_effect({"start": None, "end": "someday"}, day(20))


# -- timetable --------------------------------------------------------------------------------


def test_timetable_rides_calendar_and_late_night(http):
    sync_timetable(http, [*red_south(480, 490, 24 * 60 + 15), *red_south(500, service="SU")])
    at = lambda *a: datetime(*a, tzinfo=timeutil.CHICAGO)  # noqa: E731

    def departures(when):
        return [r.departure.astimezone(timeutil.CHICAGO).strftime("%d %H:%M") for r in timetable.next_rides("Red", HOWARD, BELMONT, when)]

    assert departures(at(2026, 12, 7, 8, 1)) == ["07 08:10"]
    assert departures(at(2026, 12, 8, 0, 0)) == ["08 00:15"]  # Monday's 24:15 trip
    assert departures(at(2026, 12, 12, 0, 0)) == ["12 00:15"]  # Friday's, on Saturday morning
    assert departures(at(2026, 12, 12, 8, 0)) == []
    assert departures(at(2026, 12, 25, 8, 0)) == ["25 08:20"]  # holiday: Sunday service replaces weekday
    assert timetable.covers(at(2026, 12, 31, 23, 0)) and not timetable.covers(at(2027, 1, 1, 0, 0))


def test_timetable_ignores_the_long_way_around_the_loop(http):
    long_way = ("Brn", "WK", "Loop", [(BELMONT, 480), ("40730", 500), ("40380", 510), (BELMONT, 530), (ADDISON_BROWN, 534)])
    sync_timetable(http, [long_way, ("Brn", "WK", "Kimball", [(BELMONT, 485), (ADDISON_BROWN, 540)])])
    assert len(timetable.next_rides("Brn", BELMONT, ADDISON_BROWN, NOW)) == 1
    short = timetable.next_rides("Brn", BELMONT, ADDISON_BROWN, NOW, max_ride_minutes=10, window_minutes=60)
    assert [r.departure.astimezone(timeutil.CHICAGO).hour * 60 + r.departure.minute for r in short] == [530]


def test_keyless_arrivals_come_from_the_timetable(http, no_keys, monkeypatch):
    monkeypatch.setattr(timeutil, "now", lambda: NOW)
    with pytest.raises(MissingAPIKey):
        train.arrivals("Howard")
    sync_timetable(http, red_south(485, 495))
    res = train.arrivals("Howard")
    assert res["source"] == "timetable" and "scheduled" in res["notes"][0]
    assert [(a["minutes"], a["live"], a["direction"]) for a in res["arrivals"]] == [(5, False, "95th/Dan Ryan-bound"), (15, False, "95th/Dan Ryan-bound")]
    assert train.arrivals(FULLERTON)["arrivals"] == []  # trips end here, so nothing departs


def test_expired_timetable_is_not_used(http, no_keys):
    sync_timetable(http, red_south(480, 490), end="20261206")
    res = trip.plan_trip(HOWARD, FULLERTON, now=NOW, **L_ONLY)
    assert res["options"][0]["legs"][0]["departure_source"] == "estimated"
    assert any("does not cover this date" in n for n in res["notes"])


# -- depart_at and arrive_by ------------------------------------------------------------------


def test_depart_at_uses_the_timetable_not_live_data(http):
    sync_timetable(http, red_south(*range(1020, 1080, 10)))
    res = trip.plan_trip(HOWARD, BELMONT, depart_at="17:05", now=NOW, **L_ONLY)
    opt = res["options"][0]
    assert (opt["leave_at"][11:16], opt["legs"][0]["board_at"][11:16], opt["arrive_at"][11:16]) == ("17:08", "17:10", "17:30")
    assert opt["legs"][0]["next_train_at"][11:16] == "17:20"
    assert opt["total_minutes"] == 22 and opt["total_from_now_minutes"] == 570
    assert not [r for r in http.requests if r.url.path.endswith("ttarrivals.aspx")]


def test_arrive_by_finds_the_last_train_that_makes_it(http, no_keys):
    sync_timetable(http, red_south(*range(480, 560, 10)))
    res = trip.plan_trip(HOWARD, BELMONT, arrive_by="09:00", now=NOW, **L_ONLY)
    opt = res["options"][0]
    assert (opt["leave_at"][11:16], opt["arrive_at"][11:16], opt["spare_minutes"]) == ("08:38", "09:00", 0)
    assert trip.plan_trip(HOWARD, BELMONT, arrive_by="08:59", now=NOW, **L_ONLY)["options"][0]["spare_minutes"] == 9
    small = compact.plan_trip(res)
    assert small["arrive_by"].startswith("2026-12-07T09:00") and small["options"][0]["spare_min"] == 0


def test_arrive_by_out_of_reach_says_so(http, no_keys):
    sync_timetable(http, red_south(*range(480, 560, 10)))
    res = trip.plan_trip(HOWARD, BELMONT, arrive_by="08:15", now=NOW, **L_ONLY)
    assert res["options"][0]["arrive_at"][11:16] == "08:30" and "spare_minutes" not in res["options"][0]
    assert any("No trip arrives by 08:15" in n for n in res["notes"])


def test_arrive_by_without_a_timetable_allows_a_full_headway(no_keys):
    now_plan = trip.plan_trip(HOWARD, "95th/Dan Ryan", now=NOW, **L_ONLY)["options"][0]
    opt = trip.plan_trip(HOWARD, "95th/Dan Ryan", arrive_by="12:00", now=NOW, **L_ONLY)["options"][0]
    assert opt["arrive_at"][11:16] == "12:00" and opt["total_minutes"] > now_plan["total_minutes"]
    assert (ts(opt["arrive_at"]) - ts(opt["leave_at"])).total_seconds() / 60 == pytest.approx(opt["total_minutes"], abs=0.1)


def test_no_service_is_not_blamed_on_walking(http, no_keys):
    sync_timetable(http, red_south(480))
    res = trip.plan_trip(HOWARD, BELMONT, depart_at="13:00", now=NOW, **L_ONLY)
    assert res["options"] == [] and "no 'L' train" in res["notes"][-1]


def test_stations_no_train_serves_are_treated_as_closed(http, no_keys):
    # State/Lake (40260) is closed: Green trains run past it, so Red riders have to change at Roosevelt.
    red = [("Red", "WK", "95th/Dan Ryan", [(HOWARD, m), ("41660", m + 30), ("41400", m + 36)]) for m in (482, 490)]
    green = [("G", "WK", "Cottage Grove", [("40380", m), ("41700", m + 3), ("41400", m + 8), ("41120", m + 12)]) for m in (515, 525, 535)]
    sync_timetable(http, [*red, *green])
    res = trip.plan_trip(HOWARD, "41120", now=NOW, **L_ONLY)
    assert res["options"] and "40260" not in json.dumps(res)
    assert next(lg for lg in res["options"][0]["legs"] if lg["mode"] == "transfer")["map_id"] == "41400"
    from_closed = trip.plan_trip("40260", "41120", now=NOW, **L_ONLY)
    assert from_closed["options"] and any("State/Lake is closed" in n for n in from_closed["notes"])


def test_transfers_wait_for_a_real_train(http, no_keys):
    brown = [("Brn", "WK", "Loop", [(FULLERTON, m), ("40730", m + 14)]) for m in (500, 506, 514)]
    sync_timetable(http, [*red_south(482), *brown])
    res = trip.plan_trip(HOWARD, "40730", now=NOW, **L_ONLY)
    legs = [lg for lg in res["options"][0]["legs"] if lg["mode"] == "train"]
    # Red reaches Fullerton at 08:26; with a 1.5 min platform change the 08:26 Brown is gone.
    assert [lg["board_at"][11:16] for lg in legs] == ["08:02", "08:34"]
    assert legs[1]["wait_minutes"] == 6.5
    assert res["options"][0]["arrive_at"][11:16] == "08:48"


def test_purple_shuttle_is_found_during_express_hours(http, no_keys):
    # 08:00 on a weekday is Express time by the clock, but this timetable has no Express left.
    shuttle = [("P", "WK", "Howard", [("40050", m), (HOWARD, m + 8)]) for m in (485, 500)]
    sync_timetable(http, [*shuttle, *red_south(495, 510)])
    legs = trip.plan_trip("40050", BELMONT, now=NOW, **L_ONLY)["options"][0]["legs"]
    assert [lg["line"] for lg in legs if lg["mode"] == "train"] == ["Purple", "Red"]
    # And an Express that runs outside those hours is used.
    sync_timetable(http, [*red_south(805), ("P", "WK", "Loop", [("40050", 800), (HOWARD, 808), (BELMONT, 820)])])
    res = trip.plan_trip("40050", BELMONT, depart_at="13:00", now=NOW, **L_ONLY)
    assert res["options"][0]["transfers"] == 0 and any("Purple Line Express" in n for n in res["notes"])


def test_a_sync_in_another_process_is_noticed(http):
    sync_timetable(http, red_south(480), end="20261206")
    assert not timetable.covers(NOW)
    stale = timetable._services
    sync_timetable(http, red_south(480))
    timetable._services = stale  # this process never saw the sync
    assert timetable.covers(NOW)


def test_alerts_that_start_before_the_trip_count(http, no_keys):
    later = {
        "AlertId": "1", "Headline": "Elevator at Fullerton out", "Impact": "Elevator Status", "SeverityScore": "10", "MajorAlert": "0", "TBD": "0",
        "EventStart": "2026-12-07T09:00:00", "EventEnd": "2026-12-07T23:00:00",
        "ImpactedService": {"Service": [{"ServiceType": "T", "ServiceId": FULLERTON}]},
    }
    payload = _empty_alerts()
    payload["CTAAlerts"]["Alert"] = [later]
    http.add("/alerts.aspx", payload)
    res = trip.plan_trip(HOWARD, FULLERTON, depart_at="10:00", include_metra=False, now=NOW)
    assert res["options"][0]["accessibility"]["all_accessible"] is False
    assert http.params("/alerts.aspx")[-1]["activeonly"] == "false"


def test_trains_missing_from_train_tracker_rank_last(http):
    express = ("P", "WK", "Loop", [(HOWARD, 483), (BELMONT, 493)])
    sync_timetable(http, [express, *red_south(485, 495)])
    http.add("/ttarrivals.aspx", lambda request: {"ctatt": {
        "tmst": "2026-12-07T08:00:00", "errCd": "0", "errNm": None,
        "eta": [eta("Red", "95th/Dan Ryan", 5, "30174")] if request.url.params.get("rt") == "Red" else [],
    }})
    res = trip.plan_trip(HOWARD, BELMONT, now=NOW, **L_ONLY)
    assert [o["legs"][0]["line"] for o in res["options"][:2]] == ["Red", "Purple"]
    assert res["options"][1]["legs"][0]["untracked"] and any("may not run" in n for n in res["notes"])


def test_arrive_by_leaves_late_for_metra_without_an_l_timetable(http, no_keys):
    http.add("/gtfs/schedule.zip", httpx.Response(200, content=schedule_zip()))
    res = trip.plan_trip("40590", "Aurora", arrive_by="2026-12-07T09:00", include_alerts=False, now=at(5, 0))
    opt = res["options"][0]
    metra_leg = opt["legs"][-1]
    assert metra_leg["mode"] == "metra" and metra_leg["wait_minutes"] <= 3.1
    assert sum(trip._leg_minutes(lg) for lg in opt["legs"]) == pytest.approx(opt["total_minutes"], abs=0.6)


def test_short_turn_headsigns_get_the_right_direction():
    blue, red = stations.lines.get("Blue"), stations.lines.get("Red")
    assert timetable._direction(blue, "Jefferson Park") == "O'Hare-bound"
    assert timetable._direction(blue, "UIC-Halsted") == "Forest Park-bound"
    assert timetable._direction(red, "Somewhere new") is None


def test_repeated_hour_when_clocks_go_back():
    second_pass = datetime(2026, 11, 1, 1, 30, tzinfo=timeutil.CHICAGO, fold=1)
    assert timeutil.parse_future("01:45", second_pass).isoformat() == "2026-11-01T01:45:00-06:00"
    assert timeutil.parse_future("01:15", second_pass).isoformat() == "2026-11-02T01:15:00-06:00"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("09:00", "2026-12-07T09:00"), ("07:30", "2026-12-08T07:30"), ("8am", "2026-12-08T08:00"), ("12am", "2026-12-08T00:00"),
        ("5:15 pm", "2026-12-07T17:15"), ("tomorrow 06:10", "2026-12-08T06:10"), ("fri 17:30", "2026-12-11T17:30"),
        ("mon 07:00", "2026-12-14T07:00"), ("+90m", "2026-12-07T09:30"), ("+2h", "2026-12-07T10:00"), ("2026-12-20T10:00", "2026-12-20T10:00"),
    ],
)
def test_parse_future(text, expected):
    assert timeutil.parse_future(text, NOW).isoformat()[:16] == expected


@pytest.mark.parametrize("text", ["9", "25:00", "13pm", "0am", "someday 09:00", "", "09:75"])
def test_parse_future_rejects(text):
    with pytest.raises(ValueError, match="Cannot read time"):
        timeutil.parse_future(text, NOW)


def test_trip_time_errors(no_keys):
    with pytest.raises(ValueError, match="not both"):
        trip.plan_trip(HOWARD, BELMONT, depart_at="09:00", arrive_by="10:00", now=NOW)
    for field in ("depart_at", "arrive_by"):
        with pytest.raises(ValueError, match=f"{field} .* is in the past"):
            trip.plan_trip(HOWARD, BELMONT, now=NOW, **{field: "2026-12-06T09:00"})


def test_random_trips_hold_together(no_keys):
    rng = random.Random(11)
    ids = sorted(stations.index().by_map_id)
    for _ in range(40):
        a, b = rng.sample(ids, 2)
        limit, prefer = rng.choice([2, 5, 10]), rng.choice(trip.PREFERENCES)
        when = NOW + timedelta(minutes=rng.randrange(60, 3000))
        for field in ("depart_at", "arrive_by"):
            res = trip.plan_trip(a, b, prefer=prefer, max_walk_minutes=limit, now=NOW, **{field: when.isoformat()}, **L_ONLY)
            assert res["options"], (a, b, res["notes"])
            for opt in res["options"]:
                assert sum(trip._leg_minutes(lg) for lg in opt["legs"]) == pytest.approx(opt["total_minutes"], abs=0.6)
                assert all(lg["minutes"] <= limit for lg in opt["legs"] if lg["mode"] == "walk")
                assert opt["legs"][0]["mode"] != "transfer" and opt["legs"][-1]["mode"] != "transfer"


# -- saved trips and init ---------------------------------------------------------------------


def write_config(text: str) -> None:
    config.config_path().write_text(text, encoding="utf-8")


def test_saved_trip_settings_overrides_and_reverse(http, no_keys, capsys):
    sync_timetable(http, red_south(*range(480, 560, 10)))
    write_config('[trips.commute]\nfrom = "40900"\nto = "41320"\narrive_by = "09:00"\nmetra = false\nprefer = "fewest-transfers"\n')
    res = trip.plan_trip("Commute", include_alerts=False, now=NOW)
    assert (res["trip"], res["prefer"], res["options"][0]["leave_at"][11:16]) == ("commute", "fewest-transfers", "08:38")
    assert "arrive_by" not in trip.plan_trip("commute", depart_at="now", include_alerts=False, now=NOW)
    back = trip.plan_trip("commute", reverse=True, include_alerts=False, now=NOW)
    assert back["origin"]["label"] == "Belmont" and "arrive_by" not in back

    assert cli.main(["places"]) == 0
    assert "commute" in capsys.readouterr().out
    _, listed = _call("saved_places", {})
    assert listed.structured_content["trips"]["commute"]["to"] == "41320"
    with pytest.raises(NotFound, match="Saved trips: commute"):
        trip.plan_trip("gym")


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ('from = "a"', "needs both"), ('from = "a"\nto = "b"\narrive_by = 9', "quote times"), ('from = "a"\nto = "b"\nvia = "c"', "unknown setting 'via'"),
        ('from = "a"\nto = "b"\narrive_by = "09:00"\ndepart_at = "08:00"', "not both"), ('from = "a"\nto = "b"\nmetra = "no"', "boolean"),
        ('from = "a"\nto = "b"\nmax_walk_minutes = 0', "positive number"), ('from = "a"\nto = "b"\nmax_walk_minutes = nan', "positive number"),
    ],
)
def test_bad_saved_trips(body, message):
    write_config(f"[trips.x]\n{body}\n")
    with pytest.raises(ConfigError, match=message):
        config.saved_trips()


def test_init_saves_and_keeps_existing_settings(capsys):
    write_config('# mine\n[places.home]\nstation = "41320"\n')
    assert cli.main(["init", "--home", "Howard", "--work", "41.8789,-87.6359", "--arrive-by", "09:00"]) == 0
    assert "Kept your existing 'home'" in capsys.readouterr().out
    text = config.config_path().read_text(encoding="utf-8")
    assert text.startswith('# mine\n[places.home]\nstation = "41320"\n')
    assert config.saved_places()["home"].station == "41320" and config.saved_places()["work"].lat == 41.8789
    assert config.saved_trips()["commute"].arrive_by == "09:00"
    assert config.config_path().stat().st_mode & 0o077 == 0

    assert cli.main(["init", "--home", "Howard", "--work", "Midway"]) == 0
    assert config.config_path().read_text(encoding="utf-8") == text


def test_init_prompts_retry_and_needs_input(capsys):
    answers = iter(["nowhere,really at all 4x", "Howard", "Midway", "9", "9am", "n"])
    result = onboard.run(ask=lambda _: next(answers))
    assert config.saved_trips()["commute"].arrive_by == "9am" and len(result["saved"]) == 3
    with pytest.raises(ValueError, match="in a terminal"):
        onboard.run()


# -- watch ------------------------------------------------------------------------------------


def test_watch_redraws_survives_errors_and_stops(http, monkeypatch, capsys):
    http.add("/ttarrivals.aspx", load("tt_arrivals_clark_lake.json"))
    waits: list[float] = []

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli.time, "sleep", sleep)
    assert cli.main(["arrivals", "Clark/Lake", "--watch", "--interval", "1"]) == 0
    assert waits == [cli.MIN_WATCH_S] * 2 and capsys.readouterr().out.count("refreshing every") == 2
    waits.clear()
    http.add("/ttarrivals.aspx", httpx.Response(503))
    net.clear_cache()
    assert cli.main(["arrivals", "Howard", "--watch"]) == 0
    assert "error:" in capsys.readouterr().out
    assert cli.main(["arrivals", "Howard", "--watch", "--json"]) == 2


def test_a_shared_l_name_is_never_swapped_for_a_metra_namesake(monkeypatch):
    metra_belmont = type("Stop", (), {"name": "Belmont", "lat": 41.79, "lon": -88.03})()
    monkeypatch.setattr(trip, "_try_metra_match", lambda *a, **k: metra_belmont)
    with pytest.raises(Ambiguous) as err:
        trip._resolve_endpoint("Belmont", include_metra=True, notes=[])
    assert "'L' stations" in str(err.value) and len(err.value.candidates) == 2
    assert trip._resolve_endpoint("Belmont Metra", include_metra=True, notes=[]).metra_stop is metra_belmont


@pytest.mark.parametrize("destination, boards", [("Howard", False), ("Wilson", False), ("Loop", True)])
def test_trains_that_end_before_the_stop_are_not_boarded(destination, boards):
    leg = {"line": "Purple", "line_code": "P", "dest_hint": "Inner Loop", "stations": ["Howard", "Wilson", "Belmont"], "station_ids": ["40900", "40540", "41320"]}
    arrival = {"line": "Purple", "direction": "Service toward Loop", "destination": destination}
    assert trip._matches_leg_arrival(arrival, leg) is boards


def test_init_arrive_by_alone_adds_commute_when_places_exist(capsys):
    write_config('[places.home]\nstation = "40900"\n[places.work]\nstation = "41320"\n')
    assert cli.main(["init", "--arrive-by", "09:00"]) == 0
    assert config.saved_trips()["commute"].arrive_by == "09:00"


def test_doctor_reports_saved_trips_and_flags_bad_trip_config(http, no_keys, capsys):
    http.add("/routes.aspx", {"CTARoutes": {"RouteInfo": []}})
    http.add("schedule.zip", httpx.Response(200, content=schedule_zip()))
    write_config('[places.home]\nstation = "40900"\n[trips.commute]\nfrom = "home"\nto = "41320"\n')
    assert cli.main(["doctor"]) == 0
    assert "1 saved place(s), 1 saved trip(s)" in capsys.readouterr().out
    write_config('[places.home]\nstation = "40900"\n[trips.bad]\nfrom = "home"\n')
    assert cli.main(["doctor"]) == 0
    assert "config: error:" in capsys.readouterr().out


def test_arriving_by_picks_later_utc_departure_across_dst_fallback(no_keys):
    # 2026-11-01 clocks fall back at 02:00 CDT -> 01:00 CST.
    # For service day 2026-10-31 (Saturday), service_start is 2026-10-31 05:00 UTC.
    # 25:45:00 = 06:45 UTC = 01:45 CDT (-05:00); 26:15:00 = 07:15 UTC = 01:15 CST (-06:00).
    # String comparison would wrongly think "01:45...-05:00" > "01:15...-06:00".
    p_howard, p_belmont = platform(HOWARD, "Red"), platform(BELMONT, "Red")
    timetable.write(
        {"d1": ("Red", "SA"), "d2": ("Red", "SA")},
        {
            "d1": [
                timetable.RailStop(1, HOWARD, p_howard, 25 * 3600 + 45 * 60, 25 * 3600 + 45 * 60, "95th/Dan Ryan"),
                timetable.RailStop(2, BELMONT, p_belmont, 26 * 3600, 26 * 3600, "95th/Dan Ryan"),
            ],
            "d2": [
                timetable.RailStop(1, HOWARD, p_howard, 26 * 3600 + 15 * 60, 26 * 3600 + 15 * 60, "95th/Dan Ryan"),
                timetable.RailStop(2, BELMONT, p_belmont, 26 * 3600 + 30 * 60, 26 * 3600 + 30 * 60, "95th/Dan Ryan"),
            ],
        },
        [{"service_id": "SA", "monday": "0", "tuesday": "0", "wednesday": "0", "thursday": "0", "friday": "0", "saturday": "1", "sunday": "0", "start_date": "20261001", "end_date": "20261130"}],
        [],
    )
    now = datetime(2026, 11, 1, 0, 30, tzinfo=timeutil.CHICAGO)
    res = trip.plan_trip(HOWARD, BELMONT, arrive_by="2026-11-01T01:40:00-06:00", include_metra=False, include_alerts=False, now=now)
    assert res["options"]
    assert res["options"][0]["legs"][0]["board_at"] == "2026-11-01T01:15:00-06:00"
