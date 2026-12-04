"""Sailing operations and dispatcher queries."""
from . import handoff, journeys, notices, timetable, transfers


def configure(db):
    definitions = timetable.DDL + notices.DDL + transfers.DDL + handoff.DDL
    for statement in definitions:
        db.execute(statement)


def new_schedule(db, data):
    release, created = timetable.create(db, data["label"])
    return {"release": release, "created": created}


def upload_schedule(db, data):
    return timetable.add_rows(db, data["release"], data["sailings"])


def activate_schedule(db, data):
    return timetable.publish(db, data["release"], data.get("expected_active"))


def operating_notices(db, data):
    if not isinstance(data.get("notices"), list) or not 1 <= len(data["notices"]) <= 500:
        raise ValueError("Notice feed expects 1–500 entries")
    applied, rejected = [], []
    for offset, notice in enumerate(data["notices"]):
        try:
            applied.append(notices.put(db, notice))
        except (KeyError, TypeError, ValueError) as exc:
            rejected.append({"row": offset, "message": str(exc)})
    return {"receipts": applied, "rejected": rejected, "applied": sum(x["accepted"] for x in applied),
            "watermark": notices.feed_watermark(db)}


def notice_history(db, data):
    return {"boat": data["boat"], "notices": notices.history(db, data["boat"], data.get("limit", 20))}


def set_transfer_rule(db, data):
    rule = transfers.register(db, data)
    return {"port": rule.port, "version": rule.version, "minimum": rule.minimum}


def register_handoff(db, data):
    return handoff.register(db, data)


def handoff_report(db, data):
    port = data.get("port")
    if port is None:
        return {"arrangements": handoff.describe(db)}
    arrangement = handoff.arrangement(db, port)
    if arrangement is None:
        return {"arrangement": None}
    links = [
        {"old_boat": row["old_boat"], "new_boat": row["new_boat"]}
        for row in db.execute(
            """SELECT old_boat,new_boat FROM sailing_continuation
               WHERE port=? ORDER BY old_boat""",
            (arrangement.port,),
        )
    ]
    return {"arrangement": {"port": arrangement.port,
                            "old_release": arrangement.old_release,
                            "new_release": arrangement.new_release,
                            "cutover": arrangement.cutover,
                            "version": arrangement.version,
                            "continuations": links}}


def transfer_rules(db, data):
    port = timetable.name(data["port"])
    current = transfers.rule_for(db, port)
    return {"port": port, "version": current.version, "history": transfers.history(db, port), "windows": transfers.policy_limits(current)}


def operating_summary(db, data):
    release = timetable.active_release(db)
    coverage = timetable.corridors(db, release) if release else []
    return {"active_release": release, "corridors": coverage, "notices": notices.feed_watermark(db)}


def inspect_departure(db, data):
    release = timetable.active_release(db)
    if not release:
        return {"release": None, "sailings": []}
    origin = timetable.name(data["origin"])
    now = timetable.minute(data["now"])
    window = timetable.minute(data.get("window", 120), limit=360)
    max_age = timetable.minute(data.get("notice_max_age", 90), limit=360)
    resolver = handoff.Resolver(db)
    releases = resolver.releases_for(origin) or [release]
    planned = timetable.departures_across(db, releases, origin, max(0, now - 360), now + window)
    snapshot = notices.snapshot(db)
    visible, blocked = [], []
    for source, sailing in planned:
        owner = resolver.release_for_sailing(origin, sailing.dep) or release
        if owner != source:
            continue
        notice_boat = resolver.notice_key(owner, sailing.boat)
        notice = snapshot.get(notice_boat)
        feed = {notice_boat: notice} if notice is not None else {}
        live, reason = notices.effective(sailing, feed, now, max_age, boat=notice_boat)
        if reason:
            if sailing.dep >= now:
                blocked.append({"sailing": sailing.boat, "reason": reason})
        elif now <= live.dep <= now + window:
            entry = journeys.leg_result(journeys.ReleasedLeg(live, owner, notice_boat))
            visible.append(entry)
    visible.sort(key=lambda row: (row["departure"], row["sailing"]))
    return {"release": release, "sailings": visible, "blocked": blocked}


