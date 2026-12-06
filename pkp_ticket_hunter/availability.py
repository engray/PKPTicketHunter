"""Decide whether a train has enough free seats for a group, honouring the seating preference."""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass, replace

from pkp_ticket_hunter.koleo.brands import brand_label
from pkp_ticket_hunter.koleo.models import SAME_LINE_TOLERANCE, Connection, Seat, SeatMap, SeatState
from pkp_ticket_hunter.watches import SeatingPreference

logger = logging.getLogger(__name__)

# A gap up to this many bench pitches still counts as the same bench; the aisle is roughly twice as wide.
MAX_BENCH_GAP_RATIO = 1.5

# ED250 Pendolino (EIP) bar carriages (car 3, and car 13 in double traction) permanently reserve
# six 2nd-class seats for the conductor crew ("do dyspozycji drużyny konduktorskiej").
# Koleo's /seats_availability endpoint reports them as ordinary FREE seats with no distinguishing flag,
# while PKP Intercity rejects booking them at reservation time with HTTP 422.
EIP_BRAND_LABEL = "EIP"
ED250_BAR_CARRIAGE_NUMBERS: frozenset[str] = frozenset({"3", "13"})
ED250_BAR_CARRIAGE_IMAGE_KEY = "IC-ED250c"
ED250_CREW_SEAT_NUMBERS: frozenset[str] = frozenset({"14", "16", "21", "23", "25", "27"})
# Structural fallback bounds when /train_composition is unavailable:
# IC-ED250c has 18 seats numbered up to 37; standard replacement coaches have 54-80 seats
# (and even small IC combo/1st-class coaches have 27+ seats numbered up to 56+).
ED250_BAR_CARRIAGE_MAX_SEATS = 24
ED250_BAR_CARRIAGE_MAX_SEAT_NR = 40

Adjacency = Callable[[Seat, Seat], bool]


@dataclass(frozen=True)
class SeatOffer:
    """Seats on one train leg that satisfy the watch."""

    train_nr: int
    travel_class: int | None  # None for legs without compulsory reservation
    free_seat_count: int
    suggested_seats: tuple[Seat, ...]

    @property
    def needs_reservation(self) -> bool:
        return self.travel_class is not None


@dataclass(frozen=True)
class ConnectionStatus:
    connection: Connection
    offers: tuple[SeatOffer, ...] | None  # None = not enough seats on at least one leg (or check failed)
    check_failed: bool = False  # Koleo error while checking; availability unknown

    @property
    def is_available(self) -> bool:
        return self.offers is not None


def _seat_sort_key(seat: Seat) -> tuple[int, str, int, str]:
    carriage = int(seat.carriage_nr) if seat.carriage_nr.isdigit() else 0
    number = int(seat.seat_nr) if seat.seat_nr.isdigit() else 0
    return carriage, seat.carriage_nr, number, seat.seat_nr


# ---------------------------------------------------------------------- neighbourhood on the carriage plan


def are_side_by_side(first: Seat, second: Seat) -> bool:
    """Same bench, next to each other. Without a known plan we fall back to the same compartment."""
    if first.carriage_nr != second.carriage_nr or first.group_key != second.group_key:
        return False
    if first.position is None or second.position is None:
        return True
    same_column = abs(first.position.x - second.position.x) <= SAME_LINE_TOLERANCE
    vertical_gap = abs(first.position.y - second.position.y)
    return same_column and 0 < vertical_gap <= first.position.bench_pitch * MAX_BENCH_GAP_RATIO


def are_facing(first: Seat, second: Seat) -> bool:
    """Opposite each other in the same compartment or seat bay."""
    if first.carriage_nr != second.carriage_nr or first.group_key != second.group_key:
        return False
    if first.position is None or second.position is None:
        return True
    return abs(first.position.y - second.position.y) <= SAME_LINE_TOLERANCE and first.position != second.position


def _side_by_side_or_facing(first: Seat, second: Seat) -> bool:
    return are_side_by_side(first, second) or are_facing(first, second)


def _connected_seats(seats: list[Seat], passengers: int, adjacent: Adjacency) -> tuple[Seat, ...] | None:
    """Find `passengers` seats forming one chain of neighbours (breadth-first search over free seats)."""
    visited: set[int] = set()
    for start in range(len(seats)):
        if start in visited:
            continue
        # Every seat in BFS order touches an earlier one, so any prefix of the order is itself connected.
        order, queue = [start], [start]
        visited.add(start)
        while queue and len(order) < passengers:
            current = queue.pop(0)
            for candidate in range(len(seats)):
                if candidate not in visited and adjacent(seats[current], seats[candidate]):
                    visited.add(candidate)
                    order.append(candidate)
                    queue.append(candidate)
        if len(order) >= passengers:
            return tuple(seats[index] for index in order[:passengers])
    return None


