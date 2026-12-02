"""CTA 'L' line metadata. Codes and direction meanings come from the Train Tracker API docs
(Appendix A and C, https://www.transitchicago.com/developers/ttdocs/, checked 2026-11-30)."""

from __future__ import annotations

import re
from dataclasses import dataclass

from chicago_transit.errors import NotFound


@dataclass(frozen=True)
class Line:
    code: str  # Train Tracker arrivals "rt" and Customer Alerts route id
    name: str
    positions_id: str  # ttpositions.aspx route name
    portal_column: str  # column in the Data Portal 'L' stops dataset
    color: str
    direction_1: str  # meaning of trDr=1
    direction_5: str  # meaning of trDr=5
    alert_ids: tuple[str, ...]
    aliases: tuple[str, ...] = ()

    def direction(self, tr_dr: object) -> str | None:
        value = str(tr_dr).strip() if tr_dr is not None else ""
        if value == "1":
            return self.direction_1
        if value == "5":
            return self.direction_5
        return None


LINES: tuple[Line, ...] = (
    Line("Red", "Red", "red", "red", "#c60c30", "Howard-bound", "95th/Dan Ryan-bound", ("Red",)),
    Line("Blue", "Blue", "blue", "blue", "#00a1de", "O'Hare-bound", "Forest Park-bound", ("Blue",)),
    Line("Brn", "Brown", "brn", "brn", "#62361b", "Kimball-bound", "Loop-bound", ("Brn",)),
    Line(
        "G", "Green", "g", "g", "#009b3a", "Harlem/Lake-bound",
        "Ashland/63rd- or Cottage Grove-bound", ("G",),
    ),
    Line("Org", "Orange", "org", "o", "#f9461c", "Loop-bound", "Midway-bound", ("Org",), ("o",)),
    Line(
        "P", "Purple", "p", "p", "#522398", "Linden-bound", "Howard- or Loop-bound", ("P", "Pexp"),
        ("pexp", "purple express"),
    ),
    Line("Pink", "Pink", "pink", "pnk", "#e27ea6", "Loop-bound", "54th/Cermak-bound", ("Pink",), ("pnk",)),
    Line("Y", "Yellow", "y", "y", "#f9e300", "Skokie-bound", "Howard-bound", ("Y",), ("skokie swift",)),
)

_LOOKUP: dict[str, Line] = {}
for _line in LINES:
    for _key in (_line.code, _line.name, _line.positions_id, _line.portal_column, *_line.alert_ids, *_line.aliases):
        _LOOKUP[_key.lower()] = _line
    _LOOKUP[f"{_line.name.lower()} line"] = _line

LINE_WORDS = frozenset(k for k in _LOOKUP if " " not in k and len(k) > 1 and k not in {"o", "p", "g", "y"})


def find(value: str | None) -> Line | None:
    if value is None:
        return None
    key = re.sub(r"\s+", " ", value.strip().lower())
    return _LOOKUP.get(key)


def get(value: str) -> Line:
    line = find(value)
    if line is None:
        valid = ", ".join(line.name for line in LINES)
        raise NotFound(f"Unknown 'L' line {value!r}. Use one of: {valid}.")
    return line


def parse_many(values: list[str] | str | None) -> list[Line]:
    """Accept ["brown", "red"], "brown,red" or None (all lines)."""
    if values is None:
        return list(LINES)
    if isinstance(values, str):
        values = [values]
    out: list[Line] = []
    for chunk in values:
        for part in chunk.split(","):
            if part.strip():
                line = get(part)
                if line not in out:
                    out.append(line)
    return out or list(LINES)


LOOP_LINES = frozenset({"Brn", "G", "Org", "P", "Pink"})
"""Lines whose trains use the elevated Loop tracks."""

SUBWAY_LINES = frozenset({"Red", "Blue"})
"""Lines that cross downtown in the State Street and Dearborn/Milwaukee subways."""
