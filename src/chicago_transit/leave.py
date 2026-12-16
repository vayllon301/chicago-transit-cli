"""Answer "when should I leave right now?" for CTA 'L' trains, CTA buses, and Metra.

Combines live arrivals/predictions (or Metra timetable), walking time (given or estimated from an
origin), platform/curb buffer, ghost-train and cancelation filtering, backup headways, and active
service alerts into one structured recommendation per line/direction.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from chicago_transit import (
    alerts,
    bus,
    config,
    geo,
    gtfs,
    lines,
    metra,
    places,
    stations,
    timeutil,
    train,
)
from chicago_transit.errors import ChicagoTransitError, NotFound

DEFAULT_TRAIN_BUFFER_MIN = 2.0
DEFAULT_BUS_BUFFER_MIN = 1.0
DEFAULT_METRA_BUFFER_MIN = 3.0
DEFAULT_METRA_WINDOW_MIN = 240
DEFAULT_BUS_ORIGIN_RADIUS_M = 600.0
DEFAULT_WALK_SPEED_MPS = 1.33  # ~3.0 mph / ~80 m/min
WALK_DETOUR_FACTOR = 1.25  # Chicago street grid & crosswalk factor over straight-line distance
LEAVE_NOW_WINDOW_S = 60  # 1 minute

MAX_WALK_MINUTES = 180.0
MAX_BUFFER_MINUTES = 60.0
MIN_WALK_SPEED_MPS = 0.1
MAX_WALK_SPEED_MPS = 5.0

STALE_FEED_WARN_S = 60.0
STALE_FEED_CONFIDENCE_S = 120.0
_MAX_FEED_FUTURE_S = 120.0  # clock-skew allowance when disambiguating fall-back observation timestamps

# Width is 50 min (< 60 min), so at most one fold of a repeated fall-back DST hour can match.
_AMBIGUOUS_ARRIVAL_MIN_S = -5 * 60
_AMBIGUOUS_ARRIVAL_MAX_S = 45 * 60

_COMPASS: dict[str, tuple[str, str]] = {
    key: (code, word)
    for code, word, keys in (
        ("N", "northbound", ("n", "nb", "north", "northbound")),
        ("S", "southbound", ("s", "sb", "south", "southbound")),
        ("E", "eastbound", ("e", "eb", "east", "eastbound")),
        ("W", "westbound", ("w", "wb", "west", "westbound")),
    )
    for key in keys
}

_TO_FILLERS = frozenset({"to", "toward", "bound", "line", "train", "bus", "service", "the"})
_TO_SYNONYMS = {"pk": "park"}
_INNER_WORDS = frozenset({"inner", "clockwise", "cw"})
_OUTER_WORDS = frozenset({"outer", "counterclockwise", "ccw"})
_TRACK_WORDS = _INNER_WORDS | _OUTER_WORDS | frozenset({"loop"})


# -- numeric, text & timestamp helpers --------------------------------------------------------


def validate_number(
    value: Any,
    name: str,
    *,
    min_value: float = 0.0,
    max_value: float | None = None,
    allow_min: bool = True,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number.")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{name} must be a finite number.")
    if (allow_min and num < min_value) or (not allow_min and num <= min_value):
        if min_value == 0.0:
            raise ValueError(f"{name} cannot be negative." if allow_min else f"{name} must be positive.")
        raise ValueError(f"{name} must be at least {min_value:g}.")
    if max_value is not None and num > max_value:
        raise ValueError(f"{name} must be at most {max_value:g}.")
    return num


def _ceil_seconds(seconds: float, name: str = "duration") -> int:
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError(f"{name} must be a finite non-negative duration.")
    return math.ceil(round(seconds, 6))


def _ceil_tenth(minutes: float) -> float:
    return math.ceil(round(minutes * 10.0, 6)) / 10.0


def _floor_tenth(minutes: float) -> float:
    return math.floor(round(minutes * 10.0, 6)) / 10.0


def _estimate_walk_seconds(distance_m: float, speed_mps: float) -> int:
    return 0 if distance_m <= 0 else _ceil_seconds((distance_m * WALK_DETOUR_FACTOR) / speed_mps, "walk duration")


def _fmt_min(value: float | None) -> str:
    if value is None:
        return "?"
    return f"{int(round(value))} min" if abs(value - round(value)) < 0.05 else f"{value:.1f} min"


def _to_tokens(text: str | None, *, strip_fillers: bool = True) -> list[str]:
    if not text:
        return []
    norm = unicodedata.normalize("NFKD", text)
    norm = "".join(ch for ch in norm if not unicodedata.combining(ch)).lower().replace("'", "").replace("\u2019", "")
    mapped = [_TO_SYNONYMS.get(t, t) for t in re.split(r"[^a-z0-9]+", norm) if t]
    if not strip_fillers:
        return mapped
    return [t for t in mapped if t not in _TO_FILLERS] or mapped


def _tokens_match(query_tokens: list[str], target_tokens: set[str]) -> bool:
    if not query_tokens or not target_tokens:
        return False
    return all(
        q in target_tokens or (len(q) >= 3 and any(t.startswith(q) for t in target_tokens))
        for q in query_tokens
    )


def _matches_to(dep: dict[str, Any], to_query: str, mode: str, idx: stations.StationIndex) -> bool:
    raw_tokens = _to_tokens(to_query, strip_fillers=False)
    if not raw_tokens:
        return False
    if len(raw_tokens) == 1 and raw_tokens[0] in _COMPASS:
        code, word = _COMPASS[raw_tokens[0]]
        if mode == "bus":
            return (dep.get("direction") or "").strip().lower().startswith(word)
        stop = idx.by_stop_id.get(str(dep.get("stop_id") or ""))
        return stop is not None and stop.direction.upper() == code

    dest_tokens = set(_to_tokens(dep.get("destination"), strip_fillers=True))
    if mode == "train":
        raw_set = set(raw_tokens)
        wants_inner, wants_outer = bool(raw_set & _INNER_WORDS), bool(raw_set & _OUTER_WORDS)
        if wants_inner or wants_outer:
            if wants_inner and wants_outer:
                return False
            if (dep.get("track") or "").lower() != ("inner loop" if wants_inner else "outer loop"):
                return False
            rest = [t for t in raw_tokens if t not in _TRACK_WORDS and t not in _TO_FILLERS]
            return not rest or _tokens_match(rest, dest_tokens)
        # Named terminus/destination matches only the advertised destination so short-turns never
        # match a farther terminus, and rows without a destination abstain.
        return bool(dest_tokens) and _tokens_match(_to_tokens(to_query, strip_fillers=True), dest_tokens)

    query_tokens = _to_tokens(to_query, strip_fillers=True)
    return _tokens_match(query_tokens, dest_tokens) or _tokens_match(
        query_tokens, set(_to_tokens(dep.get("direction"), strip_fillers=True))
    )


def _same_destination(candidate: dict[str, Any], recommended: dict[str, Any]) -> bool:
    """True only when both departures advertise the same non-empty destination."""
    cand_tokens = _to_tokens(candidate.get("destination"), strip_fillers=True)
    return bool(cand_tokens) and cand_tokens == _to_tokens(recommended.get("destination"), strip_fillers=True)


def _parse_local_wall(value: str | None) -> tuple[datetime, datetime] | None:
    """Return (fold0_chicago, fold1_chicago) for a CTA/ISO local wall time, or None if invalid/nonexistent."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        dt = timeutil.parse_cta(value)
    if dt is None:
        return None
    if dt.tzinfo is None:
        wall = dt
    elif dt.utcoffset() in (timedelta(hours=-6), timedelta(hours=-5)):
        wall = dt.replace(tzinfo=None)
    else:
        exact = dt.astimezone(timeutil.CHICAGO)
        return exact, exact
    c0 = wall.replace(tzinfo=timeutil.CHICAGO, fold=0)
    c1 = wall.replace(tzinfo=timeutil.CHICAGO, fold=1)
    if c0.astimezone(timezone.utc).astimezone(timeutil.CHICAGO).replace(tzinfo=None) != wall:
        return None
    return c0, c1


