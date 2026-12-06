import logging

import pytest

from pkp_ticket_hunter.availability import (
    ED250_BAR_CARRIAGE_IMAGE_KEY,
    ED250_CREW_SEAT_NUMBERS,
    are_facing,
    are_side_by_side,
    describe_seats,
    filter_crew_seats,
    pick_seats,
)
from pkp_ticket_hunter.koleo.models import CarriageLayout, Seat, SeatMap, SeatPlacement, SeatState, SpecialZone
from pkp_ticket_hunter.watches import SeatingPreference


def seat(carriage: str, number: str, state: SeatState = SeatState.FREE) -> Seat:
    return Seat(carriage_nr=carriage, seat_nr=number, state=state)


def test_any_preference_takes_scattered_seats():
    free = [seat("8", "45"), seat("9", "12")]
    assert pick_seats(free, 2, SeatingPreference.ANY) == (seat("8", "45"), seat("9", "12"))


def test_not_enough_seats_returns_none():
    assert pick_seats([seat("8", "45")], 2, SeatingPreference.ANY) is None


def test_together_without_plan_falls_back_to_same_compartment():
    free = [seat("8", "45"), seat("8", "51"), seat("9", "12")]
    assert pick_seats(free, 2, SeatingPreference.TOGETHER) is None

    free.append(seat("8", "46"))
    assert pick_seats(free, 2, SeatingPreference.TOGETHER) == (seat("8", "45"), seat("8", "46"))


# Fragments of real Koleo carriage plans: {seat nr: (x, y)}.
OPEN_CARRIAGE_BAY_7 = {  # IC open carriage, aisle between y=50 and y=119
    "75": (1132, 16), "77": (1132, 50), "76": (1209, 16), "74": (1209, 50),
    "73": (1209, 119), "71": (1209, 153), "78": (1286, 119), "72": (1286, 153),
}  # fmt: skip
EIGHT_SEAT_COMPARTMENT_7 = {  # TLK compartment carriage, one bench of four per column
    "75": (984, 18), "77": (984, 52), "73": (984, 86), "71": (984, 120),
    "76": (1031, 18), "74": (1031, 52), "78": (1031, 86), "72": (1031, 120),
}  # fmt: skip


def plan_seats(plan: dict[str, tuple[int, int]], free_numbers: list[str]) -> list[Seat]:
    layout = CarriageLayout.from_api(
        {"id": 1, "seats": [{"nr": int(nr), "x": x, "y": y} for nr, (x, y) in plan.items()]}
    )
    seat_map = SeatMap(seats=tuple(seat("15", nr) for nr in free_numbers))
    return list(seat_map.with_layouts({"15": layout}).seats)


def numbers(seats) -> list[str] | None:
    return None if seats is None else [s.seat_nr for s in seats]


def test_aisle_separates_seats_in_open_carriage():
    seats = plan_seats(OPEN_CARRIAGE_BAY_7, ["74", "73"])
    assert not are_side_by_side(*seats)
    assert pick_seats(seats, 2, SeatingPreference.TOGETHER) is None
    assert numbers(pick_seats(seats, 2, SeatingPreference.SAME_COMPARTMENT)) == ["73", "74"]


def test_window_and_aisle_seat_are_side_by_side():
    seats = plan_seats(OPEN_CARRIAGE_BAY_7, ["75", "77"])
    assert are_side_by_side(*seats)


def test_together_prefers_bench_neighbours_over_facing_seats():
    seats = plan_seats(EIGHT_SEAT_COMPARTMENT_7, ["75", "76", "73", "77"])
    assert numbers(pick_seats(seats, 2, SeatingPreference.TOGETHER)) == ["73", "77"]


def test_together_accepts_facing_seats_when_no_bench_pair():
    seats = plan_seats(EIGHT_SEAT_COMPARTMENT_7, ["75", "76", "71"])
    assert are_facing(seats[0], seats[1])
    assert numbers(pick_seats(seats, 2, SeatingPreference.TOGETHER)) == ["75", "76"]


def test_together_finds_a_chain_of_three():
    seats = plan_seats(EIGHT_SEAT_COMPARTMENT_7, ["75", "77", "73", "72"])
    assert numbers(pick_seats(seats, 3, SeatingPreference.TOGETHER)) == ["73", "77", "75"]
    # 72 sits diagonally from 73 and 71 between them is taken: not "together", but the same compartment.
    assert pick_seats(seats, 4, SeatingPreference.TOGETHER) is None
    assert pick_seats(seats, 4, SeatingPreference.SAME_COMPARTMENT) is not None


def test_same_carriage_allows_different_compartments():
    free = [seat("8", "45"), seat("8", "51"), seat("9", "12")]
    assert pick_seats(free, 2, SeatingPreference.SAME_CARRIAGE) == (seat("8", "45"), seat("8", "51"))


