"""Per-dock timetable handover and confirmed sailing continuations.

Each dock switches from one schedule release to the next at its own cutover
minute.  A query that straddles a handover must therefore read sailings from
two releases at once: legs whose *scheduled* departure precedes the cutover
come from the old edition, later legs from the new one, regardless of any
operational delay.

A dispatcher can also confirm that a voyage keeps running after the handover
but trades its old boat number for a new one.  Such a continuation keeps the
original telegram (notice) sequence and is presented to the counter as a
single trip, never twice.
"""
from dataclasses import dataclass

from .timetable import minute, name, require_stage


DDL = (
    """CREATE TABLE IF NOT EXISTS handoff (
        port TEXT PRIMARY KEY, old_release INTEGER NOT NULL, new_release INTEGER NOT NULL,
        cutover INTEGER NOT NULL, version INTEGER NOT NULL,
        FOREIGN KEY(old_release) REFERENCES schedule(release),
        FOREIGN KEY(new_release) REFERENCES schedule(release),
        CHECK (old_release <> new_release),
        CHECK (cutover BETWEEN 0 AND 2879),
        CHECK (version >= 1)
    )""",
    """CREATE TABLE IF NOT EXISTS sailing_continuation (
        port TEXT NOT NULL, old_release INTEGER NOT NULL, old_boat TEXT NOT NULL,
        new_release INTEGER NOT NULL, new_boat TEXT NOT NULL,
        PRIMARY KEY(port, old_release, old_boat),
        UNIQUE(port, new_release, new_boat),
        FOREIGN KEY(port) REFERENCES handoff(port)
    )""",
)


@dataclass(frozen=True)
class Handoff:
    port: str
    old_release: int
    new_release: int
    cutover: int
    version: int


def _release_exists(db, release):
    if type(release) is not int or release < 1:
        raise ValueError("Positive release number required")
    require_stage(db, release)
    return release


def _sailing_port(db, release, boat):
    row = db.execute(
        "SELECT departure_port FROM sailing WHERE release=? AND boat=?",
        (release, boat),
    ).fetchone()
    if row is None:
        raise ValueError(f"Sailing {boat} is absent from release {release}")
    return row["departure_port"]


def register(db, data):
    """Create or replace the handover arrangement for one dock.

    Re-registering a port bumps its version so concurrent queries can tell the
    arrangements apart.  Continuations are validated against both editions and
    stored atomically with the handover row.
    """
    port = name(data["port"])
    old_release = _release_exists(db, data["old_release"])
    new_release = _release_exists(db, data["new_release"])
    if old_release == new_release:
        raise ValueError("A handover must join two different releases")
    cutover = minute(data["cutover"])
    continuations = _parse_continuations(db, port, old_release, new_release,
                                         data.get("continuations", []))
    previous = db.execute("SELECT version FROM handoff WHERE port=?", (port,)).fetchone()
    version = (previous["version"] + 1) if previous else 1
    db.execute(
        """INSERT INTO handoff VALUES(?,?,?,?,?)
           ON CONFLICT(port) DO UPDATE SET old_release=excluded.old_release,
               new_release=excluded.new_release, cutover=excluded.cutover,
               version=excluded.version""",
        (port, old_release, new_release, cutover, version),
    )
    db.execute("DELETE FROM sailing_continuation WHERE port=?", (port,))
    db.executemany(
        "INSERT INTO sailing_continuation VALUES(?,?,?,?,?)",
        [(port, old_release, old_boat, new_release, new_boat)
         for old_boat, new_boat in continuations],
    )
    return {"port": port, "old_release": old_release, "new_release": new_release,
            "cutover": cutover, "version": version,
            "continuations": len(continuations)}