def _resolve_feed_time(value: str | None, ref_dt: datetime) -> datetime | None:
    """Resolve an observation timestamp against ref_dt, rejecting bogus future times beyond _MAX_FEED_FUTURE_S."""
    pair = _parse_local_wall(value)
    if pair is None:
        return None
    c0, c1 = pair
    candidates = (c0,) if c0.utcoffset() == c1.utcoffset() else (c0, c1)
    ref_utc = ref_dt.astimezone(timezone.utc)
    valid = [c for c in candidates if (c.astimezone(timezone.utc) - ref_utc).total_seconds() <= _MAX_FEED_FUTURE_S]
    return min(valid, key=lambda c: abs((c.astimezone(timezone.utc) - ref_utc).total_seconds())) if valid else None


def _resolve_arrival_time(value: str | None, anchor_dt: datetime) -> tuple[datetime | None, bool]:
    """Resolve a CTA arrival timestamp across DST fall-back hours within [-5 min, +45 min] of anchor_dt."""
    pair = _parse_local_wall(value)
    if pair is None:
        return None, False
    c0, c1 = pair
    if c0.utcoffset() == c1.utcoffset():
        return c0, False
    anchor_utc = anchor_dt.astimezone(timezone.utc)
    matches = [
        c for c in (c0, c1)
        if _AMBIGUOUS_ARRIVAL_MIN_S <= (c.astimezone(timezone.utc) - anchor_utc).total_seconds() <= _AMBIGUOUS_ARRIVAL_MAX_S
    ]
    return (matches[0], False) if len(matches) == 1 else (None, True)


# -- departure evaluation & grouping ----------------------------------------------------------


def _classify_timing(
    dep_dt: datetime | None,
    ref_dt: datetime,
    walk_s: int,
    buffer_s: int,
    excluded_reason: str | None,
) -> tuple[float | None, str | None, float | None, float | None, str]:
    """Compute (in_min, leave_at, leave_in_min, margin_min, status) for any transit mode."""
    if dep_dt is None:
        return None, None, None, None, ("excluded" if excluded_reason else "unknown")

    ref_utc = ref_dt.astimezone(timezone.utc)
    dep_utc = dep_dt.astimezone(timezone.utc)
    eta_s = (dep_utc - ref_utc).total_seconds()
    in_min = _floor_tenth(eta_s / 60.0) if eta_s >= 0 else -_ceil_tenth(-eta_s / 60.0)
    if excluded_reason is not None:
        return in_min, None, None, None, "excluded"

    lead_s = walk_s + buffer_s
    margin_now_s = eta_s - walk_s
    leave_in_s = eta_s - lead_s
    if margin_now_s < 0:
        return in_min, None, None, -_ceil_tenth(-margin_now_s / 60.0), "missed"
    if leave_in_s < 0:
        return in_min, timeutil.iso(ref_dt), 0.0, _floor_tenth(margin_now_s / 60.0), "tight"
    leave_at = timeutil.iso((dep_utc - timedelta(seconds=lead_s)).astimezone(timeutil.CHICAGO))
    status = "leave_now" if leave_in_s <= LEAVE_NOW_WINDOW_S else "wait"
    return in_min, leave_at, _floor_tenth(leave_in_s / 60.0), _floor_tenth(buffer_s / 60.0), status


def _evaluate_departure(
    dep: dict[str, Any],
    ref_dt: datetime,
    feed_dt: datetime | None,
    walk_s: int,
    buffer_s: int,
    mode: str,
) -> dict[str, Any]:
    ref_utc = ref_dt.astimezone(timezone.utc)
    row_pred_dt = _resolve_feed_time(dep.get("predicted_at"), ref_dt)
    dst_anchor = row_pred_dt or (feed_dt if mode == "train" else None) or ref_dt

    arrival_dt: datetime | None = None
    ambiguous_dst = False
    if dep.get("arrival"):
        arrival_dt, ambiguous_dst = _resolve_arrival_time(dep.get("arrival"), dst_anchor)
    elif dep.get("minutes") is not None and row_pred_dt is not None:
        # Countdown-only rows require their own valid observation timestamp; clamp tolerated future skew.
        anchor_utc = min(row_pred_dt.astimezone(timezone.utc), ref_utc)
        arrival_dt = (anchor_utc + timedelta(minutes=float(dep["minutes"]))).astimezone(timeutil.CHICAGO)

    if arrival_dt is not None and mode == "bus" and str(dep.get("countdown") or "").strip().upper() == "DUE":
        if arrival_dt.astimezone(timezone.utc) > ref_utc:
            arrival_dt = ref_utc.astimezone(timeutil.CHICAGO)

    if mode == "train":
        excluded = "schedule_fault" if dep.get("schedule_fault") else None
    else:
        excluded = "canceled" if dep.get("canceled") else ("drop_off_only" if dep.get("drop_off_only") else None)

    in_min, leave_at, leave_in, margin, status = _classify_timing(arrival_dt, ref_dt, walk_s, buffer_s, excluded)
    timing = {
        "arrival": timeutil.iso(arrival_dt) if arrival_dt is not None else dep.get("arrival"),
        "arrives_in_minutes": in_min,
        "leave_at": leave_at,
        "leave_in_minutes": leave_in,
        "margin_minutes": margin,
        "status": status,
    }
    if mode == "train":
        out: dict[str, Any] = {
            "line": dep.get("line"),
            "run": dep.get("run"),
            "destination": dep.get("destination"),
            "direction": dep.get("direction"),
            "platform": dep.get("platform"),
            **({"track": dep["track"]} if dep.get("track") else {}),
            **timing,
            "due": bool(dep.get("due")),
            "live": bool(dep.get("live", True)),
            "delayed": bool(dep.get("delayed")),
            "schedule_fault": bool(dep.get("schedule_fault")),
        }
    else:
        out = {
            "route": dep.get("route"),
            "vehicle": dep.get("vehicle"),
            "destination": dep.get("destination"),
            "direction": dep.get("direction"),
            "stop": dep.get("stop"),
            "stop_id": dep.get("stop_id"),
            "kind": dep.get("kind"),
            **timing,
            "live": True,
            "delayed": bool(dep.get("delayed")),
            **({"load": dep["load"]} if dep.get("load") else {}),
            **({"canceled": True} if dep.get("canceled") else {}),
            **({"drop_off_only": True} if dep.get("drop_off_only") else {}),
        }
    if excluded:
        out["excluded_reason"] = excluded
    out["_arrival_utc"] = arrival_dt.astimezone(timezone.utc) if arrival_dt is not None else None
    out["_predicted_at_utc"] = row_pred_dt.astimezone(timezone.utc) if row_pred_dt is not None else None
    out["_ambiguous_dst"] = ambiguous_dst
    return out


