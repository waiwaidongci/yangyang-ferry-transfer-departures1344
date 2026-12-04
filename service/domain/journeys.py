"""Bounded direct and one-transfer recall over a consistent live snapshot.

A query pins a single :class:`~service.domain.handoff.Resolver`.  Every leg is
then read from the release that owns it under that handover arrangement, its
telegram is resolved through the continuation alias table, and the two boat
numbers of one continued voyage collapse into a single trip.  Releasing a new
handover mid-query cannot change the arrangement already in use.
"""
from collections import Counter
from dataclasses import dataclass
from math import isfinite

from . import handoff, notices, timetable, transfers


@dataclass(frozen=True)
class Query:
    origin: str
    destination: str
    now: int
    horizon: int
    accessible: bool
    max_age: int
    maximum_risk: float
    limit: int

    @classmethod
    def parse(cls, data):
        origin = timetable.name(data["origin"])
        destination = timetable.name(data["destination"])
        if origin == destination:
            raise ValueError("Origin and destination must differ")
        now = timetable.minute(data["now"])
        horizon = timetable.minute(data.get("horizon", 300), limit=720)
        if not horizon:
            raise ValueError("Horizon must be positive")
        accessible = data.get("accessible", False)
        if type(accessible) is not bool:
            raise ValueError("Accessible option must be a boolean")
        max_age = timetable.minute(data.get("notice_max_age", 90), limit=360)
        maximum_risk = data.get("maximum_risk", 0.5)
        if (type(maximum_risk) not in (int, float) or not isfinite(maximum_risk)
                or not 0 <= maximum_risk <= 1):
            raise ValueError("Maximum risk must be between 0 and 1")
        limit = data.get("limit", 10)
        if type(limit) is not int or not 1 <= limit <= 40:
            raise ValueError("Limit must be between 1 and 40")
        return cls(origin, destination, now, horizon, accessible, max_age, maximum_risk, limit)


@dataclass(frozen=True)
class ReleasedLeg:
    """A live sailing paired with the release and telegram that evidence it."""
    live: "notices.LiveSailing"
    release: int
    notice_boat: str

    @property
    def leg(self):
        return self.live.leg

    @property
    def dep(self):
        return self.live.dep

    @property
    def arr(self):
        return self.live.arr

    @property
    def sequence(self):
        return self.live.sequence

    @property
    def reasons(self):
        return self.live.reasons


def leg_result(value):
    notice_boat = value.notice_boat if isinstance(value, ReleasedLeg) else value.leg.boat
    return {"sailing": value.leg.boat, "origin": value.leg.departure_port,
            "destination": value.leg.arrival_port, "departure": value.dep,
            "arrival": value.arr, "release": value.release,
            "notice_boat": notice_boat, "notice_sequence": value.sequence,
            "timing_reasons": list(value.reasons)}


def itinerary(first, second=None, connection=None):
    legs = [leg_result(first)]
    if second:
        legs.append(leg_result(second))
    final = second or first
    return {
        "key": "/".join(row["sailing"] for row in legs), "legs": legs,
        "departure": first.dep, "arrival": final.arr,
        "cost": transfers.connection_cost(first.dep, final.arr, connection, 75),
        "transfer": connection.as_dict() if connection else None,
    }


