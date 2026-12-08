"""CTA 'L' rail network topology, official free transfers, and inter-station run times.

Station map_ids match the bundled Data Portal 'L' stop list (`data/l_stops.json`). Every
service direction is modeled as a separate directed service so trains never make mid-line
U-turns and Loop-turning lines (Brown, Orange, Pink, Purple Express) accurately enter the
Loop in their real direction (Outer Loop for Brown; Inner Loop for Orange, Pink, Purple
Express) and exit onto their outbound trunk without re-entering the Loop.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from chicago_transit import geo, gtfs, stations, timeutil

# Ordered station map_ids for each CTA 'L' trunk / branch.
RED_LINE: tuple[str, ...] = (
    "40900", "41190", "40100", "41300", "40760", "40880", "41380", "40340",
    "41200", "40770", "40540", "40080", "41420", "41320", "41220", "40650",
    "40630", "41450", "40330", "41660", "41090", "40560", "41490", "41400",
    "41000", "40190", "41230", "41170", "40910", "40990", "40240", "41430",
    "40450",
)
BLUE_LINE: tuple[str, ...] = (
    "40890", "40820", "40230", "40750", "41280", "41330", "40550", "41240",
    "40060", "41020", "40570", "40670", "40590", "40320", "41410", "40490",
    "40380", "40370", "40790", "40070", "41340", "40430", "40350", "40470",
    "40810", "40220", "40250", "40920", "40970", "40010", "40180", "40980",
    "40390",
)
BROWN_TRUNK: tuple[str, ...] = (
    "41290", "41180", "40870", "41010", "41480", "40090", "41500", "41460",
    "41440", "41310", "40360", "41320", "41210", "40530", "41220", "40660",
    "40800", "40710", "40460",
)
# Outer Loop (counterclockwise) starting and ending at Merchandise Mart (40460).
BROWN_LOOP: tuple[str, ...] = (
    "40460", "40730", "40040", "40160", "40850", "40680", "41700", "40260",
    "40380", "40460",
)
GREEN_TRUNK: tuple[str, ...] = (
    "40020", "41350", "40610", "41260", "40280", "40700", "40480", "40030",
    "41670", "41070", "41360", "41710", "40170", "41510", "41160", "40380",
    "40260", "41700", "40680", "41400", "41690", "41120", "40300", "41270",
    "41080", "40130", "40510",
)
GREEN_ASHLAND: tuple[str, ...] = ("40510", "40940", "40290")
GREEN_COTTAGE: tuple[str, ...] = ("40510", "41140", "40720")
ORANGE_TRUNK: tuple[str, ...] = (
    "40930", "40960", "41150", "40310", "40120", "41060", "41130", "41400",
)
# Inner Loop (clockwise) starting and ending at Roosevelt (41400).
ORANGE_LOOP: tuple[str, ...] = (
    "41400", "40850", "40160", "40040", "40730", "40380", "40260", "41700",
    "40680", "41400",
)
PINK_TRUNK: tuple[str, ...] = (
    "40580", "40420", "40600", "40150", "40780", "41040", "40440", "40740",
    "40210", "40830", "41030", "40170", "41510", "41160",
)
# Inner Loop (clockwise) starting and ending at Clinton (41160).
PINK_LOOP: tuple[str, ...] = (
    "41160", "40380", "40260", "41700", "40680", "40850", "40160", "40040",
    "40730", "41160",
)
PURPLE_SHUTTLE: tuple[str, ...] = (
    "41050", "41250", "40400", "40520", "40050", "40690", "40270", "40840",
    "40900",
)
PURPLE_EXPRESS_TRUNK: tuple[str, ...] = (
    *PURPLE_SHUTTLE,
    "40540", "41320", "41210", "40530", "41220", "40660", "40800", "40710",
    "40460",
)
# Inner Loop (clockwise) starting and ending at Merchandise Mart (40460).
PURPLE_LOOP: tuple[str, ...] = (
    "40460", "40380", "40260", "41700", "40680", "40850", "40160", "40040",
    "40730", "40460",
)
YELLOW_LINE: tuple[str, ...] = ("40140", "41680", "40900")

# Cross-platform same-station transfers with minimal walking time.
CROSS_PLATFORM_STATIONS: frozenset[str] = frozenset({"41320", "41220", "40900", "40540"})

# Official CTA downtown walking transfers between distinct map_ids: (a, b, walk_min, label, free).
WALK_TRANSFERS: tuple[tuple[str, str, float, str, bool], ...] = (
    ("40560", "40070", 2.5, "Jackson underground transfer tunnel", True),
    ("41660", "40370", 3.5, "Lake/Washington Pedway transfer", True),
    ("41660", "40260", 2.5, "Lake to State/Lake free street transfer", True),
    ("40560", "40850", 3.0, "Jackson to Harold Washington Library free transfer", True),
    ("40070", "40850", 3.0, "Jackson to Harold Washington Library free transfer", True),
    ("40370", "41700", 4.0, "Washington Blue to Washington/Wabash walk", False),
)

# Metra downtown terminal <-> nearby CTA 'L' stations: (metra_stop_id, l_map_id, walk_min).
METRA_L_LINKS: tuple[tuple[str, str, float], ...] = (
    ("CUS", "40430", 3.5),        # Union Station <-> Clinton (Blue)
    ("CUS", "40040", 5.0),        # Union Station <-> Quincy/Wells (Loop)
    ("OTC", "41160", 2.5),        # Ogilvie <-> Clinton (Green/Pink)
    ("OTC", "40730", 5.5),        # Ogilvie <-> Washington/Wells (Loop)
    ("MILLENNIUM", "41700", 4.0), # Millennium <-> Washington/Wabash (Loop/Green)
    ("MILLENNIUM", "41660", 4.5), # Millennium <-> Lake (Red)
    ("LSS", "41340", 1.5),        # LaSalle St <-> LaSalle (Blue)
    ("LSS", "40160", 2.0),        # LaSalle St <-> LaSalle/Van Buren (Loop)
)

# Typical off-peak / average CTA headways (minutes) when live data is unavailable.
DEFAULT_LINE_HEADWAY_MIN: dict[str, float] = {
    "Red": 7.0, "Blue": 8.0, "Brn": 8.5, "G": 9.0,
    "Org": 9.0, "P": 10.0, "Pink": 10.0, "Y": 12.0,
}


@dataclass(frozen=True)
class RailEdge:
    src: str
    dst: str
    service: str        # directed service key entering src (e.g. "Red:S", "Brn:in")
    next_service: str   # directed service key after arriving at dst (differs on Loop exit)
    line_code: str      # CTA line code ("Red", "Blue", "Brn", "G", "Org", "P", "Pink", "Y")
    direction: str      # human direction label, e.g. "O'Hare-bound", "Outer Loop"
    dest_hint: str      # Train Tracker destination / match hint
    seconds: int
    source: str         # "gtfs" or "estimated"
    rush_only: bool = False


def is_purple_express_hours(dt: datetime) -> bool:
    """Purple Line Express runs weekday rush hours (roughly 06:00-10:15 and 15:00-19:30 Chicago time)."""
    local = dt.astimezone(timeutil.CHICAGO)
    if local.weekday() >= 5:
        return False
    mins = local.hour * 60 + local.minute
    return (6 * 60 <= mins <= 10 * 60 + 15) or (15 * 60 <= mins <= 19 * 60 + 30)


def segment_seconds(
    line_code: str,
    src: str,
    dst: str,
    idx: stations.StationIndex,
    gtfs_times: dict[str, int],
    loop_ids: frozenset[str],
) -> tuple[int, str]:
    """Return (seconds, source) for riding directly from src to dst on line_code."""
    key = f"{line_code}:{src}:{dst}"
    if key in gtfs_times:
        return gtfs_times[key], "gtfs"
    rev_key = f"{line_code}:{dst}:{src}"
    if rev_key in gtfs_times and not (src in loop_ids and dst in loop_ids):
        return gtfs_times[rev_key], "gtfs"
    sa, sb = idx.by_map_id.get(src), idx.by_map_id.get(dst)
    if sa is None or sb is None:
        return 120, "estimated"
    dist_m = geo.distance_m(sa.lat, sa.lon, sb.lat, sb.lon)
    sec = (70.0 + dist_m / 7.5) if (src in loop_ids and dst in loop_ids) else (48.0 + dist_m / 14.0)
    return max(60, int(round(sec))), "estimated"


def build_edges(
    idx: stations.StationIndex | None = None,
    *,
    include_purple_express: bool = False,
) -> dict[str, list[RailEdge]]:
    """Build adjacency map {map_id: [RailEdge, ...]} for the CTA 'L' network."""
    st_idx = idx or stations.index()
    gtfs_times = gtfs.rail_times()
    loop_ids = frozenset(s.map_id for s in st_idx.loop_elevated())
    all_edges: list[RailEdge] = []

    def add_bidir(
        seq: tuple[str, ...], code: str, fwd_svc: str, rev_svc: str,
        fwd_dir: str, fwd_dest: str, rev_dir: str, rev_dest: str, *, rush_only: bool = False,
    ) -> None:
        for a, b in zip(seq, seq[1:]):
            sf, src_f = segment_seconds(code, a, b, st_idx, gtfs_times, loop_ids)
            sr, src_r = segment_seconds(code, b, a, st_idx, gtfs_times, loop_ids)
            all_edges.append(RailEdge(a, b, fwd_svc, fwd_svc, code, fwd_dir, fwd_dest, sf, src_f, rush_only=rush_only))
            all_edges.append(RailEdge(b, a, rev_svc, rev_svc, code, rev_dir, rev_dest, sr, src_r, rush_only=rush_only))

    def add_loop(
        trunk: tuple[str, ...], ring: tuple[str, ...], code: str,
        in_svc: str, out_svc: str, in_dir: str, loop_dir: str, out_dir: str, out_dest: str, *, rush_only: bool = False,
    ) -> None:
        add_bidir(trunk, code, in_svc, out_svc, in_dir, "Loop", out_dir, out_dest, rush_only=rush_only)
        for i, (a, b) in enumerate(zip(ring, ring[1:])):
            sec, src = segment_seconds(code, a, b, st_idx, gtfs_times, loop_ids)
            exiting = i == len(ring) - 2
            all_edges.append(RailEdge(
                a, b, in_svc, out_svc if exiting else in_svc, code,
                out_dir if exiting else loop_dir, out_dest if exiting else loop_dir, sec, src, rush_only=rush_only,
            ))

    add_bidir(RED_LINE, "Red", "Red:S", "Red:N", "95th/Dan Ryan-bound", "95th/Dan Ryan", "Howard-bound", "Howard")
    add_bidir(BLUE_LINE, "Blue", "Blue:FP", "Blue:OH", "Forest Park-bound", "Forest Park", "O'Hare-bound", "O'Hare")
    add_loop(BROWN_TRUNK, BROWN_LOOP, "Brn", "Brn:in", "Brn:out", "Loop-bound", "Outer Loop", "Kimball-bound", "Kimball")
    add_bidir((*GREEN_TRUNK, *GREEN_ASHLAND[1:]), "G", "G:ASH:S", "G:ASH:N", "Ashland/63rd-bound", "Ashland/63rd", "Harlem/Lake-bound", "Harlem/Lake")
    add_bidir((*GREEN_TRUNK, *GREEN_COTTAGE[1:]), "G", "G:CG:S", "G:CG:N", "Cottage Grove-bound", "Cottage Grove", "Harlem/Lake-bound", "Harlem/Lake")
    add_loop(ORANGE_TRUNK, ORANGE_LOOP, "Org", "Org:in", "Org:out", "Loop-bound", "Inner Loop", "Midway-bound", "Midway")
    add_loop(PINK_TRUNK, PINK_LOOP, "Pink", "Pink:in", "Pink:out", "Loop-bound", "Inner Loop", "54th/Cermak-bound", "54th/Cermak")
    if include_purple_express:
        add_loop(PURPLE_EXPRESS_TRUNK, PURPLE_LOOP, "P", "P:EXP:in", "P:EXP:out", "Loop-bound (Express)", "Inner Loop", "Linden-bound", "Linden", rush_only=True)
    else:
        add_bidir(PURPLE_SHUTTLE, "P", "P:S", "P:N", "Howard-bound", "Howard", "Linden-bound", "Linden")
    add_bidir(YELLOW_LINE, "Y", "Y:S", "Y:N", "Howard-bound", "Howard", "Skokie-bound", "Skokie")

    adj: dict[str, list[RailEdge]] = {}
    for edge in all_edges:
        if edge.src in st_idx.by_map_id and edge.dst in st_idx.by_map_id:
            adj.setdefault(edge.src, []).append(edge)
    return adj


def walk_transfers_map() -> dict[str, list[tuple[str, float, str, bool]]]:
    """Bidirectional map of downtown walking transfers between distinct 'L' map_ids."""
    out: dict[str, list[tuple[str, float, str, bool]]] = {}
    for a, b, mins, label, free in WALK_TRANSFERS:
        out.setdefault(a, []).append((b, mins, label, free))
        out.setdefault(b, []).append((a, mins, label, free))
    return out


def all_graph_station_ids() -> set[str]:
    """Every map_id referenced by the 'L' topology (useful for sanity checks/tests)."""
    seqs = (
        RED_LINE, BLUE_LINE, BROWN_TRUNK, BROWN_LOOP, GREEN_TRUNK, GREEN_ASHLAND, GREEN_COTTAGE,
        ORANGE_TRUNK, ORANGE_LOOP, PINK_TRUNK, PINK_LOOP, PURPLE_EXPRESS_TRUNK, PURPLE_LOOP, YELLOW_LINE,
    )
    return {mid for seq in seqs for mid in seq}