def _evaluate_metra_departure(
    dep: dict[str, Any],
    ref_dt: datetime,
    walk_s: int,
    buffer_s: int,
) -> dict[str, Any]:
    excluded = "canceled" if dep.get("canceled") else ("skipped" if dep.get("skipped") else None)
    dep_iso = dep.get("expected") or dep.get("scheduled")
    dep_dt: datetime | None = None
    if dep_iso:
        try:
            parsed = datetime.fromisoformat(dep_iso)
            dep_dt = parsed.astimezone(timeutil.CHICAGO) if parsed.tzinfo else parsed.replace(tzinfo=timeutil.CHICAGO)
        except ValueError:
            dep_dt = None

    in_min, leave_at, leave_in, margin, status = _classify_timing(dep_dt, ref_dt, walk_s, buffer_s, excluded)
    delay_min = dep.get("delay_minutes")
    out: dict[str, Any] = {
        "train": dep.get("train"),
        "trip_id": dep.get("trip_id"),
        "line": dep.get("line"),
        "line_name": dep.get("line_name"),
        "destination": dep.get("destination"),
        "direction": dep.get("direction"),
        "scheduled": dep.get("scheduled"),
        "departure": timeutil.iso(dep_dt) if dep_dt is not None else dep_iso,
        "departs_in_minutes": in_min,
        "leave_at": leave_at,
        "leave_in_minutes": leave_in,
        "margin_minutes": margin,
        "status": status,
        "live": bool(dep.get("live")),
        "delayed": bool(delay_min is not None and delay_min > 0),
        "delay_minutes": delay_min,
        "metra_status": dep.get("status"),
        **({"canceled": True} if dep.get("canceled") else {}),
        **({"skipped": True} if dep.get("skipped") else {}),
        **({"flag_stop": True} if dep.get("flag_stop") else {}),
    }
    if excluded:
        out["excluded_reason"] = excluded
    out["_arrival_utc"] = dep_dt.astimezone(timezone.utc) if dep_dt is not None else None
    out["_predicted_at_utc"] = None
    out["_ambiguous_dst"] = False
    return out


def _strip_internal(dep: dict[str, Any] | None) -> dict[str, Any] | None:
    return None if dep is None else {k: v for k, v in dep.items() if not k.startswith("_")}


def _dep_id(dep: dict[str, Any], mode: str) -> str | None:
    raw = (dep.get("trip_id") or dep.get("train")) if mode == "metra" else dep.get("run" if mode == "train" else "vehicle")
    text = str(raw).strip() if raw is not None else ""
    return text or None


def _dep_time_iso(dep: dict[str, Any], mode: str) -> str | None:
    return dep.get("departure") if mode == "metra" else dep.get("arrival")


def _pick_candidate(candidates: list[dict[str, Any]], mode: str) -> dict[str, Any] | None:
    if not candidates:
        return None
    # Metra trains don't report live until they start running; never skip an earlier scheduled run.
    if mode == "metra":
        return candidates[0]
    return next((d for d in candidates if d["live"]), candidates[0])


def _dedupe_departures(ordered: list[dict[str, Any]], mode: str) -> list[dict[str, Any]]:
    seen: set[tuple[Any, ...]] = set()
    unique: list[dict[str, Any]] = []
    for d in ordered:
        key = (
            _dep_id(d, mode),
            d.get("line") if mode in ("train", "metra") else d.get("route"),
            d.get("destination"),
            d.get("direction"),
            d.get("platform") if mode == "train" else (d.get("stop_id") if mode == "bus" else None),
            _dep_time_iso(d, mode),
            d.get("status"),
            d.get("live"),
            d.get("delayed"),
            d.get("excluded_reason"),
        )
        if key not in seen:
            seen.add(key)
            unique.append(d)
    return unique


def _dep_target_desc(dep: dict[str, Any], mode: str) -> str:
    dest = dep.get("destination") or dep.get("direction") or ""
    if mode == "metra":
        train_no = f"#{dep['train']}" if dep.get("train") else ""
        return " ".join(b for b in (dep.get("line") or "", train_no, dest, "train") if b)
    if mode == "train":
        return f"{dest} train".strip()
    prefix = f"#{dep['route']} " if dep.get("route") else ""
    return f"{prefix}{dest} bus".strip()


def _format_advice(
    action: str,
    rec: dict[str, Any] | None,
    tight_option: dict[str, Any] | None,
    wait_if_missed: float | None,
    evaluated: list[dict[str, Any]],
    mode: str,
    *,
    live_feed: bool = True,
) -> str:
    noun = "bus" if mode == "bus" else "train"
    if action == "none" or rec is None:
        counts = [(sum(1 for d in evaluated if d["status"] == st), lbl) for st, lbl in (
            ("missed", "already missed"), ("excluded", "excluded"), ("unknown", "with unknown arrival time"),
        )]
        bits = [f"{n} {lbl}" for n, lbl in counts if n]
        detail = f" ({', '.join(bits)})" if bits else ""
        verb = "scheduled" if mode == "metra" and not live_feed else "predicted"
        return f"No catchable {noun}s {verb} right now{detail}."

    desc = _dep_target_desc(rec, mode)
    tags: list[str] = []
    if mode == "metra":
        if not live_feed:
            tags.append("timetable")
        elif not rec["live"]:
            tags.append("scheduled, not yet reporting")
        if rec.get("delay_minutes"):
            dm = rec["delay_minutes"]
            tags.append(f"{dm} min late" if dm > 0 else f"{-dm} min early")
        if rec.get("flag_stop"):
            tags.append("flag stop")
    else:
        if not rec["live"]:
            tags.append("scheduled, not tracked yet")
        if rec["delayed"]:
            tags.append("delayed")
    tag_text = f" [{', '.join(tags)}]" if tags else ""
    rec_clock = timeutil.clock(_dep_time_iso(rec, mode), "?")

    if action == "wait":
        head = f"Leave in {_fmt_min(rec['leave_in_minutes'])} ({timeutil.clock(rec['leave_at'], '?')}) for the {rec_clock} {desc}{tag_text}"
    elif action == "leave_now":
        head = f"Leave now (by {timeutil.clock(rec['leave_at'], '?')}) for the {rec_clock} {desc}{tag_text}"
    else:
        head = f"Rush now for the {rec_clock} {desc} ({_fmt_min(rec['margin_minutes'])} margin){tag_text}"

    extras = []
    if tight_option is not None:
        extras.append(
            f"or rush now for {timeutil.clock(_dep_time_iso(tight_option, mode), '?')} ({_fmt_min(tight_option['margin_minutes'])} margin)"
        )
    if wait_if_missed is not None:
        extras.append(f"next after: +{_fmt_min(wait_if_missed)}")
    elif action == "rush":
        verb = "in window" if mode == "metra" else "predicted"
        extras.append(f"no later matching {noun} {verb}")
    return f"{head} — {'; '.join(extras)}." if extras else f"{head}."


def _group_notes(
    ordered: list[dict[str, Any]],
    rec: dict[str, Any] | None,
    *,
    mode: str,
    live_feed: bool,
    any_dest_matches: bool,
    skipped_earlier_scheduled: bool,
    obs_unknown: bool,
    rec_age_s: float | None,
    ttim_affected: bool,
    walk_min_display: float,
) -> list[str]:
    notes: list[str] = []
    if skipped_earlier_scheduled:
        notes.append("Passed over earlier timetable-only train(s) (live=false) in favor of the next tracked train.")
    if rec is not None and not rec["live"]:
        if mode == "metra":
            notes.append(
                f"Recommended train is from Metra's timetable (live=false); set {config.METRA_KEY_ENV} for live delays and cancellations."
                if not live_feed
                else "No live trip update yet for this Metra train (Metra reports trains once they begin running; unupdated runs are on schedule)."
            )
        else:
            notes.append("Recommended train is from the timetable (not yet tracked by CTA); re-check before leaving.")
    if rec is not None and rec["delayed"]:
        if mode == "metra" and rec.get("delay_minutes"):
            notes.append(f"Recommended train is running {rec['delay_minutes']} min late; departure time may slip further.")
        else:
            notes.append("Recommended departure is flagged delayed; its arrival time may slip.")
    if mode == "metra" and rec is not None and rec.get("flag_stop"):
        notes.append("Recommended train is a flag stop here: signal the engineer / notify the conductor.")
    if obs_unknown:
        notes.append("Recommended departure has no valid observation timestamp; freshness cannot be verified.")
    if rec_age_s is not None and rec_age_s > STALE_FEED_WARN_S:
        notes.append(f"Recommended departure's prediction is {round(rec_age_s / 60.0, 1):g} min old; arrival time may be stale.")
    if ttim_affected:
        notes.append("An active alert marks Train Tracker predictions as less reliable here.")
    if rec is not None and not any_dest_matches:
        other_dests = sorted({
            str(d["destination"]) for d in ordered
            if d["status"] in {"tight", "leave_now", "wait"} and d.get("destination") and not _same_destination(d, rec)
        })
        if other_dests:
            notes.append(f"Other destination(s) in this direction: {', '.join(other_dests)} (pass `to` to target one).")
    if any(d.get("_ambiguous_dst") for d in ordered):
        notes.append("Skipped departure(s) with an ambiguous DST arrival timestamp.")
    excluded_counts: dict[str, int] = defaultdict(int)
    for d in ordered:
        if d["status"] == "excluded" and d.get("excluded_reason"):
            excluded_counts[d["excluded_reason"]] += 1
    noun = "bus(es)" if mode == "bus" else "train(s)"
    for reason, count in sorted(excluded_counts.items()):
        notes.append(f"Excluded {count} {reason.replace('_', ' ')} {noun}.")
    if rec is None and any(d["status"] == "missed" for d in ordered):
        if mode == "metra":
            notes.append("All departures in the search window leave before you can reach the station.")
        elif walk_min_display >= 10:
            notes.append(
                f"All predicted departures arrive before your {_fmt_min(walk_min_display)} walk "
                "(CTA typically predicts 15-30 min ahead); check back closer to departure."
            )
        else:
            notes.append("All predicted departures arrive before you can reach the stop; check back shortly.")
    return notes