def test_seat_map_skips_taken_and_special_seats_but_keeps_quiet_zone():
    seat_map = SeatMap.from_api(
        {
            "special_compartment_types": [
                {"id": 3, "icon": "quiet"},
                {"id": 7, "icon": "wheelchair"},
                {"id": 16, "icon": "child"},
                {"id": 99, "icon": "something_new"},
            ],
            "seats": [
                {"carriage_nr": "8", "seat_nr": "11", "state": "FREE", "special_compartment_type_id": 0},
                {"carriage_nr": "8", "seat_nr": "12", "state": "RESERVED", "special_compartment_type_id": 0},
                {"carriage_nr": "8", "seat_nr": "13", "state": "BLOCKED", "special_compartment_type_id": 0},
                {"carriage_nr": "8", "seat_nr": "14", "state": "FREE", "special_compartment_type_id": 3},
                {"carriage_nr": "8", "seat_nr": "15", "state": "FREE", "special_compartment_type_id": 7},
                {"carriage_nr": "8", "seat_nr": "16", "state": "FREE", "special_compartment_type_id": 16},
                {"carriage_nr": "8", "seat_nr": "17", "state": "FREE", "special_compartment_type_id": 99},
                {"carriage_nr": "8", "seat_nr": "18", "state": "FREE", "special_compartment_type_id": 42},
            ],
        }
    )
    assert [s.seat_nr for s in seat_map.free_seats()] == ["11", "14"]
    assert [s.seat_nr for s in seat_map.free_seats(frozenset({SpecialZone.CHILD}))] == ["11", "14", "16"]
    # Unknown zones (new icon, or a type missing from the legend) are never offered.
    assert {s.special_zone for s in seat_map.seats if s.seat_nr in ("17", "18")} == {SpecialZone.OTHER}


def test_special_seat_label_mentions_the_zone():
    special = Seat("13", "21", SeatState.FREE, special_zone=SpecialZone.CHILD)
    assert special.label == "21 (dla podróżnych z dzieckiem)"


def test_describe_seats_shows_placement():
    seat_map = SeatMap.from_api(
        {
            "seats": [
                {"carriage_nr": "15", "seat_nr": "77", "state": "FREE", "placement_id": 7},
                {"carriage_nr": "15", "seat_nr": "73", "state": "FREE", "placement_id": 1},
                {"carriage_nr": "15", "seat_nr": "75", "state": "FREE", "placement_id": 99},
            ]
        }
    )
    assert describe_seats(seat_map.free_seats()) == "wagon 15: 73 (okno), 75, 77 (środek)"


def test_describe_seats_groups_by_carriage():
    assert describe_seats([seat("9", "12"), seat("8", "46"), seat("8", "45")]) == "wagon 8: 45, 46; wagon 9: 12"


# ---------------------------------------------------------------------- ED250 crew seat filtering

EIP_BRAND_ID = 29
ED250_REGULAR_BAR_CAR_SEATS = ("22", "24", "26", "28", "31", "33", "35", "37")
ED250_WHEELCHAIR_ZONES = {
    "11": SpecialZone.WHEELCHAIR,
    "12": SpecialZone.WHEELCHAIR_GUARDIAN,
    "13": SpecialZone.WHEELCHAIR,
    "18": SpecialZone.WHEELCHAIR_GUARDIAN,
}


def ed250_bar_car_seats(
    carriage: str = "3",
    *,
    crew_state: SeatState = SeatState.FREE,
    special_state: SeatState = SeatState.RESERVED,
    free_regular: set[str] | None = None,
) -> tuple[Seat, ...]:
    """Build the 18-seat IC-ED250c bar carriage inventory."""
    free_regular = free_regular or set()
    seats: list[Seat] = []
    for nr, zone in ED250_WHEELCHAIR_ZONES.items():
        seats.append(Seat(carriage, nr, special_state, special_zone=zone))
    for nr in sorted(ED250_CREW_SEAT_NUMBERS, key=int):
        seats.append(Seat(carriage, nr, crew_state, placement=SeatPlacement.AISLE))
    for nr in ED250_REGULAR_BAR_CAR_SEATS:
        state = SeatState.FREE if nr in free_regular else SeatState.RESERVED
        seats.append(Seat(carriage, nr, state))
    return tuple(seats)


def standard_passenger_car_seats(carriage: str, free_numbers: set[str], total: int = 64) -> tuple[Seat, ...]:
    """Build a standard 60+ seat passenger carriage containing seat numbers 11..74+."""
    numbers = [str(n) for n in range(11, 11 + total)]
    return tuple(Seat(carriage, nr, SeatState.FREE if nr in free_numbers else SeatState.RESERVED) for nr in numbers)