def explain_connection(db, data):
    release = timetable.active_release(db)
    if release is None:
        raise ValueError("An active schedule is required")
    now = timetable.minute(data["now"])
    accessible = data.get("accessible", False)
    if type(accessible) is not bool:
        raise ValueError("Accessible option must be a boolean")
    origin, via = (timetable.name(data[k]) for k in ("origin", "via"))
    ids = [timetable.name(data[k]) for k in ("first", "second")]
    resolver = handoff.Resolver(db)
    planned = []
    for port, boat in zip((origin, via), ids):
        releases = resolver.releases_for(port) or [release]
        choices = timetable.departures_across(db, releases, port, max(0, now - 360), now + 720)
        match = next(((source, leg) for source, leg in choices
                      if leg.boat == boat
                      and (resolver.release_for_sailing(port, leg.dep) or release) == source),
                     None)
        if match is None:
            raise ValueError(f"Sailing {boat} not found at {port}")
        source, leg = match
        planned.append((leg, source))
    snapshot = notices.snapshot(db)
    live = []
    for leg, owner in planned:
        notice_boat = resolver.notice_key(owner, leg.boat)
        notice = snapshot.get(notice_boat)
        feed = {notice_boat: notice} if notice is not None else {}
        effective, blockage = notices.effective(leg, feed, now, 90, boat=notice_boat)
        if blockage:
            return {"eligible": False, "reason": blockage, "sailing": leg.boat, "release": owner}
        if effective.dep < now:
            return {"eligible": False, "reason": "departed", "sailing": leg.boat, "release": owner}
        live.append(journeys.ReleasedLeg(effective, owner, notice_boat))
    rule = transfers.rule_for(db, via)
    estimate, reason = transfers.estimate(*live, rule, accessible)
    projections = []
    if estimate is not None:
        projections = transfers.projected_windows(
            rule, estimate, accessible,
            live[0].leg.carrier == live[1].leg.carrier, data.get("delay_samples", []),
        )
    return {"eligible": estimate is not None, "reason": reason, "release": release,
            "rule_version": rule.version, "transfer": estimate.as_dict() if estimate else None,
            "delay_projection": projections}


def bulletin(db, data):
    release = timetable.active_release(db)
    result = notices.timing_alerts(db, data["now"], data.get("notice_max_age", 90))
    result["release"] = release
    sailings = data.get("sailings", [])
    result["selected_sequences"] = notices.notice_versions(db, sailings)
    return result


def schedule_diff(db, data):
    left, right = data["previous_release"], data["candidate_release"]
    previous = timetable.release_manifest(db, left)
    candidate = timetable.release_manifest(db, right)
    added = sorted(candidate.keys() - previous.keys())
    removed = sorted(previous.keys() - candidate.keys())
    shared = candidate.keys() & previous.keys()
    modified = sorted(key for key in shared if previous[key] != candidate[key])
    return {"previous_release": left, "candidate_release": right, "added": added,
            "removed": removed, "modified": modified, "unchanged": len(shared) - len(modified)}


ACTIONS = {
    "create-schedule": new_schedule, "upload-schedule": upload_schedule,
    "publish-schedule": activate_schedule, "ingest-notices": operating_notices,
    "notice-history": notice_history, "set-transfer-rule": set_transfer_rule,
    "transfer-rules": transfer_rules, "operating-summary": operating_summary,
    "departures": inspect_departure, "explain-connection": explain_connection,
    "find-journeys": journeys.search, "bulletin": bulletin,
    "compare-schedules": schedule_diff, "first-per-corridor": journeys.first_departure_per_corridor,
    "register-handoff": register_handoff, "handoff-report": handoff_report,
}