def _build_group(
    meta: dict[str, Any],
    evaluated: list[dict[str, Any]],
    *,
    ref_dt: datetime,
    feed_dt: datetime | None,
    ttim_affected: bool,
    feed_stale: bool,
    walk_min_display: float,
    lead_min_display: float,
    mode: str,
    include_timing: bool = False,
    live_feed: bool = True,
    any_dest_matches: bool = False,
) -> dict[str, Any]:
    far_future = datetime.max.replace(tzinfo=timezone.utc)
    ordered = _dedupe_departures(
        sorted(evaluated, key=lambda d: (d["_arrival_utc"] or far_future, int(not d["live"]), int(d["delayed"]))),
        mode,
    )
    comfortable = [d for d in ordered if d["status"] in {"leave_now", "wait"}]
    tight = [d for d in ordered if d["status"] == "tight"]

    def dest_compat(cand: dict[str, Any], rec: dict[str, Any]) -> bool:
        return any_dest_matches or _same_destination(cand, rec)

    recommended = _pick_candidate(comfortable, mode) if comfortable else _pick_candidate(tight, mode)
    skipped_earlier_scheduled = bool(
        mode != "metra"
        and comfortable
        and recommended is not None
        and recommended["live"]
        and any(
            not d["live"]
            and _same_destination(d, recommended)
            and (d["_arrival_utc"] or far_future) < (recommended["_arrival_utc"] or far_future)
            for d in comfortable
        )
    )

    tight_option: dict[str, Any] | None = None
    if recommended is not None and recommended["status"] in {"leave_now", "wait"} and recommended["_arrival_utc"] is not None:
        earlier_tight = [
            d for d in tight
            if d["_arrival_utc"] is not None
            and d["_arrival_utc"] < recommended["_arrival_utc"]
            and dest_compat(d, recommended)
        ]
        tight_option = _pick_candidate(earlier_tight, mode)

    backup: dict[str, Any] | None = None
    wait_if_missed: float | None = None
    if recommended is not None and recommended["_arrival_utc"] is not None:
        rec_idx = ordered.index(recommended)
        rec_id = _dep_id(recommended, mode)
        later = [
            d for d in ordered[rec_idx + 1 :]
            if d["status"] in {"tight", "leave_now", "wait"}
            and d["_arrival_utc"] is not None
            and d["_arrival_utc"] > recommended["_arrival_utc"]
            and dest_compat(d, recommended)
            and (rec_id is None or _dep_id(d, mode) != rec_id)
        ]
        backup = _pick_candidate(later, mode)
        if backup is not None:
            wait_if_missed = round((backup["_arrival_utc"] - recommended["_arrival_utc"]).total_seconds() / 60.0, 1)

    rec_obs_utc: datetime | None = None
    if recommended is not None:
        rec_obs_utc = recommended.get("_predicted_at_utc")
        if rec_obs_utc is None and mode in ("train", "metra") and feed_dt is not None:
            rec_obs_utc = feed_dt.astimezone(timezone.utc)
    rec_age_s = (ref_dt.astimezone(timezone.utc) - rec_obs_utc).total_seconds() if rec_obs_utc is not None else None
    obs_unknown = recommended is not None and mode != "metra" and rec_obs_utc is None
    rec_stale_conf = rec_age_s is not None and rec_age_s > STALE_FEED_CONFIDENCE_S

    if recommended is None:
        action, confidence = "none", None
    else:
        action = "rush" if recommended["status"] == "tight" else recommended["status"]
        if mode == "metra":
            confidence = "low" if (recommended["delayed"] or not live_feed) else (
                "medium" if (not recommended["live"] or feed_stale or rec_stale_conf) else "high"
            )
        else:
            confidence = "low" if (not recommended["live"] or recommended["delayed"]) else (
                "medium" if (ttim_affected or feed_stale or rec_stale_conf or obs_unknown) else "high"
            )

    notes = _group_notes(
        ordered, recommended, mode=mode, live_feed=live_feed, any_dest_matches=any_dest_matches,
        skipped_earlier_scheduled=skipped_earlier_scheduled, obs_unknown=obs_unknown,
        rec_age_s=rec_age_s, ttim_affected=ttim_affected, walk_min_display=walk_min_display,
    )
    return {
        **meta,
        "action": action,
        "confidence": confidence,
        "advice": _format_advice(action, recommended, tight_option, wait_if_missed, ordered, mode, live_feed=live_feed),
        **({"walk_minutes": walk_min_display, "lead_minutes": lead_min_display} if include_timing else {}),
        "recommended": _strip_internal(recommended),
        "tight_option": _strip_internal(tight_option),
        "backup": _strip_internal(backup),
        "wait_if_missed_minutes": wait_if_missed,
        "departures": [_strip_internal(d) for d in ordered],
        "notes": notes,
    }


# -- alerts & walk resolution -----------------------------------------------------------------


def _compact_alert(raw_alert: dict[str, Any], scope: str) -> dict[str, Any]:
    norm = alerts.normalize(raw_alert, detail=False)
    return {
        "id": norm["id"],
        "scope": scope,
        "headline": norm["headline"],
        "impact": norm["impact"],
        "severity": norm["severity"],
        "major": norm["major"],
        "train_tracker_affected": norm["train_tracker_affected"],
        "elevator": alerts.is_elevator(raw_alert),
        "lines": norm["lines"],
        "bus_routes": norm["bus_routes"],
        "start": norm["start"],
    }


def _fetch_cta_alerts(notes: list[str]) -> list[dict[str, Any]] | None:
    try:
        return alerts.fetch_raw(active_only=True)
    except ChicagoTransitError as exc:
        notes.append(f"Alerts unavailable: {exc}")
        return None


def _train_alerts(station: stations.Station, wanted_line: lines.Line | None, notes: list[str]) -> list[dict[str, Any]]:
    raw = _fetch_cta_alerts(notes)
    if raw is None:
        return []
    relevant_ids = set(wanted_line.alert_ids) if wanted_line else {aid for c in station.lines for aid in lines.get(c).alert_ids}
    picked: list[dict[str, Any]] = []
    for alert in raw:
        line_ids = {sid for kind, sid in alerts.services(alert) if kind == "R"}
        scope = alerts.station_scope(alert, station)
        if scope == "station":
            if wanted_line is not None and line_ids and not (line_ids & relevant_ids):
                continue
            picked.append(_compact_alert(alert, "station"))
        elif scope != "other_station" and (line_ids & relevant_ids):
            picked.append(_compact_alert(alert, "line"))
    picked.sort(key=lambda a: (0 if a["scope"] == "station" else 1, -int(a["major"]), -(a["severity"] or 0), a["start"] or ""))
    return [{k: v for k, v in a.items() if k != "start"} for a in picked]