def test_eip_bar_car_crew_seats_filtered_to_unavailable(caplog: pytest.LogCaptureFixture):
    seat_map = SeatMap(seats=ed250_bar_car_seats("3") + standard_passenger_car_seats("4", set()))
    with caplog.at_level(logging.DEBUG, logger="pkp_ticket_hunter.availability"):
        filtered = filter_crew_seats(seat_map, brand_id=EIP_BRAND_ID, travel_class=2, train_nr=5308)

    assert filtered.free_seats() == []
    assert any("Train 5308: filtered 6 non-bookable EIP crew seat(s)" in record.message for record in caplog.records)


def test_eip_double_traction_car_13_crew_seats_filtered():
    seat_map = SeatMap(
        seats=(
            ed250_bar_car_seats("3", crew_state=SeatState.RESERVED)
            + ed250_bar_car_seats("13", crew_state=SeatState.FREE)
        )
    )
    filtered = filter_crew_seats(seat_map, brand_id=EIP_BRAND_ID, travel_class=2, train_nr=5308)
    assert filtered.free_seats() == []


def test_eip_car_3_crew_seats_filtered_while_car_4_genuine_seat_preserved():
    seat_map = SeatMap(
        seats=ed250_bar_car_seats("3") + standard_passenger_car_seats("4", {"51"}),
    )
    filtered = filter_crew_seats(seat_map, brand_id=EIP_BRAND_ID, travel_class=2, train_nr=5308)
    free = filtered.free_seats()
    assert [(s.carriage_nr, s.seat_nr) for s in free] == [("4", "51")]


def test_eip_car_3_regular_and_special_seats_remain_available():
    seat_map = SeatMap(
        seats=ed250_bar_car_seats("3", special_state=SeatState.FREE, free_regular={"22"}),
    )
    filtered = filter_crew_seats(seat_map, brand_id=EIP_BRAND_ID, travel_class=2, train_nr=5308)

    assert [s.seat_nr for s in filtered.free_seats()] == ["22"]
    special_allowed = frozenset({SpecialZone.WHEELCHAIR, SpecialZone.WHEELCHAIR_GUARDIAN})
    assert sorted(s.seat_nr for s in filtered.free_seats(special_allowed)) == ["11", "12", "13", "18", "22"]


@pytest.mark.parametrize("brand_id", [1, 2, 28])  # TLK, EIC, IC
def test_non_eip_trains_are_not_filtered(brand_id: int):
    seat_map = SeatMap(seats=ed250_bar_car_seats("3"))
    filtered = filter_crew_seats(seat_map, brand_id=brand_id, travel_class=2)
    assert {s.seat_nr for s in filtered.free_seats()} == ED250_CREW_SEAT_NUMBERS


def test_eip_replacement_standard_car_3_not_filtered():
    seat_map = SeatMap(seats=standard_passenger_car_seats("3", set(ED250_CREW_SEAT_NUMBERS), total=64))
    filtered = filter_crew_seats(seat_map, brand_id=EIP_BRAND_ID, travel_class=2)
    assert {s.seat_nr for s in filtered.free_seats()} == ED250_CREW_SEAT_NUMBERS


def test_image_key_authoritatively_identifies_and_excludes_bar_carriage():
    bar_layout = CarriageLayout.from_api({"id": 39, "image_key": ED250_BAR_CARRIAGE_IMAGE_KEY, "seats": []})
    replacement_layout = CarriageLayout.from_api({"id": 38, "image_key": "IC-ED250b", "seats": []})

    # Even with a minimal seat subset, IC-ED250c image_key identifies the bar carriage.
    bar_map = SeatMap(seats=(seat("3", "14"), seat("3", "16"))).with_layouts({"3": bar_layout})
    assert filter_crew_seats(bar_map, brand_id=EIP_BRAND_ID, travel_class=2).free_seats() == []

    # A known non-bar image_key prevents filtering even if few seats are present.
    replacement_map = SeatMap(seats=ed250_bar_car_seats("3")).with_layouts({"3": replacement_layout})
    filtered_replacement = filter_crew_seats(replacement_map, brand_id=EIP_BRAND_ID, travel_class=2)
    assert {s.seat_nr for s in filtered_replacement.free_seats()} == ED250_CREW_SEAT_NUMBERS


def test_eip_first_class_and_blocked_crew_seats_behavior(caplog: pytest.LogCaptureFixture):
    # 1st class is never filtered.
    first_class_map = SeatMap(seats=ed250_bar_car_seats("3"))
    assert len(filter_crew_seats(first_class_map, brand_id=EIP_BRAND_ID, travel_class=1).free_seats()) == 6

    # Already-blocked crew seats are still excluded from SeatMap, without emitting a FREE debug log.
    blocked_map = SeatMap(seats=ed250_bar_car_seats("3", crew_state=SeatState.BLOCKED))
    with caplog.at_level(logging.DEBUG, logger="pkp_ticket_hunter.availability"):
        filtered = filter_crew_seats(blocked_map, brand_id=EIP_BRAND_ID, travel_class=2, train_nr=5308)
    assert not any(s.seat_nr in ED250_CREW_SEAT_NUMBERS for s in filtered.seats)
    assert caplog.records == []
