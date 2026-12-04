"""Answer "when should I leave right now?" for CTA 'L' trains and buses.

Combines live arrivals/predictions, walking time (given or estimated from an origin),
platform/curb buffer, ghost-train and cancelation filtering, backup headways, and active
CTA service alerts into one structured recommendation per line/direction.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from chicago_transit import alerts, bus, geo, gtfs, lines, places, stations, timeutil, train
from chicago_transit.errors import ChicagoTransitError, NotFound

DEFAULT_TRAIN_BUFFER_MIN = 2.0
DEFAULT_BUS_BUFFER_MIN = 1.0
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
    "n": ("N", "northbound"),
    "nb": ("N", "northbound"),
    "north": ("N", "northbound"),
    "northbound": ("N", "northbound"),
    "s": ("S", "southbound"),
    "sb": ("S", "southbound"),
    "south": ("S", "southbound"),
    "southbound": ("S", "southbound"),
    "e": ("E", "eastbound"),
    "eb": ("E", "eastbound"),
    "east": ("E", "eastbound"),
    "eastbound": ("E", "eastbound"),
    "w": ("W", "westbound"),
    "wb": ("W", "westbound"),
    "west": ("W", "westbound"),
    "westbound": ("W", "westbound"),
}

_TO_FILLERS = frozenset({"to", "toward", "bound", "line", "train", "bus", "service", "the"})
_TO_SYNONYMS = {"pk": "park"}
_INNER_WORDS = frozenset({"inner", "clockwise", "cw"})
_OUTER_WORDS = frozenset({"outer", "counterclockwise", "ccw"})
_TRACK_WORDS = _INNER_WORDS | _OUTER_WORDS | frozenset({"loop"})


def _validate_number(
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
    if distance_m <= 0:
        return 0
    return _ceil_seconds((distance_m * WALK_DETOUR_FACTOR) / speed_mps, "walk duration")


def _normalize_text(text: str | None) -> str:
    if not text:
        return ""
    norm = unicodedata.normalize("NFKD", text)
    norm = "".join(ch for ch in norm if not unicodedata.combining(ch))
    return norm.lower().replace("'", "").replace("\u2019", "")


def _to_tokens(text: str | None, *, strip_fillers: bool = True) -> list[str]:
    norm = _normalize_text(text)
    raw = [t for t in re.split(r"[^a-z0-9]+", norm) if t]
    mapped = [_TO_SYNONYMS.get(t, t) for t in raw]
    if not strip_fillers:
        return mapped
    kept = [t for t in mapped if t not in _TO_FILLERS]
    return kept or mapped


def _tokens_match(query_tokens: list[str], target_tokens: set[str]) -> bool:
    if not query_tokens or not target_tokens:
        return False
    for q in query_tokens:
        if q in target_tokens:
            continue
        if len(q) >= 3 and any(t.startswith(q) for t in target_tokens):
            continue
        return False
    return True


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
    raw_set = set(raw_tokens)

    if mode == "train":
        wants_inner = bool(raw_set & _INNER_WORDS)
        wants_outer = bool(raw_set & _OUTER_WORDS)
        if wants_inner or wants_outer:
            if wants_inner and wants_outer:
                return False
            track = (dep.get("track") or "").lower()
            expected_track = "inner loop" if wants_inner else "outer loop"
            if track != expected_track:
                return False
            rest = [t for t in raw_tokens if t not in _TRACK_WORDS and t not in _TO_FILLERS]
            if not rest:
                return True
            return _tokens_match(rest, dest_tokens)

        query_tokens = _to_tokens(to_query, strip_fillers=True)
        # For a named terminus/destination, match only the advertised destination so a short-turn
        # (e.g. Blue Line to UIC-Halsted) never matches a farther terminus ("Forest Park"). A row
        # without a destination abstains: its direction label does not prove where it terminates.
        return bool(dest_tokens) and _tokens_match(query_tokens, dest_tokens)

    query_tokens = _to_tokens(to_query, strip_fillers=True)
    if _tokens_match(query_tokens, dest_tokens):
        return True
    dir_tokens = set(_to_tokens(dep.get("direction"), strip_fillers=True))
    return _tokens_match(query_tokens, dir_tokens)


def _same_destination(candidate: dict[str, Any], recommended: dict[str, Any]) -> bool:
    """True only when both departures advertise the same non-empty destination."""
    cand_tokens = _to_tokens(candidate.get("destination"), strip_fillers=True)
    rec_tokens = _to_tokens(recommended.get("destination"), strip_fillers=True)
    return bool(cand_tokens) and cand_tokens == rec_tokens


def _parse_local_wall(value: str | None) -> tuple[datetime, datetime] | None:
    """Parse an ISO/CTA timestamp and return (fold0_chicago, fold1_chicago) for its Chicago local
    wall time, or None if unparseable or nonexistent (e.g. a spring-forward gap time).
    """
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
        # CTA timestamps normalized by timeutil.iso_cta carry Chicago's wall clock with fold=0;
        # keep that wall clock directly so nonexistent spring-forward times aren't shifted first.
        wall = dt.replace(tzinfo=None)
    else:
        exact = dt.astimezone(timeutil.CHICAGO)
        return exact, exact
    c0 = wall.replace(tzinfo=timeutil.CHICAGO, fold=0)
    c1 = wall.replace(tzinfo=timeutil.CHICAGO, fold=1)
    # Detect nonexistent spring-forward wall times (round-trip through UTC shifts the wall clock).
    if c0.astimezone(timezone.utc).astimezone(timeutil.CHICAGO).replace(tzinfo=None) != wall:
        return None
    return c0, c1


def _resolve_feed_time(value: str | None, ref_dt: datetime) -> datetime | None:
    """Resolve an offsetless/CTA observation timestamp against an unambiguous reference instant.

    Rejects observation timestamps further in the future than _MAX_FEED_FUTURE_S (on both ordinary
    and fall-back DST times) so bogus future timestamps cannot anchor countdowns or jump into the
    next fall-back hour.
    """
    pair = _parse_local_wall(value)
    if pair is None:
        return None
    c0, c1 = pair
    candidates = (c0,) if c0.utcoffset() == c1.utcoffset() else (c0, c1)
    ref_utc = ref_dt.astimezone(timezone.utc)
    valid = [
        cand
        for cand in candidates
        if (cand.astimezone(timezone.utc) - ref_utc).total_seconds() <= _MAX_FEED_FUTURE_S
    ]
    if not valid:
        return None
    return min(valid, key=lambda cand: abs((cand.astimezone(timezone.utc) - ref_utc).total_seconds()))


def _resolve_arrival_time(value: str | None, anchor_dt: datetime) -> tuple[datetime | None, bool]:
    """Resolve a CTA arrival timestamp against its prediction/observation anchor.

    Returns (resolved_dt, was_ambiguous_unresolved). Across a fall-back DST hour, picks the
    occurrence within [-5 min, +45 min] of anchor_dt; if neither fits, returns (None, True).
    """
    pair = _parse_local_wall(value)
    if pair is None:
        return None, False
    c0, c1 = pair
    if c0.utcoffset() == c1.utcoffset():
        return c0, False
    anchor_utc = anchor_dt.astimezone(timezone.utc)
    matches = []
    for cand in (c0, c1):
        delta = (cand.astimezone(timezone.utc) - anchor_utc).total_seconds()
        if _AMBIGUOUS_ARRIVAL_MIN_S <= delta <= _AMBIGUOUS_ARRIVAL_MAX_S:
            matches.append(cand)
    if len(matches) == 1:
        return matches[0], False
    return None, True


def _resolve_now(explicit_now: datetime | None) -> datetime:
    if explicit_now is None:
        return timeutil.now()
    if explicit_now.tzinfo is None:
        return explicit_now.replace(tzinfo=timeutil.CHICAGO)
    return explicit_now.astimezone(timeutil.CHICAGO)


def _clock(iso_str: str | None) -> str:
    return iso_str[11:16] if iso_str and len(iso_str) >= 16 else (iso_str or "?")


def _fmt_min(value: float | None) -> str:
    if value is None:
        return "?"
    if abs(value - round(value)) < 0.05:
        return f"{int(round(value))} min"
    return f"{value:.1f} min"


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
        # Countdown-only rows require their own valid observation timestamp; never borrow another
        # vehicle's timestamp or the current clock. An observation stamped after the decision clock
        # (tolerated skew) is clamped to it, so skew never pushes a countdown (e.g. DUE) later.
        anchor_utc = min(row_pred_dt.astimezone(timezone.utc), ref_utc)  # UTC: same-tz compare ignores fold
        arrival_dt = (anchor_utc + timedelta(minutes=float(dep["minutes"]))).astimezone(timeutil.CHICAGO)

    if arrival_dt is not None and mode == "bus" and str(dep.get("countdown") or "").strip().upper() == "DUE":
        # DUE means at the stop now: a prdtm stamped after the decision clock (tolerated skew) must
        # not turn it into a wait. Ordinary future prdtm values are left alone.
        if arrival_dt.astimezone(timezone.utc) > ref_utc:
            arrival_dt = ref_utc.astimezone(timeutil.CHICAGO)

    excluded_reason: str | None = None
    if mode == "train":
        if dep.get("schedule_fault"):
            excluded_reason = "schedule_fault"
    else:
        if dep.get("canceled"):
            excluded_reason = "canceled"
        elif dep.get("drop_off_only"):
            excluded_reason = "drop_off_only"

    lead_s = walk_s + buffer_s

    arrives_in_min: float | None = None
    leave_at: str | None = None
    leave_in_min: float | None = None
    margin_min: float | None = None

    if arrival_dt is not None:
        arrival_utc = arrival_dt.astimezone(timezone.utc)
        eta_s = (arrival_utc - ref_utc).total_seconds()
        arrives_in_min = _floor_tenth(eta_s / 60.0) if eta_s >= 0 else -_ceil_tenth(-eta_s / 60.0)
        if excluded_reason is None:
            margin_now_s = eta_s - walk_s
            leave_in_s = eta_s - lead_s
            if margin_now_s < 0:
                status = "missed"
                margin_min = -_ceil_tenth(-margin_now_s / 60.0)
            elif leave_in_s < 0:
                status = "tight"
                leave_at = timeutil.iso(ref_dt)
                leave_in_min = 0.0
                margin_min = _floor_tenth(margin_now_s / 60.0)
            elif leave_in_s <= LEAVE_NOW_WINDOW_S:
                status = "leave_now"
                leave_at = timeutil.iso((arrival_utc - timedelta(seconds=lead_s)).astimezone(timeutil.CHICAGO))
                leave_in_min = _floor_tenth(leave_in_s / 60.0)
                margin_min = _floor_tenth(buffer_s / 60.0)
            else:
                status = "wait"
                leave_at = timeutil.iso((arrival_utc - timedelta(seconds=lead_s)).astimezone(timeutil.CHICAGO))
                leave_in_min = _floor_tenth(leave_in_s / 60.0)
                margin_min = _floor_tenth(buffer_s / 60.0)
        else:
            status = "excluded"
    else:
        status = "excluded" if excluded_reason else "unknown"

    if mode == "train":
        out: dict[str, Any] = {
            "line": dep.get("line"),
            "run": dep.get("run"),
            "destination": dep.get("destination"),
            "direction": dep.get("direction"),
            "platform": dep.get("platform"),
            **({"track": dep["track"]} if dep.get("track") else {}),
            "arrival": timeutil.iso(arrival_dt) if arrival_dt is not None else dep.get("arrival"),
            "arrives_in_minutes": arrives_in_min,
            "leave_at": leave_at,
            "leave_in_minutes": leave_in_min,
            "margin_minutes": margin_min,
            "status": status,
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
            "arrival": timeutil.iso(arrival_dt) if arrival_dt is not None else dep.get("arrival"),
            "arrives_in_minutes": arrives_in_min,
            "leave_at": leave_at,
            "leave_in_minutes": leave_in_min,
            "margin_minutes": margin_min,
            "status": status,
            "live": True,
            "delayed": bool(dep.get("delayed")),
            **({"load": dep["load"]} if dep.get("load") else {}),
            **({"canceled": True} if dep.get("canceled") else {}),
            **({"drop_off_only": True} if dep.get("drop_off_only") else {}),
        }

    if excluded_reason:
        out["excluded_reason"] = excluded_reason
    out["_arrival_utc"] = arrival_dt.astimezone(timezone.utc) if arrival_dt is not None else None
    out["_predicted_at_utc"] = row_pred_dt.astimezone(timezone.utc) if row_pred_dt is not None else None
    out["_ambiguous_dst"] = ambiguous_dst
    return out


def _strip_internal(dep: dict[str, Any] | None) -> dict[str, Any] | None:
    if dep is None:
        return None
    return {k: v for k, v in dep.items() if not k.startswith("_")}


def _dep_id(dep: dict[str, Any], mode: str) -> str | None:
    raw = dep.get("run") if mode == "train" else dep.get("vehicle")
    text = str(raw).strip() if raw is not None else ""
    return text or None


def _dedupe_departures(ordered: list[dict[str, Any]], mode: str) -> list[dict[str, Any]]:
    seen: set[tuple[Any, ...]] = set()
    unique: list[dict[str, Any]] = []
    for d in ordered:
        key = (
            _dep_id(d, mode),
            d.get("line") if mode == "train" else d.get("route"),
            d.get("destination"),
            d.get("direction"),
            d.get("platform") if mode == "train" else d.get("stop_id"),
            d.get("arrival"),
            d.get("status"),
            d.get("live"),
            d.get("delayed"),
            d.get("excluded_reason"),
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(d)
    return unique


def _dep_target_desc(dep: dict[str, Any], mode: str) -> str:
    dest = dep.get("destination") or dep.get("direction") or ""
    if mode == "train":
        return f"{dest} train".strip()
    route = dep.get("route")
    prefix = f"#{route} " if route else ""
    return f"{prefix}{dest} bus".strip()


def _format_advice(
    action: str,
    rec: dict[str, Any] | None,
    tight_option: dict[str, Any] | None,
    wait_if_missed: float | None,
    evaluated: list[dict[str, Any]],
    mode: str,
) -> str:
    noun = "train" if mode == "train" else "bus"
    if action == "none" or rec is None:
        missed = sum(1 for d in evaluated if d["status"] == "missed")
        excluded = sum(1 for d in evaluated if d["status"] == "excluded")
        unknown = sum(1 for d in evaluated if d["status"] == "unknown")
        bits = []
        if missed:
            bits.append(f"{missed} already missed")
        if excluded:
            bits.append(f"{excluded} excluded")
        if unknown:
            bits.append(f"{unknown} with unknown arrival time")
        detail = f" ({', '.join(bits)})" if bits else ""
        return f"No catchable {noun}s predicted right now{detail}."

    desc = _dep_target_desc(rec, mode)
    tags = []
    if not rec["live"]:
        tags.append("scheduled, not tracked yet")
    if rec["delayed"]:
        tags.append("delayed")
    tag_text = f" [{', '.join(tags)}]" if tags else ""

    if action == "wait":
        head = f"Leave in {_fmt_min(rec['leave_in_minutes'])} ({_clock(rec['leave_at'])}) for the {_clock(rec['arrival'])} {desc}{tag_text}"
    elif action == "leave_now":
        head = f"Leave now (by {_clock(rec['leave_at'])}) for the {_clock(rec['arrival'])} {desc}{tag_text}"
    else:  # rush
        head = f"Rush now for the {_clock(rec['arrival'])} {desc} ({_fmt_min(rec['margin_minutes'])} margin){tag_text}"

    extras = []
    if tight_option is not None:
        extras.append(
            f"or rush now for {_clock(tight_option['arrival'])} ({_fmt_min(tight_option['margin_minutes'])} margin)"
        )
    if wait_if_missed is not None:
        extras.append(f"next after: +{_fmt_min(wait_if_missed)}")
    elif action == "rush":
        extras.append(f"no later matching {noun} predicted")

    if extras:
        return f"{head} — {'; '.join(extras)}."
    return f"{head}."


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
) -> dict[str, Any]:
    far_future = datetime.max.replace(tzinfo=timezone.utc)
    ordered = _dedupe_departures(
        sorted(evaluated, key=lambda d: (d["_arrival_utc"] or far_future, int(not d["live"]), int(d["delayed"]))),
        mode,
    )

    comfortable = [d for d in ordered if d["status"] in {"leave_now", "wait"}]
    tight = [d for d in ordered if d["status"] == "tight"]

    recommended: dict[str, Any] | None = None
    skipped_earlier_scheduled = False
    if comfortable:
        live_comfortable = [d for d in comfortable if d["live"]]
        if live_comfortable:
            recommended = live_comfortable[0]
            skipped_earlier_scheduled = any(
                not d["live"]
                and _same_destination(d, recommended)
                and (d["_arrival_utc"] or far_future) < (recommended["_arrival_utc"] or far_future)
                for d in comfortable
            )
        else:
            recommended = comfortable[0]
    elif tight:
        live_tight = [d for d in tight if d["live"]]
        recommended = live_tight[0] if live_tight else tight[0]

    tight_option: dict[str, Any] | None = None
    if recommended is not None and recommended["status"] in {"leave_now", "wait"} and recommended["_arrival_utc"] is not None:
        earlier_tight = [
            d
            for d in tight
            if d["_arrival_utc"] is not None
            and d["_arrival_utc"] < recommended["_arrival_utc"]
            and _same_destination(d, recommended)
        ]
        if earlier_tight:
            live_tight = [d for d in earlier_tight if d["live"]]
            tight_option = live_tight[0] if live_tight else earlier_tight[0]

    backup: dict[str, Any] | None = None
    wait_if_missed: float | None = None
    if recommended is not None and recommended["_arrival_utc"] is not None:
        rec_idx = ordered.index(recommended)
        rec_id = _dep_id(recommended, mode)
        later = [
            d
            for d in ordered[rec_idx + 1 :]
            if d["status"] in {"tight", "leave_now", "wait"}
            and d["_arrival_utc"] is not None
            and d["_arrival_utc"] > recommended["_arrival_utc"]
            and _same_destination(d, recommended)
            and (rec_id is None or _dep_id(d, mode) != rec_id)
        ]
        if later:
            live_later = [d for d in later if d["live"]]
            backup = live_later[0] if live_later else later[0]
            gap_s = (backup["_arrival_utc"] - recommended["_arrival_utc"]).total_seconds()
            wait_if_missed = round(gap_s / 60.0, 1)

    rec_obs_utc: datetime | None = None
    if recommended is not None:
        rec_obs_utc = recommended.get("_predicted_at_utc")
        if rec_obs_utc is None and mode == "train" and feed_dt is not None:
            rec_obs_utc = feed_dt.astimezone(timezone.utc)
    rec_age_s: float | None = (
        (ref_dt.astimezone(timezone.utc) - rec_obs_utc).total_seconds() if rec_obs_utc is not None else None
    )
    obs_unknown = recommended is not None and rec_obs_utc is None
    rec_stale_warn = rec_age_s is not None and rec_age_s > STALE_FEED_WARN_S
    rec_stale_conf = rec_age_s is not None and rec_age_s > STALE_FEED_CONFIDENCE_S

    if recommended is None:
        action = "none"
        confidence: str | None = None
    else:
        action = "rush" if recommended["status"] == "tight" else recommended["status"]
        if not recommended["live"] or recommended["delayed"]:
            confidence = "low"
        elif ttim_affected or feed_stale or rec_stale_conf or obs_unknown:
            confidence = "medium"
        else:
            confidence = "high"

    group_notes: list[str] = []
    if skipped_earlier_scheduled:
        group_notes.append(
            "Passed over earlier timetable-only train(s) (live=false) in favor of the next tracked train."
        )
    if recommended is not None and not recommended["live"]:
        group_notes.append(
            "Recommended train is from the timetable (not yet tracked by CTA); re-check before leaving."
        )
    if recommended is not None and recommended["delayed"]:
        group_notes.append("Recommended departure is flagged delayed; its arrival time may slip.")
    if obs_unknown:
        group_notes.append(
            "Recommended departure has no valid observation timestamp; freshness cannot be verified."
        )
    if rec_stale_warn and rec_age_s is not None:
        group_notes.append(
            f"Recommended departure's prediction is {round(rec_age_s / 60.0, 1):g} min old; arrival time may be stale."
        )
    if ttim_affected:
        group_notes.append("An active alert marks Train Tracker predictions as less reliable here.")

    if recommended is not None:
        other_dests = sorted(
            {
                str(d["destination"])
                for d in ordered
                if d["status"] in {"tight", "leave_now", "wait"}
                and d.get("destination")
                and not _same_destination(d, recommended)
            }
        )
        if other_dests:
            group_notes.append(
                f"Other destination(s) in this direction: {', '.join(other_dests)} (pass `to` to target one)."
            )

    if any(d.get("_ambiguous_dst") for d in ordered):
        group_notes.append("Skipped departure(s) with an ambiguous DST arrival timestamp.")

    excluded_counts: dict[str, int] = defaultdict(int)
    for d in ordered:
        if d["status"] == "excluded" and d.get("excluded_reason"):
            excluded_counts[d["excluded_reason"]] += 1
    for reason, count in sorted(excluded_counts.items()):
        label = reason.replace("_", " ")
        noun = "train(s)" if mode == "train" else "bus(es)"
        group_notes.append(f"Excluded {count} {label} {noun}.")

    if recommended is None and any(d["status"] == "missed" for d in ordered):
        if walk_min_display >= 10:
            group_notes.append(
                f"All predicted departures arrive before your {_fmt_min(walk_min_display)} walk "
                "(CTA typically predicts 15-30 min ahead); check back closer to departure."
            )
        else:
            group_notes.append("All predicted departures arrive before you can reach the stop; check back shortly.")

    out: dict[str, Any] = {
        **meta,
        "action": action,
        "confidence": confidence,
        "advice": _format_advice(action, recommended, tight_option, wait_if_missed, ordered, mode),
        **({"walk_minutes": walk_min_display, "lead_minutes": lead_min_display} if include_timing else {}),
        "recommended": _strip_internal(recommended),
        "tight_option": _strip_internal(tight_option),
        "backup": _strip_internal(backup),
        "wait_if_missed_minutes": wait_if_missed,
        "departures": [_strip_internal(d) for d in ordered],
        "notes": group_notes,
    }
    return out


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


def _train_alerts(
    station: stations.Station,
    wanted_line: lines.Line | None,
    notes: list[str],
) -> list[dict[str, Any]]:
    try:
        raw = alerts.fetch_raw(active_only=True)
    except ChicagoTransitError as exc:
        notes.append(f"Alerts unavailable: {exc}")
        return []

    if wanted_line is not None:
        relevant_ids = set(wanted_line.alert_ids)
    else:
        relevant_ids = {aid for code in station.lines for aid in lines.get(code).alert_ids}

    picked: list[dict[str, Any]] = []
    for alert in raw:
        svcs = alerts._services(alert)
        line_ids = {sid for kind, sid in svcs if kind == "R"}
        scope = alerts.station_scope(alert, station)
        if scope == "station":
            if wanted_line is not None and line_ids and not (line_ids & relevant_ids):
                continue
            picked.append(_compact_alert(alert, "station"))
        elif scope == "other_station":
            continue
        elif line_ids & relevant_ids:
            picked.append(_compact_alert(alert, "line"))

    picked.sort(key=lambda a: (0 if a["scope"] == "station" else 1, -int(a["major"]), -(a["severity"] or 0), a["start"] or ""))
    return [{k: v for k, v in a.items() if k != "start"} for a in picked]


def _bus_alerts(route_ids: set[str], notes: list[str]) -> list[dict[str, Any]]:
    if not route_ids:
        return []
    try:
        raw = alerts.fetch_raw(active_only=True)
    except ChicagoTransitError as exc:
        notes.append(f"Alerts unavailable: {exc}")
        return []

    lowered = {r.lower() for r in route_ids}
    picked: list[dict[str, Any]] = []
    for alert in raw:
        svcs = alerts._services(alert)
        if any(kind == "B" and sid.lower() in lowered for kind, sid in svcs):
            picked.append(_compact_alert(alert, "bus_route"))

    picked.sort(key=lambda a: (-int(a["major"]), -(a["severity"] or 0), a["start"] or ""))
    return [{k: v for k, v in a.items() if k != "start"} for a in picked]


def _line_affected_by_ttim(group_line: str | None, matched_alerts: list[dict[str, Any]]) -> bool:
    for alert in matched_alerts:
        if not alert.get("train_tracker_affected"):
            continue
        alert_lines = alert.get("lines") or []
        if alert["scope"] == "station" and not alert_lines:
            return True
        if group_line and (
            group_line in alert_lines or (group_line == "Purple" and "Purple Express" in alert_lines)
        ):
            return True
    return False


def _resolve_train_target(
    station: str | None,
    line: str | None,
    origin_coords: tuple[float, float, str] | None,
    idx: stations.StationIndex,
    notes: list[str],
) -> tuple[stations.Station, stations.Stop | None, lines.Line | None]:
    wanted = lines.get(line) if line else None
    if station is not None:
        text = station.strip()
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
        return found, stop, wanted

    assert origin_coords is not None
    lat, lon, _ = origin_coords
    pool = idx.nearest(lat, lon, limit=max(len(idx.by_map_id), 1))
    if wanted is not None:
        pool = [(s, d) for s, d in pool if wanted.code in s.lines]
    if not pool:
        raise NotFound("No matching 'L' station found near that origin.")
    found, dist_m = pool[0]
    line_label = f"{wanted.name} Line " if wanted else ""
    notes.append(f"Picked nearest {line_label}'L' station to origin: {found.name} ({round(dist_m)} m away).")
    return found, None, wanted


def _check_feed_freshness(feed_dt: datetime | None, ref_dt: datetime, notes: list[str]) -> bool:
    if feed_dt is None:
        return False
    age_s = (ref_dt.astimezone(timezone.utc) - feed_dt.astimezone(timezone.utc)).total_seconds()
    if age_s > STALE_FEED_WARN_S:
        notes.append(
            f"CTA feed timestamp is {round(age_s / 60.0, 1):g} min behind current time; predictions may be stale."
        )
    return age_s > STALE_FEED_CONFIDENCE_S


def when_to_leave(
    station: str | None = None,
    *,
    line: str | None = None,
    bus_stop: list[str] | str | None = None,
    bus_route: list[str] | str | None = None,
    to: str | None = None,
    origin: str | None = None,
    walk_minutes: float | None = None,
    buffer_minutes: float | None = None,
    walk_speed_mps: float = DEFAULT_WALK_SPEED_MPS,
    include_alerts: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute when to leave right now to catch a CTA 'L' train or bus.

    Specify either an 'L' `station` (name, map id 4xxxx, or platform id 3xxxx), CTA `bus_stop`
    id(s), or an `origin` (which picks the nearest 'L' station, optionally filtered by `line`).
    Walk time can be passed explicitly via `walk_minutes` or estimated from `origin`.
    """
    if station is not None and not str(station).strip():
        station = None
    if line is not None and not str(line).strip():
        line = None
    if to is not None:
        to_str = str(to).strip()
        if not to_str:
            to = None
        elif not _to_tokens(to_str, strip_fillers=False):
            raise ValueError(f"Cannot read direction/destination filter {to!r}.")
        else:
            to = to_str
    if origin is not None and not str(origin).strip():
        origin = None

    parsed_bus_stops = bus.parse_ids(bus_stop, "stop id") if bus_stop is not None else []
    parsed_bus_routes = bus.parse_ids(bus_route, "route") if bus_route is not None else []
    if bus_stop is not None and not parsed_bus_stops:
        raise ValueError("Give at least one bus stop id.")

    if station is not None and parsed_bus_stops:
        raise ValueError("Give either a train station or bus_stop, not both.")
    if parsed_bus_stops and line is not None:
        raise ValueError("line applies only to 'L' stations, not bus stops.")
    if station is not None and parsed_bus_routes:
        raise ValueError("bus_route applies only to bus stops, not an 'L' station.")
    if line is not None and parsed_bus_routes:
        raise ValueError("Give either line ('L') or bus_route (bus), not both.")
    if parsed_bus_routes and not parsed_bus_stops:
        raise ValueError(
            "Give bus_stop when filtering by bus_route (find stop ids with `chicago-transit bus find` or `bus stops`)."
        )
    if station is None and not parsed_bus_stops and origin is None:
        raise ValueError("Give a station, bus_stop, or origin.")

    walk_given = (
        _validate_number(walk_minutes, "walk_minutes", min_value=0.0, max_value=MAX_WALK_MINUTES)
        if walk_minutes is not None
        else None
    )
    speed = _validate_number(
        walk_speed_mps,
        "walk_speed_mps",
        min_value=MIN_WALK_SPEED_MPS,
        max_value=MAX_WALK_SPEED_MPS,
    )
    mode = "bus" if parsed_bus_stops else "train"
    default_buf = DEFAULT_BUS_BUFFER_MIN if mode == "bus" else DEFAULT_TRAIN_BUFFER_MIN
    buf = (
        _validate_number(buffer_minutes, "buffer_minutes", min_value=0.0, max_value=MAX_BUFFER_MINUTES)
        if buffer_minutes is not None
        else default_buf
    )
    buffer_s = _ceil_seconds(buf * 60.0, "buffer_minutes")

    origin_coords = places.locate(origin) if origin is not None else None
    notes: list[str] = []
    idx = stations.index()

    if mode == "train":
        found, stop, wanted = _resolve_train_target(station, line, origin_coords, idx, notes)
        target_lat = stop.lat if stop is not None else found.lat
        target_lon = stop.lon if stop is not None else found.lon

        distance_m: int | None = None
        if origin_coords is not None:
            raw_dist = geo.distance_m(origin_coords[0], origin_coords[1], target_lat, target_lon)
            distance_m = round(raw_dist)
        else:
            raw_dist = 0.0

        if walk_given is not None:
            walk_s = _ceil_seconds(walk_given * 60.0, "walk_minutes")
            walk_min_display = round(walk_given, 4)
            lead_min_display = round(walk_given + buf, 4)
            walk_info: dict[str, Any] = {
                "minutes": walk_min_display,
                "source": "given",
                **({"distance_m": distance_m} if distance_m is not None else {}),
            }
        elif origin_coords is not None:
            walk_s = _estimate_walk_seconds(raw_dist, speed)
            walk_min_display = _ceil_tenth(walk_s / 60.0)
            lead_min_display = _ceil_tenth((walk_s + buffer_s) / 60.0)
            walk_info = {
                "minutes": walk_min_display,
                "source": "estimated",
                "distance_m": distance_m,
                "speed_mps": speed,
            }
            notes.append(
                f"Walk time is estimated from straight-line distance ({distance_m} m x {WALK_DETOUR_FACTOR} grid factor at {speed:g} m/s)."
            )
        else:
            walk_s = 0
            walk_min_display = 0.0
            lead_min_display = round(buf, 2)
            walk_info = {"minutes": 0.0, "source": "default"}
            notes.append("No walk time or origin given; assuming 0 min walk (pass walk_minutes or origin for door-to-platform timing).")

        feed = train.arrivals(stop.stop_id if stop is not None else found.map_id, line=wanted.name if wanted else None)
        matched_alerts = _train_alerts(found, wanted, notes) if include_alerts else []
        ref_dt = _resolve_now(now)
        feed_dt = _resolve_feed_time(feed.get("as_of"), ref_dt)
        feed_stale = _check_feed_freshness(feed_dt, ref_dt, notes)

        raw_deps = feed["arrivals"]
        if wanted is not None:
            raw_deps = [d for d in raw_deps if d.get("line") == wanted.name]

        if to is not None:
            filtered = [d for d in raw_deps if _matches_to(d, to, "train", idx)]
            if raw_deps and not filtered:
                seen = sorted({f"{d['line']} to {d['destination']}" if d.get("destination") else f"{d['line']} (destination unknown)" for d in raw_deps})
                notes.append(f"No upcoming trains matched to={to!r}. Currently predicted: {', '.join(seen)}.")
        else:
            filtered = raw_deps

        if not raw_deps:
            notes.append("No upcoming trains predicted right now; service may be suspended or ended for the night.")

        grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for dep in filtered:
            key = (str(dep.get("line") or "Unknown"), str(dep.get("direction") or dep.get("destination") or "Unknown"))
            grouped[key].append(_evaluate_departure(dep, ref_dt, feed_dt, walk_s, buffer_s, "train"))

        recommendations = [
            _build_group(
                {"line": grp_line, "direction": grp_dir},
                deps,
                ref_dt=ref_dt,
                feed_dt=feed_dt,
                ttim_affected=_line_affected_by_ttim(grp_line, matched_alerts),
                feed_stale=feed_stale,
                walk_min_display=walk_min_display,
                lead_min_display=lead_min_display,
                mode="train",
            )
            for (grp_line, grp_dir), deps in sorted(grouped.items())
        ]

        target: dict[str, Any] = {
            "station": found.summary(),
            **({"platform": {"stop_id": stop.stop_id, "name": stop.name}} if stop is not None else {}),
        }
        filters = {
            k: v
            for k, v in {"line": wanted.name if wanted else None, "to": to}.items()
            if v is not None
        }
        return {
            "mode": "train",
            "as_of": timeutil.iso(ref_dt),
            "feed_as_of": timeutil.iso(feed_dt),
            "target": target,
            **({"origin": {"label": origin_coords[2], "lat": round(origin_coords[0], 6), "lon": round(origin_coords[1], 6)}} if origin_coords else {}),
            "walk": walk_info,
            "buffer_minutes": round(buf, 2),
            "lead_minutes": lead_min_display,
            "filters": filters,
            "recommendations": recommendations,
            "alerts": matched_alerts,
            "notes": notes,
        }

    # -- bus mode -------------------------------------------------------------------------------
    gtfs_by_id: dict[str, dict[str, Any]] = {}
    if gtfs.available():
        gtfs_by_id = {row["stop_id"]: row for row in gtfs.bus_stops()}

    # Maps stop_id -> (walk_seconds, walk_min_display, lead_min_display, distance_m)
    per_stop_walk: dict[str, tuple[int, float, float, int | None]] = {}
    if walk_given is not None:
        walk_s_uniform = _ceil_seconds(walk_given * 60.0, "walk_minutes")
        walk_min_uniform = round(walk_given, 4)
        lead_min_uniform = round(walk_given + buf, 4)
        for sid in parsed_bus_stops:
            dist_val: int | None = None
            if origin_coords is not None and sid in gtfs_by_id:
                row = gtfs_by_id[sid]
                dist_val = round(geo.distance_m(origin_coords[0], origin_coords[1], row["lat"], row["lon"]))
            per_stop_walk[sid] = (walk_s_uniform, walk_min_uniform, lead_min_uniform, dist_val)
        walk_info = {
            "minutes": walk_min_uniform,
            "source": "given",
            **(
                {"distance_m": per_stop_walk[parsed_bus_stops[0]][3]}
                if len(parsed_bus_stops) == 1 and per_stop_walk[parsed_bus_stops[0]][3] is not None
                else {}
            ),
        }
        lead_minutes: float | None = lead_min_uniform
        varying_walk = False
    elif origin_coords is not None:
        if not gtfs_by_id:
            raise NotFound(
                "Cannot estimate walk time to bus stop(s) without synced GTFS coordinates. "
                "Pass walk_minutes, or run `chicago-transit sync --gtfs` once."
            )
        missing = [sid for sid in parsed_bus_stops if sid not in gtfs_by_id]
        if missing:
            raise NotFound(
                f"Bus stop(s) {', '.join(missing)} have no coordinates in local GTFS; pass walk_minutes."
            )
        for sid in parsed_bus_stops:
            row = gtfs_by_id[sid]
            raw_dist = geo.distance_m(origin_coords[0], origin_coords[1], row["lat"], row["lon"])
            w_s = _estimate_walk_seconds(raw_dist, speed)
            per_stop_walk[sid] = (w_s, _ceil_tenth(w_s / 60.0), _ceil_tenth((w_s + buffer_s) / 60.0), round(raw_dist))
        if len(parsed_bus_stops) == 1:
            _, w_min, l_min, d_m = per_stop_walk[parsed_bus_stops[0]]
            walk_info = {"minutes": w_min, "source": "estimated", "distance_m": d_m, "speed_mps": speed}
            lead_minutes = l_min
            varying_walk = False
            notes.append(
                f"Walk time is estimated from straight-line distance ({d_m} m x {WALK_DETOUR_FACTOR} grid factor at {speed:g} m/s)."
            )
        else:
            walk_info = {
                "minutes": None,
                "source": "estimated",
                "speed_mps": speed,
                "by_stop": {sid: {"minutes": w_min, "distance_m": d_m} for sid, (_, w_min, _, d_m) in per_stop_walk.items()},
            }
            lead_minutes = None
            varying_walk = True
            notes.append(
                f"Walk time per stop is estimated from straight-line distance (x {WALK_DETOUR_FACTOR} grid factor at {speed:g} m/s)."
            )
    else:
        lead_min_default = round(buf, 2)
        for sid in parsed_bus_stops:
            per_stop_walk[sid] = (0, 0.0, lead_min_default, None)
        walk_info = {"minutes": 0.0, "source": "default"}
        lead_minutes = lead_min_default
        varying_walk = False
        notes.append("No walk time or origin given; assuming 0 min walk (pass walk_minutes or origin for door-to-curb timing).")

    feed = bus.predictions(parsed_bus_stops, routes=parsed_bus_routes or None)
    raw_deps = feed["predictions"]
    if parsed_bus_routes:
        wanted_routes = {r.lower() for r in parsed_bus_routes}
        raw_deps = [d for d in raw_deps if str(d.get("route") or "").lower() in wanted_routes]

    alert_routes = set(parsed_bus_routes) | {str(p["route"]) for p in raw_deps if p.get("route")}
    matched_alerts = _bus_alerts(alert_routes, notes) if include_alerts else []
    ref_dt = _resolve_now(now)
    row_feed_dts = [
        dt
        for p in feed["predictions"]
        if (dt := _resolve_feed_time(p.get("predicted_at"), ref_dt)) is not None
    ]
    feed_dt: datetime | None = (
        max(row_feed_dts, key=lambda d: d.astimezone(timezone.utc)) if row_feed_dts else None
    )
    feed_stale = _check_feed_freshness(feed_dt, ref_dt, notes)

    for n in feed.get("notes") or []:
        if "prediction(s) are canceled" not in n:
            notes.append(n)

    if to is not None:
        filtered = [d for d in raw_deps if _matches_to(d, to, "bus", idx)]
        if raw_deps and not filtered:
            seen = sorted({f"#{d.get('route') or '?'} {d.get('direction') or ''} ({d.get('destination') or '?'})".strip() for d in raw_deps})
            notes.append(f"No upcoming buses matched to={to!r}. Currently predicted: {', '.join(seen)}.")
    else:
        filtered = raw_deps

    if not raw_deps and not any("no arrival" in n.lower() or "no service" in n.lower() for n in notes):
        notes.append("No upcoming buses predicted right now.")

    requested_stops = set(parsed_bus_stops)
    stop_names: dict[str, str] = {}
    for sid in parsed_bus_stops:
        if sid in gtfs_by_id:
            stop_names[sid] = gtfs_by_id[sid]["name"]
    for p in raw_deps:
        sid = str(p.get("stop_id") or "").strip()
        if sid in requested_stops and p.get("stop"):
            stop_names[sid] = str(p["stop"])

    grouped_bus: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    missing_stop_rows = 0
    unexpected_stop_rows = 0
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

        w_s, _, _, _ = per_stop_walk[sid]
        key = (
            str(dep.get("route") or "Unknown"),
            str(dep.get("direction") or dep.get("destination") or "Unknown"),
            sid,
        )
        grouped_bus[key].append(_evaluate_departure(dep, ref_dt, feed_dt, w_s, buffer_s, "bus"))

    if missing_stop_rows:
        notes.append(f"Ignored {missing_stop_rows} bus prediction(s) missing stop_id on a multi-stop query.")
    if unexpected_stop_rows:
        notes.append(f"Ignored {unexpected_stop_rows} bus prediction(s) for unrequested stop id(s).")

    recommendations = []
    for (grp_route, grp_dir, sid), deps in sorted(grouped_bus.items()):
        _, w_min, l_min, _ = per_stop_walk[sid]
        meta: dict[str, Any] = {"route": grp_route, "direction": grp_dir, "stop_id": sid}
        if sid in stop_names:
            meta["stop"] = stop_names[sid]
        recommendations.append(
            _build_group(
                meta,
                deps,
                ref_dt=ref_dt,
                feed_dt=feed_dt,
                ttim_affected=False,
                feed_stale=feed_stale,
                walk_min_display=w_min,
                lead_min_display=l_min,
                mode="bus",
                include_timing=varying_walk,
            )
        )

    stops_summary = []
    for sid in parsed_bus_stops:
        _, w_min, _, d_m = per_stop_walk[sid]
        entry: dict[str, Any] = {"stop_id": sid}
        if sid in stop_names:
            entry["name"] = stop_names[sid]
        if d_m is not None:
            entry["distance_m"] = d_m
        if varying_walk:
            entry["walk_minutes"] = w_min
        stops_summary.append(entry)

    filters = {
        k: v
        for k, v in {"bus_routes": parsed_bus_routes or None, "to": to}.items()
        if v is not None
    }
    return {
        "mode": "bus",
        "as_of": timeutil.iso(ref_dt),
        "feed_as_of": timeutil.iso(feed_dt),
        "target": {"stops": stops_summary},
        **({"origin": {"label": origin_coords[2], "lat": round(origin_coords[0], 6), "lon": round(origin_coords[1], 6)}} if origin_coords else {}),
        "walk": walk_info,
        "buffer_minutes": round(buf, 2),
        **({"lead_minutes": lead_minutes} if lead_minutes is not None else {}),
        "filters": filters,
        "recommendations": recommendations,
        "alerts": matched_alerts,
        "notes": notes,
    }