def _parse_continuations(db, port, old_release, new_release, rows):
    if not isinstance(rows, list) or len(rows) > 500:
        raise ValueError("Continuations must be a list of at most 500 entries")
    parsed = []
    seen_old, seen_new = set(), set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"Continuation row {index} must be an object")
        old_boat = name(row["old_boat"])
        new_boat = name(row["new_boat"])
        if old_boat == new_boat:
            raise ValueError("A renumbered continuation must change boat number")
        if old_boat in seen_old or new_boat in seen_new:
            raise ValueError(f"Continuation row {index} repeats a sailing")
        if _sailing_port(db, old_release, old_boat) != port:
            raise ValueError(f"Continuation {old_boat} does not depart from {port}")
        if _sailing_port(db, new_release, new_boat) != port:
            raise ValueError(f"Continuation {new_boat} does not depart from {port}")
        seen_old.add(old_boat)
        seen_new.add(new_boat)
        parsed.append((old_boat, new_boat))
    return parsed


def continuation_map(db):
    """Alias table for confirmed continuations.

    ``aliases`` maps a renumbered sailing back to the original release and boat
    whose telegram it inherits.  ``originals`` maps the old sailing to the new
    number that replaced it.  Both are keyed on ``(release, boat)``.
    """
    aliases, originals = {}, {}
    for row in db.execute("SELECT * FROM sailing_continuation"):
        old_key = (row["old_release"], row["old_boat"])
        new_key = (row["new_release"], row["new_boat"])
        aliases[new_key] = old_key
        originals[old_key] = new_key
    return aliases, originals


def arrangement(db, port):
    """Return the pinned handover arrangement for a dock, if one exists."""
    row = db.execute("SELECT * FROM handoff WHERE port=?", (name(port),)).fetchone()
    if row is None:
        return None
    return Handoff(row["port"], row["old_release"], row["new_release"],
                   row["cutover"], row["version"])


def describe(db):
    """List every active dock arrangement with its continuation mappings."""
    result = []
    for row in db.execute("SELECT * FROM handoff ORDER BY port"):
        links = [
            {"old_boat": item["old_boat"], "new_boat": item["new_boat"]}
            for item in db.execute(
                """SELECT old_boat,new_boat FROM sailing_continuation
                   WHERE port=? ORDER BY old_boat""",
                (row["port"],),
            )
        ]
        result.append({"port": row["port"], "old_release": row["old_release"],
                       "new_release": row["new_release"], "cutover": row["cutover"],
                       "version": row["version"], "continuations": links})
    return result


class Resolver:
    """Pinned view of every handover arrangement used by one query.

    The resolver is built once at the start of a search, so a handover
    published while the query is running cannot mix two arrangements into the
    same answer.  It decides which release owns a sailing based on the dock and
    the sailing's *timetable* departure minute, never the delayed time.
    """

    def __init__(self, db):
        self.db = db
        self.handoffs = {
            row["port"]: Handoff(row["port"], row["old_release"], row["new_release"],
                                 row["cutover"], row["version"])
            for row in db.execute("SELECT * FROM handoff")
        }
        self.aliases, self.originals = continuation_map(db)

    def releases_for(self, port):
        """Releases that may carry departures from a dock, newest first."""
        handoff = self.handoffs.get(port)
        if handoff is None:
            return None
        return [handoff.new_release, handoff.old_release]

    def release_for_sailing(self, port, scheduled_dep):
        """Choose the owning release from the scheduled departure minute."""
        handoff = self.handoffs.get(port)
        if handoff is None:
            return None
        if scheduled_dep < handoff.cutover:
            return handoff.old_release
        return handoff.new_release

    def identity(self, release, boat):
        """Stable trip identity; the two numbers of a continuation collapse."""
        return self.aliases.get((release, boat), (release, boat))

    def notice_key(self, release, boat):
        """Boat name whose telegram applies to this sailing.

        A renumbered continuation keeps the original telegram, so it is looked
        up under the old boat name.  A same-number sailing opened separately has
        no alias and therefore keeps its own notice feed.
        """
        original = self.aliases.get((release, boat))
        return original[1] if original is not None else boat

    def evidence(self, port):
        """Handoff basis to attach to a query result for this dock."""
        handoff = self.handoffs.get(port)
        if handoff is None:
            return None
        return {"port": handoff.port, "old_release": handoff.old_release,
                "new_release": handoff.new_release, "cutover": handoff.cutover,
                "version": handoff.version}