def _seats_from_largest_group(
    seats: Iterable[Seat], passengers: int, group_key: Callable[[Seat], Hashable]
) -> tuple[Seat, ...] | None:
    groups: dict[Hashable, list[Seat]] = defaultdict(list)
    for seat in seats:
        groups[group_key(seat)].append(seat)
    # Take seats from the group with the most free places - the roomiest compartment or carriage.
    best = max(groups.values(), key=len, default=[])
    return tuple(best[:passengers]) if len(best) >= passengers else None


# ---------------------------------------------------------------------- public API


def _is_ed250_bar_carriage(carriage_nr: str, carriage_seats: list[Seat], carriage_image_keys: dict[str, str]) -> bool:
    if carriage_nr not in ED250_BAR_CARRIAGE_NUMBERS:
        return False
    image_key = carriage_image_keys.get(carriage_nr)
    if image_key is not None:
        return image_key == ED250_BAR_CARRIAGE_IMAGE_KEY
    if len(carriage_seats) > ED250_BAR_CARRIAGE_MAX_SEATS:
        return False
    seat_numbers = {seat.seat_nr for seat in carriage_seats}
    if not ED250_CREW_SEAT_NUMBERS.issubset(seat_numbers):
        return False
    return all(nr.isdigit() and int(nr) <= ED250_BAR_CARRIAGE_MAX_SEAT_NR for nr in seat_numbers)


def filter_crew_seats(seat_map: SeatMap, *, brand_id: int, travel_class: int, train_nr: int | None = None) -> SeatMap:
    """Exclude non-bookable ED250 conductor crew seats from a 2nd-class EIP seat map.

    Run before both history recording and seat selection so Koleo's unbookable crew seats
    neither mask sold-out trains nor create phantom release transitions.
    """
    if brand_label(brand_id) != EIP_BRAND_LABEL or travel_class != 2:
        return seat_map

    seats_by_carriage: dict[str, list[Seat]] = defaultdict(list)
    for seat in seat_map.seats:
        if seat.carriage_nr in ED250_BAR_CARRIAGE_NUMBERS:
            seats_by_carriage[seat.carriage_nr].append(seat)

    bar_carriages = {
        carriage_nr
        for carriage_nr, carriage_seats in seats_by_carriage.items()
        if _is_ed250_bar_carriage(carriage_nr, carriage_seats, seat_map.carriage_image_keys)
    }
    if not bar_carriages:
        return seat_map

    kept: list[Seat] = []
    filtered_free: list[Seat] = []
    for seat in seat_map.seats:
        is_crew_seat = (
            seat.carriage_nr in bar_carriages and seat.seat_nr in ED250_CREW_SEAT_NUMBERS and seat.special_zone is None
        )
        if is_crew_seat:
            if seat.state is SeatState.FREE:
                filtered_free.append(seat)
        else:
            kept.append(seat)

    if len(kept) == len(seat_map.seats):
        return seat_map

    if filtered_free:
        train_prefix = f"Train {train_nr}: " if train_nr is not None else ""
        logger.debug(
            "%sfiltered %d non-bookable EIP crew seat(s) reported FREE (%s)",
            train_prefix,
            len(filtered_free),
            describe_seats(filtered_free),
        )
    return replace(seat_map, seats=tuple(kept))


def pick_seats(free_seats: list[Seat], passengers: int, preference: SeatingPreference) -> tuple[Seat, ...] | None:
    """Return seats for the whole group, or None when the preference cannot be met."""
    if len(free_seats) < passengers:
        return None
    seats = sorted(free_seats, key=_seat_sort_key)
    if passengers == 1 or preference is SeatingPreference.ANY:
        return tuple(seats[:passengers])
    if preference is SeatingPreference.TOGETHER:
        # Prefer a single row of neighbours; a mix with facing seats is the next best thing.
        return _connected_seats(seats, passengers, are_side_by_side) or _connected_seats(
            seats, passengers, _side_by_side_or_facing
        )
    if preference is SeatingPreference.SAME_COMPARTMENT:
        return _seats_from_largest_group(seats, passengers, lambda seat: seat.group_key)
    return _seats_from_largest_group(seats, passengers, lambda seat: seat.carriage_nr)


def describe_seats(seats: Iterable[Seat]) -> str:
    """'wagon 8: 45 (okno), 46 (korytarz); wagon 9: 12'"""
    by_carriage: dict[str, list[str]] = defaultdict(list)
    for seat in sorted(seats, key=_seat_sort_key):
        by_carriage[seat.carriage_nr].append(seat.label)
    return "; ".join(f"wagon {carriage}: {', '.join(numbers)}" for carriage, numbers in by_carriage.items())