class Recall:
    def __init__(self, db, release, request, resolver=None):
        self.db = db
        self.release = release
        self.request = request
        # Pinned once: all legs of one answer share the same handover view and
        # the same notice snapshot, even if a release is published concurrently.
        self.resolver = resolver if resolver is not None else handoff.Resolver(db)
        self.events = notices.snapshot(db)
        self.rejected = Counter()
        self.connections = {}
        self.handoff_evidence = {}

    def _releases(self, port):
        releases = self.resolver.releases_for(port)
        return releases if releases is not None else [self.release]

    def _live(self, leg, owner):
        """Resolve a sailing through its inherited telegram, if any."""
        notice_boat = self.resolver.notice_key(owner, leg.boat)
        notice = self.events.get(notice_boat)
        feed = {notice_boat: notice} if notice is not None else {}
        live, reason = notices.effective(leg, feed, self.request.now,
                                         self.request.max_age, boat=notice_boat)
        if live is not None:
            live = ReleasedLeg(live, owner, notice_boat)
        return live, reason

    def options(self, port, low, high):
        key = (port, low, high)
        if key not in self.connections:
            live_options = []
            # Deduplication is scoped to this single option set: the same leg
            # may legitimately anchor several itineraries, but the two numbers
            # of one continued voyage must never both appear as alternatives.
            seen_trips = set()
            releases = self._releases(port)
            for source, leg in timetable.departures_across(
                    self.db, releases, port, max(0, low - 360), high):
                owner = self.resolver.release_for_sailing(port, leg.dep) or self.release
                # The cutover assigns a leg to an edition by its *timetable*
                # departure.  A leg stored in the other edition is invisible at
                # this dock even if an operational delay moves its real time.
                if owner != source:
                    self.rejected["outside_handoff_window"] += 1
                    continue
                effective, reason = self._live(leg, owner)
                if reason:
                    self.rejected[reason] += 1
                    continue
                identity = self.resolver.identity(owner, leg.boat)
                if identity in seen_trips:
                    self.rejected["continuation_duplicate"] += 1
                    continue
                if low <= effective.dep <= high:
                    seen_trips.add(identity)
                    live_options.append(effective)
            self.connections[key] = live_options
            arrangement = self.resolver.evidence(port)
            if arrangement is not None:
                self.handoff_evidence[port] = arrangement
        return self.connections[key]

    def connect(self, first):
        port = first.leg.arrival_port
        rule = transfers.rule_for(self.db, port)
        end = min(self.request.now + self.request.horizon, first.arr + rule.maximum)
        for second in self.options(port, first.arr, end):
            if second.leg.arrival_port != self.request.destination:
                continue
            connection, rejected = transfers.estimate(first, second, rule, self.request.accessible)
            if rejected:
                self.rejected[rejected] += 1
                continue
            if connection.missed_risk > self.request.maximum_risk:
                self.rejected["risk_ceiling"] += 1
                continue
            yield itinerary(first, second, connection)

    def candidates(self):
        start = self.request.now
        for first in self.options(self.request.origin, start, start + self.request.horizon):
            if first.leg.arrival_port == self.request.destination:
                yield itinerary(first)
            else:
                yield from self.connect(first)


def _bases(recall):
    """Handoff arrangements actually consulted, sorted for stable output."""
    return sorted(recall.handoff_evidence.values(),
                  key=lambda item: (item["port"], item["version"]))


def search(db, data):
    request = Query.parse(data)
    release = timetable.active_release(db)
    if release is None:
        return {"release": None, "status": "schedule_unavailable", "journeys": [], "keys": [],
                "notices": notices.feed_watermark(db), "suppressed": {}, "handoffs": []}
    resolver = handoff.Resolver(db)
    recall = Recall(db, release, request, resolver)
    ranked = sorted(recall.candidates(), key=lambda row: (row["cost"], row["arrival"], row["key"]))
    chosen = ranked[:request.limit]
    return {"release": release, "status": "ok" if chosen else "no_service", "journeys": chosen,
            "keys": [row["key"] for row in chosen], "notices": notices.feed_watermark(db),
            "suppressed": dict(recall.rejected), "handoffs": _bases(recall)}


def first_departure_per_corridor(db, data):
    """List the earliest current departure along each observed route."""
    query = Query.parse(data)
    release = timetable.active_release(db)
    if release is None:
        return {"release": None, "corridors": {}, "handoffs": []}
    resolver = handoff.Resolver(db)
    recall = Recall(db, release, query, resolver)
    corridor = {}
    options = recall.options(query.origin, query.now, query.now + query.horizon)
    for option in sorted(options, key=lambda value: (value.dep, value.leg.boat)):
        arrival_port = option.leg.arrival_port
        if arrival_port not in corridor:
            corridor[arrival_port] = leg_result(option)
    return {"release": release, "corridors": corridor, "suppressed": dict(recall.rejected),
            "handoffs": _bases(recall)}
