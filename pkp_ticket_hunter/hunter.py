"""Background loop: periodically checks every watch and notifies when seats appear."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from pkp_ticket_hunter import formatting
from pkp_ticket_hunter.availability import ConnectionStatus, SeatOffer, filter_crew_seats, pick_seats
from pkp_ticket_hunter.config import Settings
from pkp_ticket_hunter.history import detect_events, snapshot_key, take_snapshot
from pkp_ticket_hunter.koleo.brands import requires_reservation, reservation_place_types
from pkp_ticket_hunter.koleo.client import KoleoClient, KoleoError
from pkp_ticket_hunter.koleo.models import Connection, SeatMap, TrainLeg
from pkp_ticket_hunter.storage import SeatHistoryRepository, WatchRepository
from pkp_ticket_hunter.watches import POLAND_TZ, Watch

logger = logging.getLogger(__name__)

TICK_SECONDS = 15
MAX_SEARCH_PAGES = 6
RETRY_AFTER_ERROR = timedelta(minutes=5)
SEAT_EVENT_RETENTION = timedelta(days=180)
# Moments before departure when PKP Intercity tends to release held seats
# (seats reserved for MPs, special compartments) or when cancellations pile up.
HOT_WINDOWS_BEFORE_DEPARTURE: tuple[tuple[timedelta, timedelta], ...] = (
    (timedelta(hours=48, minutes=10), timedelta(hours=47, minutes=30)),
    (timedelta(hours=24, minutes=10), timedelta(hours=23, minutes=30)),
    (timedelta(hours=3), timedelta(0)),
)

Notifier = Callable[[int, str], Awaitable[None]]


def is_hot_period(departures: list[datetime], now: datetime) -> bool:
    return any(
        departure - starts_before <= now <= departure - ends_before
        for departure in departures
        for starts_before, ends_before in HOT_WINDOWS_BEFORE_DEPARTURE
    )


def available_keys_after_check(statuses: list[ConnectionStatus], previously_available: set[str]) -> set[str]:
    """Connections known to have seats now. A failed check keeps the previous answer instead of guessing."""
    return {
        status.connection.key
        for status in statuses
        if status.is_available or (status.check_failed and status.connection.key in previously_available)
    }


class Hunter:
    def __init__(
        self,
        koleo: KoleoClient,
        watches: WatchRepository,
        seat_history: SeatHistoryRepository,
        notify: Notifier,
        settings: Settings,
    ) -> None:
        self._koleo = koleo
        self._watches = watches
        self._seat_history = seat_history
        self._notify = notify
        self._allowed_chat_ids = settings.allowed_chat_ids
        self._normal_interval = timedelta(seconds=settings.check_interval_seconds)
        self._hot_interval = timedelta(seconds=settings.hot_check_interval_seconds)
        self._next_check_at: dict[int, datetime] = {}

    async def run_forever(self) -> None:
        logger.info("Hunter started")
        while True:
            try:
                await self.check_due_watches()
            except Exception:  # keep the loop alive no matter what
                logger.exception("Unexpected error in hunter loop")
            await asyncio.sleep(TICK_SECONDS)

    # ------------------------------------------------------------------ checking

    async def find_connections(self, watch: Watch) -> list[Connection]:
        """All connections inside the watch's departure window that pass its filters."""
        now = datetime.now(POLAND_TZ)
        search_from = max(watch.window_start, now)
        direct_only = watch.max_changes == 0
        found: dict[str, Connection] = {}

        for _ in range(MAX_SEARCH_PAGES):
            page = await self._koleo.search_connections(
                watch.origin.slug, watch.destination.slug, search_from, direct_only
            )
            later = [connection for connection in page if connection.departure >= search_from]
            if not later:
                break
            for connection in later:
                found.setdefault(connection.key, connection)
            last_departure = max(connection.departure for connection in later)
            if last_departure >= watch.window_end:
                break
            search_from = last_departure + timedelta(minutes=1)

        return sorted(
            (connection for connection in found.values() if watch.matches(connection)),
            key=lambda connection: connection.departure,
        )

    async def check_watch(self, watch: Watch) -> list[ConnectionStatus]:
        """Search is all-or-nothing, but a failure on one connection only marks that connection unknown."""
        statuses = []
        for connection in await self.find_connections(watch):
            try:
                offers = await self._check_connection(watch, connection)
            except KoleoError as error:
                logger.warning("Checking %s failed: %s", connection.key, error)
                statuses.append(ConnectionStatus(connection, offers=None, check_failed=True))
            else:
                statuses.append(ConnectionStatus(connection, offers))
        return statuses

    async def _check_connection(self, watch: Watch, connection: Connection) -> tuple[SeatOffer, ...] | None:
        offers = []
        for leg in connection.legs:
            offer = await self._check_leg(watch, connection, leg)
            if offer is None:
                return None
            offers.append(offer)
        return tuple(offers)

    async def _check_leg(self, watch: Watch, connection: Connection, leg: TrainLeg) -> SeatOffer | None:
        if not requires_reservation(leg.brand_id):
            return SeatOffer(train_nr=leg.train_nr, travel_class=None, free_seat_count=0, suggested_seats=())
        for travel_class, place_type_id in reservation_place_types(leg.brand_id, watch.travel_class):
            raw_seat_map = await self._koleo.get_seat_map(connection.id, leg.train_nr, place_type_id)
            seat_map = filter_crew_seats(
                raw_seat_map,
                brand_id=leg.brand_id,
                travel_class=travel_class,
                train_nr=leg.train_nr,
            )
            self._record_history(connection, leg, place_type_id, seat_map)
            free_seats = seat_map.free_seats(watch.special_zones)
            chosen = pick_seats(free_seats, watch.passengers, watch.seating)
            if chosen:
                return SeatOffer(
                    train_nr=leg.train_nr,
                    travel_class=travel_class,
                    free_seat_count=len(free_seats),
                    suggested_seats=chosen,
                )
        return None

    def _record_history(self, connection: Connection, leg: TrainLeg, place_type_id: int, seat_map: SeatMap) -> None:
        key = snapshot_key(connection.key, leg.train_nr, place_type_id)
        now = datetime.now(POLAND_TZ)
        events = detect_events(self._seat_history.get_snapshot(key), seat_map, leg.train_nr, leg.departure, now)
        self._seat_history.save_observation(key, leg.departure, take_snapshot(seat_map), events)
        if events:
            logger.debug("Train %s: %d seat event(s)", leg.train_nr, len(events))

    # ------------------------------------------------------------------ loop internals

    async def check_due_watches(self) -> None:
        """One pass of the loop: expire old watches and check the ones whose turn has come."""
        now = datetime.now(POLAND_TZ)
        self._seat_history.delete_snapshots_departed_before(now)
        self._seat_history.delete_events_observed_before(now - SEAT_EVENT_RETENTION)

        watches = self._watches.list_all()
        active_ids = {watch.id for watch in watches}
        self._next_check_at = {watch_id: at for watch_id, at in self._next_check_at.items() if watch_id in active_ids}

        for watch in watches:
            if watch.id is None or watch.chat_id not in self._allowed_chat_ids:
                continue  # chats removed from TELEGRAM_CHAT_ID keep their data but get no service
            if now < self._next_check_at.get(watch.id, now):
                continue
            try:
                if watch.is_expired(now):
                    await self._expire(watch)
                else:
                    await self._check_and_notify(watch, now)
            except Exception:  # one broken watch must not starve the others
                logger.exception("Watch %s failed", watch.id)
                self._next_check_at[watch.id] = now + RETRY_AFTER_ERROR

    async def _expire(self, watch: Watch) -> None:
        assert watch.id is not None
        await self._notify(watch.chat_id, formatting.watch_expired(watch))
        self._watches.delete(watch.id)

    async def _check_and_notify(self, watch: Watch, now: datetime) -> None:
        assert watch.id is not None
        try:
            statuses = await self.check_watch(watch)
        except KoleoError as error:
            logger.warning("Watch %s check failed: %s", watch.id, error)
            self._next_check_at[watch.id] = now + RETRY_AFTER_ERROR
            return

        previously_available = self._watches.get_available_keys(watch.id)
        newly_available = [
            status for status in statuses if status.is_available and status.connection.key not in previously_available
        ]
        if newly_available:
            logger.info("Watch %s: %d connection(s) became available", watch.id, len(newly_available))
            # Notify before saving: if Telegram fails, the next check will try again.
            await self._notify(watch.chat_id, formatting.seats_found(watch, newly_available))
        self._watches.set_available_keys(watch.id, available_keys_after_check(statuses, previously_available))

        departures = [status.connection.departure for status in statuses]
        interval = self._hot_interval if is_hot_period(departures, now) else self._normal_interval
        self._next_check_at[watch.id] = now + interval
