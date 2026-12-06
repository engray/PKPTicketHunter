"""Typed views of the Koleo API responses that the hunter actually uses."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import IntEnum, StrEnum
from typing import Any


class SeatState(StrEnum):
    FREE = "FREE"
    RESERVED = "RESERVED"
    BLOCKED = "BLOCKED"


class SpecialZone(StrEnum):
    """Seats reserved for entitled passengers. Values are Koleo's icon names."""

    CHILD = "child"
    REDUCED_MOBILITY = "person_with_reduced_mobility"
    WHEELCHAIR = "wheelchair"
    WHEELCHAIR_GUARDIAN = "guardian"
    BIKE = "bike"
    OTHER = "other"  # any zone we do not know yet - never offered

    @property
    def label(self) -> str:
        return _SPECIAL_ZONE_LABELS[self]

    @classmethod
    def from_icon(cls, icon: str | None) -> SpecialZone | None:
        if icon == "quiet":  # the quiet zone is open to everyone
            return None
        try:
            return cls(icon)
        except ValueError:
            return cls.OTHER


_SPECIAL_ZONE_LABELS = {
    SpecialZone.CHILD: "dla podróżnych z dzieckiem",
    SpecialZone.REDUCED_MOBILITY: "dla osoby z niepełnosprawnością",
    SpecialZone.WHEELCHAIR: "dla osoby na wózku",
    SpecialZone.WHEELCHAIR_GUARDIAN: "dla opiekuna osoby na wózku",
    SpecialZone.BIKE: "z rowerem",
    SpecialZone.OTHER: "miejsce specjalne",
}


class SeatPlacement(IntEnum):
    WINDOW = 1
    AISLE = 2
    MIDDLE = 7

    @property
    def label(self) -> str:
        return {SeatPlacement.WINDOW: "okno", SeatPlacement.AISLE: "korytarz", SeatPlacement.MIDDLE: "środek"}[self]

    @classmethod
    def from_api(cls, placement_id: int | None) -> SeatPlacement | None:
        try:
            return cls(placement_id) if placement_id is not None else None
        except ValueError:  # placement types we do not know yet are simply not shown
            return None


@dataclass(frozen=True)
class Station:
    id: int
    name: str
    slug: str
    popularity: int = 0

    @classmethod
    def from_api(cls, payload: dict[str, Any]) -> Station:
        return cls(
            id=payload["id"],
            name=payload["name"],
            slug=payload["name_slug"],
            popularity=payload.get("hits") or 0,
        )


@dataclass(frozen=True)
class TrainLeg:
    train_nr: int
    full_name: str
    brand_id: int
    departure: datetime
    arrival: datetime

    @classmethod
    def from_api(cls, payload: dict[str, Any]) -> TrainLeg:
        return cls(
            train_nr=payload["train_nr"],
            full_name=(payload.get("train_full_name") or str(payload["train_nr"])).strip(),
            brand_id=payload["brand_id"],
            departure=datetime.fromisoformat(payload["departure"]),
            arrival=datetime.fromisoformat(payload["arrival"]),
        )


@dataclass(frozen=True)
class Connection:
    id: int
    departure: datetime
    arrival: datetime
    travel_minutes: int
    changes: int
    purchasable: bool
    legs: tuple[TrainLeg, ...]

    @classmethod
    def from_api(cls, payload: dict[str, Any]) -> Connection:
        return cls(
            id=payload["id"],
            departure=datetime.fromisoformat(payload["departure"]),
            arrival=datetime.fromisoformat(payload["arrival"]),
            travel_minutes=payload["travel_time"],
            changes=payload["changes"],
            purchasable=payload.get("purchasable", True),
            legs=tuple(TrainLeg.from_api(train) for train in payload["trains"]),
        )

    @property
    def key(self) -> str:
        """Identifier that stays stable between searches (Koleo connection ids may change)."""
        train_numbers = "+".join(str(leg.train_nr) for leg in self.legs)
        return f"{self.departure.isoformat()}|{train_numbers}"

    @property
    def train_numbers(self) -> tuple[int, ...]:
        return tuple(leg.train_nr for leg in self.legs)


@dataclass(frozen=True)
class SeatPosition:
    """Where a seat is drawn on Koleo's carriage plan (top view, arbitrary units)."""

    x: int
    y: int
    # Vertical distance between two seats on the same bench in this carriage; a bigger gap is an aisle.
    bench_pitch: int


