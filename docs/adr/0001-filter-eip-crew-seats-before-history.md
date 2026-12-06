# Filter EIP Crew Seats from SeatMap Before History and Availability

Koleo's seat map API reports the six 2nd-class **Crew Seats** (`14, 16, 21, 23, 25, 27`) in an ED250 **Bar Carriage** (car `3`, or `13` in double traction) as `FREE` with no distinguishing API flag, while PKP Intercity rejects them at reservation time with HTTP 422. We strip these seats from `SeatMap` via a static rolling-stock rule in `availability.py` before passing the map to both `history.py` and seat selection, using Koleo's `IC-ED250c` carriage `image_key` when available and a structural bar-car signature fallback when composition data is absent.

## Considered Options

- **Probe Koleo's `POST /reservation` endpoint**: rejected because the bot is strictly read-only, probing creates real holds, and it increases account-ban risk under Koleo's terms of use.
- **Filter only `free_seats()` after `history.py`**: rejected because any future Koleo state flicker on **Crew Seats** would leak phantom release events into `/statystyki`.
- **Rewrite Crew Seats to `SeatState.BLOCKED` instead of removing them**: rejected because upgrading an existing SQLite database whose `seat_snapshots` already recorded those seats as `FREE` would emit six bogus `TAKEN` events on the first poll.

## Consequences

- Availability checks and `/statystyki` share a single filtered `SeatMap`, and existing deployments upgrade without phantom `TAKEN` transitions.
- If a replacement non-bar carriage runs as car `3`/`13`, both the `image_key` check and the structural fallback (`<= 24` seats, max numeric seat number `<= 40`, all six crew seat numbers present) leave its seats untouched.
- **Special Zone** seats in the **Bar Carriage** (`11, 12, 13, 18`) remain intact for opted-in watches, and `DEBUG` logging triggers only when excluded **Crew Seats** were reported `FREE`.