def _bus_alerts(route_ids: set[str], notes: list[str]) -> list[dict[str, Any]]:
    if not route_ids:
        return []
    raw = _fetch_cta_alerts(notes)
    if raw is None:
        return []
    lowered = {r.lower() for r in route_ids}
    picked = [
        _compact_alert(alert, "bus_route")
        for alert in raw
        if any(kind == "B" and sid.lower() in lowered for kind, sid in alerts.services(alert))
    ]
    picked.sort(key=lambda a: (-int(a["major"]), -(a["severity"] or 0), a["start"] or ""))
    return [{k: v for k, v in a.items() if k != "start"} for a in picked]


def _metra_alerts(route: str | None, stop_id: str, notes: list[str]) -> list[dict[str, Any]]:
    if not config.metra_key():
        return []
    try:
        res = metra.alerts(line=route, station=stop_id, include_upcoming=False)
    except ChicagoTransitError as exc:
        notes.append(f"Metra alerts unavailable: {exc}")
        return []
    return [
        {
            "id": a.get("id"),
            "scope": "station" if a.get("stations") else ("line" if a.get("lines") else "system"),
            "headline": a.get("headline"),
            "impact": a.get("effect") or "NOTICE",
            "lines": a.get("lines") or [],
            "stations": a.get("stations") or [],
        }
        for a in res.get("alerts") or []
    ]


def _line_affected_by_ttim(group_line: str | None, matched_alerts: list[dict[str, Any]]) -> bool:
    for alert in matched_alerts:
        if not alert.get("train_tracker_affected"):
            continue
        alert_lines = alert.get("lines") or []
        if alert["scope"] == "station" and not alert_lines:
            return True
        if group_line and (group_line in alert_lines or (group_line == "Purple" and "Purple Express" in alert_lines)):
            return True
    return False


@dataclass
class _LeaveCtx:
    origin_coords: tuple[float, float, str] | None
    origin_saved: config.SavedPlace | None
    walk_given: float | None
    buf: float
    buffer_s: int
    speed: float
    include_alerts: bool
    now: datetime | None
    notes: list[str]


def _locate_saved_origin(saved: config.SavedPlace | None, ctx: _LeaveCtx) -> tuple[float, float, str] | None:
    if ctx.origin_coords is not None or ctx.walk_given is not None or saved is None:
        return ctx.origin_coords
    if saved.lat is None and saved.address is None:
        return None
    try:
        loc = places.resolve_location(saved.name)
        return loc.lat, loc.lon, loc.label
    except ChicagoTransitError as exc:
        ctx.notes.append(f"Could not locate saved place {saved.name!r} for walk estimate ({exc}).")
        return None


def _resolve_walk_to_point(
    target_lat: float,
    target_lon: float,
    origin_coords: tuple[float, float, str] | None,
    ctx: _LeaveCtx,
    *,
    noun: str = "platform",
) -> tuple[int, float, float, dict[str, Any]]:
    raw_dist = geo.distance_m(origin_coords[0], origin_coords[1], target_lat, target_lon) if origin_coords else 0.0
    distance_m = round(raw_dist) if origin_coords is not None else None
    if ctx.walk_given is not None:
        walk_s = _ceil_seconds(ctx.walk_given * 60.0, "walk_minutes")
        walk_min, lead_min = round(ctx.walk_given, 4), round(ctx.walk_given + ctx.buf, 4)
        walk_info: dict[str, Any] = {
            "minutes": walk_min, "source": "given",
            **({"distance_m": distance_m} if distance_m is not None else {}),
        }
    elif origin_coords is not None:
        walk_s = _estimate_walk_seconds(raw_dist, ctx.speed)
        walk_min, lead_min = _ceil_tenth(walk_s / 60.0), _ceil_tenth((walk_s + ctx.buffer_s) / 60.0)
        walk_info = {"minutes": walk_min, "source": "estimated", "distance_m": distance_m, "speed_mps": ctx.speed}
        ctx.notes.append(
            f"Walk time is estimated from straight-line distance ({distance_m} m x {WALK_DETOUR_FACTOR} grid factor at {ctx.speed:g} m/s)."
        )
    else:
        walk_s, walk_min, lead_min = 0, 0.0, round(ctx.buf, 2)
        walk_info = {"minutes": 0.0, "source": "default"}
        ctx.notes.append(
            f"No walk time or origin given; assuming 0 min walk (pass walk_minutes or origin for door-to-{noun} timing)."
        )
    return walk_s, walk_min, lead_min, walk_info


def _resolve_train_target(
    station: str | None,
    line: str | None,
    origin_coords: tuple[float, float, str] | None,
    origin_saved: config.SavedPlace | None,
    idx: stations.StationIndex,
    notes: list[str],
) -> tuple[stations.Station, stations.Stop | None, lines.Line | None, config.SavedPlace | None]:
    wanted = lines.get(line) if line else None
    if station is not None:
        text = station.strip()
        saved = config.get_place(text)
        if saved is not None:
            found, stop = places.resolve_station(text, line=line)
        else:
            try:
                found, stop = idx.resolve(text, line=line)
            except NotFound:
                if text.isdigit() and int(text) < 30000:
                    raise NotFound(
                        f"No 'L' station or platform has id {text}. "
                        f"If that is a CTA bus stop id, pass bus_stop={text!r} (or --bus-stop {text})."
                    ) from None
                raise
        if wanted is not None:
            if stop is not None and wanted.code not in stop.lines:
                plat_lines = ", ".join(lines.get(c).name for c in stop.lines)
                raise NotFound(
                    f"Platform {stop.stop_id} ({stop.name}) is not served by the {wanted.name} Line (it serves {plat_lines})."
                )
            if wanted.code not in found.lines:
                raise NotFound(
                    f"{found.name} is not served by the {wanted.name} Line (it has {', '.join(found.line_names)})."
                )
        return found, stop, wanted, saved

    if origin_saved is not None and origin_saved.station:
        pinned, pinned_stop = places.resolve_pinned_station(origin_saved, line=line)
        if wanted is None or (pinned_stop is not None and wanted.code in pinned_stop.lines) or (
            pinned_stop is None and wanted.code in pinned.lines
        ):
            return pinned, pinned_stop, wanted, origin_saved

    assert origin_coords is not None
    pool = idx.nearest(origin_coords[0], origin_coords[1], limit=max(len(idx.by_map_id), 1))
    if wanted is not None:
        pool = [(s, d) for s, d in pool if wanted.code in s.lines]
    elif origin_saved is not None and origin_saved.lines:
        saved_codes = {lines.get(name).code for name in origin_saved.lines}
        pool = [(s, d) for s, d in pool if saved_codes & set(s.lines)] or pool
    if not pool:
        raise NotFound("No matching 'L' station found near that origin.")
    found, dist_m = pool[0]
    line_label = f"{wanted.name} Line " if wanted else ""
    notes.append(f"Picked nearest {line_label}'L' station to origin: {found.name} ({round(dist_m)} m away).")
    return found, None, wanted, origin_saved


def _check_feed_freshness(
    feed_dt: datetime | None, ref_dt: datetime, notes: list[str], *, provider: str = "CTA"
) -> bool:
    if feed_dt is None:
        return False
    age_s = (ref_dt.astimezone(timezone.utc) - feed_dt.astimezone(timezone.utc)).total_seconds()
    if age_s > STALE_FEED_WARN_S:
        notes.append(f"{provider} feed timestamp is {round(age_s / 60.0, 1):g} min behind current time; predictions may be stale.")
    return age_s > STALE_FEED_CONFIDENCE_S


