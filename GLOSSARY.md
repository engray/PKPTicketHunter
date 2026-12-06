# PKP Ticket Hunter

Monitors sold-out PKP Intercity trains via Koleo and notifies Telegram users when bookable seats become available.

## Language

**Watch**:
A user's saved monitoring request specifying a route, departure window, passenger count, travel class, seating preference, and optional **Special Zone** entitlements.
_Avoid_: alert rule, subscription, search

**Special Zone**:
A seat pool restricted to entitled passengers (travellers with small children, reduced mobility, wheelchair users, wheelchair caregivers, or bicycles), excluded from availability unless opted into on a **Watch**.
_Avoid_: special entitlements, restricted seats

**Bar Carriage**:
The dining and bar coach in an ED250 Pendolino consist (carriage 3, or 13 in double traction) combining a small 2nd-class passenger area, wheelchair and caregiver **Special Zone** seats, and **Crew Seats**.
_Avoid_: restaurant car, Wars car

**Crew Seat**:
A 2nd-class seat in an ED250 **Bar Carriage** permanently held for the conductor crew (*do dyspozycji drużyny konduktorskiej*) that PKP Intercity rejects for online sale even when Koleo reports it as free.
_Avoid_: phantom seat, ghost seat