@dataclass(frozen=True)
class CarriageLayout:
    carriage_type_id: int
    positions: dict[str, SeatPosition]
    image_key: str | None = None

    @classmethod
    def from_api(cls, payload: dict[str, Any]) -> CarriageLayout:
        # Some catalogue entries lack coordinates; those seats simply stay without a position.
        coordinates = {
            str(seat["nr"]): (seat["x"], seat["y"])
            for seat in payload.get("seats", [])
            if seat.get("x") is not None and seat.get("y") is not None
        }
        bench_pitch = _smallest_vertical_gap(list(coordinates.values()))
        return cls(
            carriage_type_id=payload["id"],
            positions={nr: SeatPosition(x, y, bench_pitch) for nr, (x, y) in coordinates.items()},
            image_key=payload.get("image_key"),
        )


# Seats whose x differs by at most this much are drawn in the same column.
SAME_LINE_TOLERANCE = 10


def _smallest_vertical_gap(coordinates: list[tuple[int, int]]) -> int:
    gaps = [
        abs(y1 - y2)
        for index, (x1, y1) in enumerate(coordinates)
        for x2, y2 in coordinates[index + 1 :]
        if abs(x1 - x2) <= SAME_LINE_TOLERANCE and y1 != y2
    ]
    return min(gaps, default=0)


@dataclass(frozen=True)
class Seat:
    carriage_nr: str
    seat_nr: str
    state: SeatState
    special_zone: SpecialZone | None = None  # None = ordinary seat anyone can book
    placement: SeatPlacement | None = None
    position: SeatPosition | None = None  # None when the carriage plan is unknown

    @property
    def key(self) -> str:
        return f"{self.carriage_nr}/{self.seat_nr}"

    @property
    def group_key(self) -> tuple[str, str]:
        """Seats sharing all digits but the last sit in the same compartment or row on PKP Intercity."""
        return self.carriage_nr, self.seat_nr[:-1]

    @property
    def label(self) -> str:
        """'73 (środek)', '21 (korytarz, dla podróżnych z dzieckiem)'."""
        details = [part.label for part in (self.placement, self.special_zone) if part]
        return f"{self.seat_nr} ({', '.join(details)})" if details else self.seat_nr


@dataclass(frozen=True)
class SeatMap:
    seats: tuple[Seat, ...]
    carriage_image_keys: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_api(cls, payload: dict[str, Any]) -> SeatMap:
        zone_by_type_id = {
            special_type["id"]: SpecialZone.from_icon(special_type.get("icon"))
            for special_type in payload.get("special_compartment_types", [])
        }
        seats = tuple(
            Seat(
                carriage_nr=str(seat["carriage_nr"]),
                seat_nr=str(seat["seat_nr"]),
                state=SeatState(seat["state"]),
                special_zone=_special_zone(seat.get("special_compartment_type_id"), zone_by_type_id),
                placement=SeatPlacement.from_api(seat.get("placement_id")),
            )
            for seat in payload.get("seats", [])
        )
        return cls(seats=seats)

    def with_layouts(self, layouts_by_carriage: dict[str, CarriageLayout]) -> SeatMap:
        """Attach plan positions and carriage image keys where the carriage layout is known."""

        def locate(seat: Seat) -> Seat:
            layout = layouts_by_carriage.get(seat.carriage_nr)
            position = layout.positions.get(seat.seat_nr) if layout else None
            return replace(seat, position=position) if position else seat

        image_keys = {
            carriage_nr: layout.image_key for carriage_nr, layout in layouts_by_carriage.items() if layout.image_key
        }
        return replace(
            self,
            seats=tuple(locate(seat) for seat in self.seats),
            carriage_image_keys={**self.carriage_image_keys, **image_keys},
        )

    def free_seats(self, allowed_zones: frozenset[SpecialZone] = frozenset()) -> list[Seat]:
        """Free seats an ordinary passenger may book, plus special ones the passenger is entitled to."""
        return [
            seat
            for seat in self.seats
            if seat.state is SeatState.FREE and (seat.special_zone is None or seat.special_zone in allowed_zones)
        ]


def _special_zone(type_id: int | None, zone_by_type_id: dict[int, SpecialZone | None]) -> SpecialZone | None:
    if not type_id:
        return None
    # A type missing from the response's legend is treated as restricted, never as an ordinary seat.
    return zone_by_type_id.get(type_id, SpecialZone.OTHER)