def _build_result(
    *,
    mode: str,
    ref_dt: datetime,
    feed_dt: datetime | None,
    target: dict[str, Any],
    origin_coords: tuple[float, float, str] | None,
    walk_info: dict[str, Any],
    buf: float,
    lead_minutes: float | None,
    filters: dict[str, Any],
    recommendations: list[dict[str, Any]],
    matched_alerts: list[dict[str, Any]],
    notes: list[str],
    source: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {"mode": mode}
    if source is not None:
        out["source"] = source
    out.update({
        "as_of": timeutil.iso(ref_dt),
        "feed_as_of": timeutil.iso(feed_dt),
        "target": target,
        **(
            {"origin": {"label": origin_coords[2], "lat": round(origin_coords[0], 6), "lon": round(origin_coords[1], 6)}}
            if origin_coords
            else {}
        ),
        "walk": walk_info,
        "buffer_minutes": round(buf, 2),
        **({"lead_minutes": lead_minutes} if lead_minutes is not None else {}),
        "filters": {k: v for k, v in filters.items() if v is not None},
        "recommendations": recommendations,
        "alerts": matched_alerts,
        "notes": notes,
    })
    return out


# -- mode handlers ----------------------------------------------------------------------------


def _leave_metra(
    metra_station: str, line: str | None, to: str | None, metra_window_minutes: int, ctx: _LeaveCtx
) -> dict[str, Any]:
    win_min = int(validate_number(metra_window_minutes, "metra_window_minutes", min_value=10, max_value=1440))
    is_nearest = metra_station.strip().lower() in ("nearest", "auto")
    if is_nearest and ctx.origin_coords is None:
        raise ValueError("Pass origin (or --from) when using metra_station='nearest'.")

    ctx.notes.extend(metra.ensure_static())
    midx = metra.index()
    saved = config.get_place(metra_station)
    effective_line = line or (saved.metra_line if saved else None)
    effective_to = to or (saved.metra_to if saved else None)
    route = midx.resolve_line(effective_line) if effective_line else None
    origin_coords = ctx.origin_coords

    if saved is not None:
        origin_coords = _locate_saved_origin(saved, ctx)
        if saved.metra_station:
            m_stop = midx.resolve_station(saved.metra_station, route)
        else:
            loc = places.resolve_location(saved.name)
            nearest = midx.nearest(loc.lat, loc.lon, route=route, limit=1)
            if not nearest:
                raise NotFound("No matching Metra station found near that saved place.")
            m_stop, dist_m = nearest[0]
            ctx.notes.append(f"Picked nearest Metra station to {saved.name!r}: {m_stop.name} ({round(dist_m)} m away).")
    elif is_nearest:
        assert origin_coords is not None
        nearest = midx.nearest(origin_coords[0], origin_coords[1], route=route, limit=1)
        if not nearest:
            raise NotFound("No matching Metra station found near that origin.")
        m_stop, dist_m = nearest[0]
        ctx.notes.append(f"Picked nearest {f'{route} ' if route else ''}Metra station to origin: {m_stop.name} ({round(dist_m)} m away).")
    else:
        m_stop = midx.resolve_station(metra_station, route)

    walk_s, walk_min, lead_min, walk_info = _resolve_walk_to_point(m_stop.lat, m_stop.lon, origin_coords, ctx, noun="station")
    ref_dt = timeutil.resolve_now(ctx.now)
    feed = metra.departures(m_stop.stop_id, line=route, to=effective_to, limit=20, window_minutes=win_min, now=ref_dt)
    for n in feed.get("notes") or []:
        if n not in ctx.notes:
            ctx.notes.append(n)
    live_feed = feed.get("feed_time") is not None
    feed_dt = _resolve_feed_time(feed.get("feed_time"), ref_dt)
    feed_stale = _check_feed_freshness(feed_dt, ref_dt, ctx.notes, provider="Metra")
    matched_alerts = _metra_alerts(route, m_stop.stop_id, ctx.notes) if ctx.include_alerts else []

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for dep in feed["departures"]:
        key = (str(dep.get("line") or "Unknown"), str(dep.get("direction") or dep.get("destination") or "Unknown"))
        grouped[key].append(_evaluate_metra_departure(dep, ref_dt, walk_s, ctx.buffer_s))

    recommendations = [
        _build_group(
            {"line": grp_line, "direction": grp_dir}, deps,
            ref_dt=ref_dt, feed_dt=feed_dt, ttim_affected=False, feed_stale=feed_stale,
            walk_min_display=walk_min, lead_min_display=lead_min, mode="metra",
            live_feed=live_feed, any_dest_matches=effective_to is not None,
        )
        for (grp_line, grp_dir), deps in sorted(grouped.items())
    ]
    return _build_result(
        mode="metra", source="live" if live_feed else "timetable",
        ref_dt=ref_dt, feed_dt=feed_dt, target={"station": m_stop.summary()},
        origin_coords=origin_coords, walk_info=walk_info, buf=ctx.buf, lead_minutes=lead_min,
        filters={"line": route, "to": effective_to}, recommendations=recommendations,
        matched_alerts=matched_alerts, notes=ctx.notes,
    )


def _leave_train(
    station: str | None, line: str | None, to: str | None, idx: stations.StationIndex, ctx: _LeaveCtx
) -> dict[str, Any]:
    found, stop, wanted, saved_place = _resolve_train_target(station, line, ctx.origin_coords, ctx.origin_saved, idx, ctx.notes)
    origin_coords = _locate_saved_origin(saved_place, ctx)
    anchor = stop or found
    walk_s, walk_min, lead_min, walk_info = _resolve_walk_to_point(anchor.lat, anchor.lon, origin_coords, ctx, noun="platform")

    saved_line_names: set[str] | None = None
    if wanted is None and saved_place is not None and saved_place.lines:
        saved_objs = [lines.get(n) for n in saved_place.lines]
        if len(saved_objs) == 1 and saved_objs[0].code in found.lines:
            wanted = saved_objs[0]
        else:
            saved_line_names = {lo.name for lo in saved_objs}

    feed = train.arrivals(stop.stop_id if stop is not None else found.map_id, line=wanted.name if wanted else None)
    if feed.get("source") == "timetable":
        ctx.notes.append(feed["notes"][0])
    matched_alerts = _train_alerts(found, wanted, ctx.notes) if ctx.include_alerts else []
    ref_dt = timeutil.resolve_now(ctx.now)
    feed_dt = _resolve_feed_time(feed.get("as_of"), ref_dt)
    feed_stale = _check_feed_freshness(feed_dt, ref_dt, ctx.notes)

    raw_deps = feed["arrivals"]
    if wanted is not None:
        raw_deps = [d for d in raw_deps if d.get("line") == wanted.name]
    elif saved_line_names is not None:
        raw_deps = [d for d in raw_deps if d.get("line") in saved_line_names]

    if to is not None:
        filtered = [d for d in raw_deps if _matches_to(d, to, "train", idx)]
        if raw_deps and not filtered:
            seen = sorted({
                f"{d['line']} to {d['destination']}" if d.get("destination") else f"{d['line']} (destination unknown)"
                for d in raw_deps
            })
            ctx.notes.append(f"No upcoming trains matched to={to!r}. Currently predicted: {', '.join(seen)}.")
    else:
        filtered = raw_deps
    if not raw_deps:
        ctx.notes.append("No upcoming trains predicted right now; service may be suspended or ended for the night.")

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for dep in filtered:
        key = (str(dep.get("line") or "Unknown"), str(dep.get("direction") or dep.get("destination") or "Unknown"))
        grouped[key].append(_evaluate_departure(dep, ref_dt, feed_dt, walk_s, ctx.buffer_s, "train"))

    recommendations = [
        _build_group(
            {"line": grp_line, "direction": grp_dir}, deps,
            ref_dt=ref_dt, feed_dt=feed_dt, ttim_affected=_line_affected_by_ttim(grp_line, matched_alerts),
            feed_stale=feed_stale, walk_min_display=walk_min, lead_min_display=lead_min, mode="train",
        )
        for (grp_line, grp_dir), deps in sorted(grouped.items())
    ]
    target: dict[str, Any] = {
        "station": found.summary(),
        **({"platform": {"stop_id": stop.stop_id, "name": stop.name}} if stop is not None else {}),
    }
    return _build_result(
        mode="train", ref_dt=ref_dt, feed_dt=feed_dt, target=target,
        origin_coords=origin_coords, walk_info=walk_info, buf=ctx.buf, lead_minutes=lead_min,
        filters={"line": wanted.name if wanted else None, "to": to},
        recommendations=recommendations, matched_alerts=matched_alerts, notes=ctx.notes,
    )


def _resolve_bus_walks(
    stop_ids: list[str], gtfs_by_id: dict[str, dict[str, Any]], ctx: _LeaveCtx
) -> tuple[dict[str, tuple[int, float, float, int | None]], dict[str, Any], float | None, bool]:
    per_stop: dict[str, tuple[int, float, float, int | None]] = {}
    origin = ctx.origin_coords
    if ctx.walk_given is not None:
        w_s, w_min, l_min = _ceil_seconds(ctx.walk_given * 60.0, "walk_minutes"), round(ctx.walk_given, 4), round(ctx.walk_given + ctx.buf, 4)
        for sid in stop_ids:
            dist = round(geo.distance_m(origin[0], origin[1], gtfs_by_id[sid]["lat"], gtfs_by_id[sid]["lon"])) if (origin and sid in gtfs_by_id) else None
            per_stop[sid] = (w_s, w_min, l_min, dist)
        first_dist = per_stop[stop_ids[0]][3]
        walk_info = {"minutes": w_min, "source": "given", **({"distance_m": first_dist} if len(stop_ids) == 1 and first_dist is not None else {})}
        return per_stop, walk_info, l_min, False

    if origin is not None:
        for sid in stop_ids:
            raw_dist = geo.distance_m(origin[0], origin[1], gtfs_by_id[sid]["lat"], gtfs_by_id[sid]["lon"])
            w_s = _estimate_walk_seconds(raw_dist, ctx.speed)
            per_stop[sid] = (w_s, _ceil_tenth(w_s / 60.0), _ceil_tenth((w_s + ctx.buffer_s) / 60.0), round(raw_dist))
        if len(stop_ids) == 1:
            _, w_min, l_min, d_m = per_stop[stop_ids[0]]
            ctx.notes.append(f"Walk time is estimated from straight-line distance ({d_m} m x {WALK_DETOUR_FACTOR} grid factor at {ctx.speed:g} m/s).")
            return per_stop, {"minutes": w_min, "source": "estimated", "distance_m": d_m, "speed_mps": ctx.speed}, l_min, False
        ctx.notes.append(f"Walk time per stop is estimated from straight-line distance (x {WALK_DETOUR_FACTOR} grid factor at {ctx.speed:g} m/s).")
        walk_info = {
            "minutes": None, "source": "estimated", "speed_mps": ctx.speed,
            "by_stop": {sid: {"minutes": w_min, "distance_m": d_m} for sid, (_, w_min, _, d_m) in per_stop.items()},
        }
        return per_stop, walk_info, None, True

    l_min = round(ctx.buf, 2)
    for sid in stop_ids:
        per_stop[sid] = (0, 0.0, l_min, None)
    ctx.notes.append("No walk time or origin given; assuming 0 min walk (pass walk_minutes or origin for door-to-curb timing).")
    return per_stop, {"minutes": 0.0, "source": "default"}, l_min, False


def _leave_bus(
    parsed_bus_stops: list[str], parsed_bus_routes: list[str], to: str | None, idx: stations.StationIndex, ctx: _LeaveCtx
) -> dict[str, Any]:
    gtfs_by_id = {row["stop_id"]: row for row in gtfs.bus_stops()} if gtfs.available() else {}
    origin = ctx.origin_coords

    auto_bus_stops = False
    if not parsed_bus_stops:
        assert origin is not None
        if ctx.origin_saved is not None and ctx.origin_saved.bus_stops:
            parsed_bus_stops = list(ctx.origin_saved.bus_stops)
            ctx.notes.append(f"Using saved bus stop(s) from {ctx.origin_saved.name!r}: {', '.join(parsed_bus_stops)}.")
        else:
            if not gtfs_by_id:
                raise NotFound(
                    "Cannot find nearby bus stops without synced GTFS coordinates. "
                    "Pass bus_stop, configure bus_stops on a saved place, or run `chicago-transit sync --gtfs` once."
                )
            nearby_stops = gtfs.find_bus_stops(
                lat=origin[0], lon=origin[1], radius_m=DEFAULT_BUS_ORIGIN_RADIUS_M, limit=bus.MAX_IDS
            )["stops"]
            if not nearby_stops:
                raise NotFound(f"No CTA bus stops found within {DEFAULT_BUS_ORIGIN_RADIUS_M:.0f} m of origin.")
            parsed_bus_stops = [s["stop_id"] for s in nearby_stops]
            auto_bus_stops = True

    if ctx.walk_given is None and origin is not None:
        if not gtfs_by_id:
            raise NotFound(
                "Cannot estimate walk time to bus stop(s) without synced GTFS coordinates. "
                "Pass walk_minutes, or run `chicago-transit sync --gtfs` once."
            )
        missing = [sid for sid in parsed_bus_stops if sid not in gtfs_by_id]
        if missing:
            raise NotFound(f"Bus stop(s) {', '.join(missing)} have no coordinates in local GTFS; pass walk_minutes.")

    feed = bus.predictions(parsed_bus_stops, routes=parsed_bus_routes or None)
    raw_deps = feed["predictions"]
    if parsed_bus_routes:
        wanted_routes = {r.lower() for r in parsed_bus_routes}
        raw_deps = [d for d in raw_deps if str(d.get("route") or "").lower() in wanted_routes]

    if auto_bus_stops:
        matched_ids = list(dict.fromkeys(
            sid for p in raw_deps if (sid := str(p.get("stop_id") or "").strip()) in parsed_bus_stops
        ))
        if matched_ids:
            parsed_bus_stops = matched_ids
            ctx.notes.append(
                f"Matched nearby GTFS bus stop(s) within {DEFAULT_BUS_ORIGIN_RADIUS_M:.0f} m for route {', '.join(parsed_bus_routes)}: {', '.join(parsed_bus_stops)}."
            )
        else:
            parsed_bus_stops = parsed_bus_stops[:3]
            ctx.notes.append(
                f"No upcoming buses for route {', '.join(parsed_bus_routes)} at stops within {DEFAULT_BUS_ORIGIN_RADIUS_M:.0f} m of origin."
            )

    per_stop_walk, walk_info, lead_minutes, varying_walk = _resolve_bus_walks(parsed_bus_stops, gtfs_by_id, ctx)
    alert_routes = set(parsed_bus_routes) | {str(p["route"]) for p in raw_deps if p.get("route")}
    matched_alerts = _bus_alerts(alert_routes, ctx.notes) if ctx.include_alerts else []
    ref_dt = timeutil.resolve_now(ctx.now)
    row_dts = [dt for p in feed["predictions"] if (dt := _resolve_feed_time(p.get("predicted_at"), ref_dt)) is not None]
    feed_dt = max(row_dts, key=lambda d: d.astimezone(timezone.utc)) if row_dts else None
    feed_stale = _check_feed_freshness(feed_dt, ref_dt, ctx.notes)

    for n in feed.get("notes") or []:
        if "prediction(s) are canceled" in n:
            continue
        if auto_bus_stops and any(phrase in n.lower() for phrase in ("no arrival", "no service", "no data found")):
            continue
        ctx.notes.append(n)

    if to is not None:
        filtered = [d for d in raw_deps if _matches_to(d, to, "bus", idx)]
        if raw_deps and not filtered:
            seen = sorted({f"#{d.get('route') or '?'} {d.get('direction') or ''} ({d.get('destination') or '?'})".strip() for d in raw_deps})
            ctx.notes.append(f"No upcoming buses matched to={to!r}. Currently predicted: {', '.join(seen)}.")
    else:
        filtered = raw_deps
    if not raw_deps and not any("no arrival" in n.lower() or "no service" in n.lower() for n in ctx.notes):
        ctx.notes.append("No upcoming buses predicted right now.")

    requested_stops = set(parsed_bus_stops)
    stop_names = {sid: gtfs_by_id[sid]["name"] for sid in parsed_bus_stops if sid in gtfs_by_id}
    for p in raw_deps:
        sid = str(p.get("stop_id") or "").strip()
        if sid in requested_stops and p.get("stop"):
            stop_names[sid] = str(p["stop"])

    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    missing_stop_rows = unexpected_stop_rows = 0
    for dep in filtered:
        raw_sid = str(dep.get("stop_id") or "").strip()
        if not raw_sid:
            if len(parsed_bus_stops) == 1:
                sid = parsed_bus_stops[0]
            else:
                missing_stop_rows += 1
                continue
        elif raw_sid not in requested_stops:
            unexpected_stop_rows += 1
            continue
        else:
            sid = raw_sid
        key = (str(dep.get("route") or "Unknown"), str(dep.get("direction") or dep.get("destination") or "Unknown"), sid)
        grouped[key].append(_evaluate_departure(dep, ref_dt, feed_dt, per_stop_walk[sid][0], ctx.buffer_s, "bus"))

    if missing_stop_rows:
        ctx.notes.append(f"Ignored {missing_stop_rows} bus prediction(s) missing stop_id on a multi-stop query.")
    if unexpected_stop_rows:
        ctx.notes.append(f"Ignored {unexpected_stop_rows} bus prediction(s) for unrequested stop id(s).")

    recommendations = [
        _build_group(
            {"route": r, "direction": d, "stop_id": sid, **({"stop": stop_names[sid]} if sid in stop_names else {})},
            deps, ref_dt=ref_dt, feed_dt=feed_dt, ttim_affected=False, feed_stale=feed_stale,
            walk_min_display=per_stop_walk[sid][1], lead_min_display=per_stop_walk[sid][2],
            mode="bus", include_timing=varying_walk,
        )
        for (r, d, sid), deps in sorted(grouped.items())
    ]
    stops_summary = [
        {
            "stop_id": sid,
            **({"name": stop_names[sid]} if sid in stop_names else {}),
            **({"distance_m": per_stop_walk[sid][3]} if per_stop_walk[sid][3] is not None else {}),
            **({"walk_minutes": per_stop_walk[sid][1]} if varying_walk else {}),
        }
        for sid in parsed_bus_stops
    ]
    return _build_result(
        mode="bus", ref_dt=ref_dt, feed_dt=feed_dt, target={"stops": stops_summary},
        origin_coords=origin, walk_info=walk_info, buf=ctx.buf, lead_minutes=lead_minutes,
        filters={"bus_routes": parsed_bus_routes or None, "to": to},
        recommendations=recommendations, matched_alerts=matched_alerts, notes=ctx.notes,
    )


# -- public entrypoint ------------------------------------------------------------------------


def _clean_opt(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def when_to_leave(
    station: str | None = None,
    *,
    line: str | None = None,
    bus_stop: list[str] | str | None = None,
    bus_route: list[str] | str | None = None,
    metra_station: str | None = None,
    metra_window_minutes: int = DEFAULT_METRA_WINDOW_MIN,
    to: str | None = None,
    origin: str | None = None,
    walk_minutes: float | None = None,
    buffer_minutes: float | None = None,
    walk_speed_mps: float = DEFAULT_WALK_SPEED_MPS,
    include_alerts: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute when to leave right now to catch a CTA 'L' train, CTA bus, or Metra train."""
    station, metra_station, line, origin = _clean_opt(station), _clean_opt(metra_station), _clean_opt(line), _clean_opt(origin)
    to_clean = _clean_opt(to)
    if to_clean is not None and not _to_tokens(to_clean, strip_fillers=False):
        raise ValueError(f"Cannot read direction/destination filter {to!r}.")
    to = to_clean

    parsed_bus_stops = bus.parse_ids(bus_stop, "stop id") if bus_stop is not None else []
    parsed_bus_routes = bus.parse_ids(bus_route, "route") if bus_route is not None else []
    if bus_stop is not None and not parsed_bus_stops:
        raise ValueError("Give at least one bus stop id.")

    for bad, msg in (
        (metra_station is not None and station is not None, "Give either a train station or metra_station, not both."),
        (metra_station is not None and bool(parsed_bus_stops), "Give either metra_station or bus_stop, not both."),
        (metra_station is not None and bool(parsed_bus_routes), "bus_route applies only to bus stops, not Metra."),
        (station is not None and bool(parsed_bus_stops), "Give either a train station or bus_stop, not both."),
        (bool(parsed_bus_stops) and line is not None, "line applies only to 'L' stations, not bus stops."),
        (station is not None and bool(parsed_bus_routes), "bus_route applies only to bus stops, not an 'L' station."),
        (line is not None and bool(parsed_bus_routes), "Give either line ('L') or bus_route (bus), not both."),
        (
            bool(parsed_bus_routes) and not parsed_bus_stops and origin is None,
            "Give bus_stop or origin when filtering by bus_route (find stop ids with `chicago-transit bus find` or `bus stops`).",
        ),
        (
            station is None and not parsed_bus_stops and not parsed_bus_routes and metra_station is None and origin is None,
            "Give a station, bus_stop, or origin (or metra_station).",
        ),
    ):
        if bad:
            raise ValueError(msg)

    walk_given = validate_number(walk_minutes, "walk_minutes", min_value=0.0, max_value=MAX_WALK_MINUTES) if walk_minutes is not None else None
    speed = validate_number(walk_speed_mps, "walk_speed_mps", min_value=MIN_WALK_SPEED_MPS, max_value=MAX_WALK_SPEED_MPS)
    mode, default_buf = (
        ("metra", DEFAULT_METRA_BUFFER_MIN) if metra_station is not None
        else ("bus", DEFAULT_BUS_BUFFER_MIN) if (parsed_bus_stops or parsed_bus_routes)
        else ("train", DEFAULT_TRAIN_BUFFER_MIN)
    )
    buf = validate_number(buffer_minutes, "buffer_minutes", min_value=0.0, max_value=MAX_BUFFER_MINUTES) if buffer_minutes is not None else default_buf
    buffer_s = _ceil_seconds(buf * 60.0, "buffer_minutes")

    ctx = _LeaveCtx(
        origin_coords=places.locate(origin) if origin is not None else None,
        origin_saved=config.get_place(origin) if origin is not None else None,
        walk_given=walk_given,
        buf=buf,
        buffer_s=buffer_s,
        speed=speed,
        include_alerts=include_alerts,
        now=now,
        notes=[],
    )
    if mode == "metra":
        assert metra_station is not None
        return _leave_metra(metra_station, line, to, metra_window_minutes, ctx)
    idx = stations.index()
    if mode == "train":
        return _leave_train(station, line, to, idx, ctx)
    return _leave_bus(parsed_bus_stops, parsed_bus_routes, to, idx, ctx)
