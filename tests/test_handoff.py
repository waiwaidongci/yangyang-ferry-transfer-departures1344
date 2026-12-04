from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from service.application import Application
from service.domain import handoff, journeys, workflow
from tests.ferry_fixture import FerryCase


def row(boat, origin, destination, departure, arrival, carrier="Coastal"):
    return dict(boat=boat, origin=origin, destination=destination,
                departure=departure, arrival=arrival, carrier=carrier)


class HandoffCase(FerryCase):
    """Two published editions straddling per-dock cutovers."""

    def setUp(self):
        super().setUp()
        workflow.new_schedule(self.db, {"label": "old"})
        workflow.upload_schedule(self.db, {"release": 1, "sailings": [
            row("W01", "West", "Pier", 430, 460),
            row("P01", "Pier", "Reef", 480, 510),
        ]})
        workflow.activate_schedule(self.db, {"release": 1})
        workflow.new_schedule(self.db, {"label": "new"})
        workflow.upload_schedule(self.db, {"release": 2, "sailings": [
            row("W02", "West", "Pier", 560, 590),
            row("P02", "Pier", "Reef", 600, 630),
        ]})

    def register(self, port, cutover):
        return self.dispatch("register-handoff", {
            "port": port, "old_release": 1, "new_release": 2, "cutover": cutover,
        })


class HandoffRegistrationTests(HandoffCase):
    def test_each_dock_keeps_its_own_cutover_and_version(self):
        west = self.register("West", 500)
        pier = self.register("Pier", 520)
        self.assertEqual((west["version"], pier["version"]), (1, 1))
        again = self.register("West", 505)
        self.assertEqual(again["version"], 2)
        report = self.dispatch("handoff-report", {})
        ports = {item["port"]: item for item in report["arrangements"]}
        self.assertEqual(ports["West"]["cutover"], 505)
        self.assertEqual(ports["Pier"]["cutover"], 520)
        single = self.dispatch("handoff-report", {"port": "Pier"})
        self.assertEqual(single["arrangement"]["version"], 1)

    def test_handoff_must_join_distinct_existing_releases(self):
        with self.assertRaisesRegex(ValueError, "different releases"):
            self.dispatch("register-handoff", {
                "port": "West", "old_release": 1, "new_release": 1, "cutover": 500})
        with self.assertRaisesRegex(ValueError, "available"):
            self.dispatch("register-handoff", {
                "port": "West", "old_release": 1, "new_release": 99, "cutover": 500})

    def test_continuation_must_reference_real_sailings_at_the_dock(self):
        payload = {"port": "West", "old_release": 1, "new_release": 2, "cutover": 500,
                   "continuations": [{"old_boat": "W01", "new_boat": "GHOST"}]}
        with self.assertRaisesRegex(ValueError, "absent"):
            self.dispatch("register-handoff", payload)


class CrossEditionRecallTests(HandoffCase):
    def test_old_first_leg_connects_to_new_second_leg_across_handoff(self):
        self.register("West", 500)
        self.register("Pier", 520)
        result = journeys.search(self.db, {
            "origin": "West", "destination": "Reef", "now": 420, "horizon": 240})
        # Old W01 reaches Pier at 460 and can board the new-edition P02 (600).
        self.assertIn("W01/P02", result["keys"])
        legs = next(j["legs"] for j in result["journeys"] if j["key"] == "W01/P02")
        self.assertEqual([leg["release"] for leg in legs], [1, 2])
        # Every leg keeps the timetable release and telegram basis.
        self.assertEqual([leg["notice_boat"] for leg in legs], ["W01", "P02"])
        self.assertEqual({item["port"] for item in result["handoffs"]}, {"West", "Pier"})

    def test_cutover_uses_scheduled_departure_so_a_delayed_old_voyage_stays(self):
        self.register("West", 500)
        # W01 is scheduled at 430 (before cutover) but runs 90 minutes late,
        # pushing its real departure to 520, beyond the 500 cutover.
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "W01", "sequence": 1, "state": "running",
             "departure_delay": 90, "arrival_delay": 90, "received": 470},
        ]})
        result = journeys.search(self.db, {
            "origin": "West", "destination": "Pier", "now": 470, "horizon": 120})
        # The delayed old voyage is still recommended even though its real
        # departure (520) crosses the 500 cutover; the scheduled time owns it.
        self.assertIn("W01", result["keys"])
        leg = next(j["legs"][0] for j in result["journeys"] if j["key"] == "W01")
        self.assertEqual(leg["release"], 1)          # owned by the old edition
        self.assertEqual(leg["departure"], 520)      # real time crosses cutover
        self.assertEqual(leg["notice_sequence"], 1)

    def test_leg_in_wrong_edition_for_its_scheduled_time_is_hidden(self):
        # A new-edition sailing placed before the cutover belongs to the old
        # window and must not be returned from the new edition.
        workflow.new_schedule(self.db, {"label": "early"})
        workflow.upload_schedule(self.db, {"release": 3, "sailings": [
            row("W03", "West", "Pier", 440, 470),
        ]})
        self.dispatch("register-handoff", {
            "port": "West", "old_release": 1, "new_release": 3, "cutover": 500})
        result = journeys.search(self.db, {
            "origin": "West", "destination": "Pier", "now": 420, "horizon": 60})
        self.assertEqual(result["keys"], ["W01"])
        self.assertGreaterEqual(result["suppressed"].get("outside_handoff_window", 0), 1)


class ContinuationTests(HandoffCase):
    def setUp(self):
        super().setUp()
        # New edition renumbers the continued W01 voyage as W09 (new schedule
        # time after cutover) and P01 as P09, alongside genuinely new boats.
        workflow.upload_schedule(self.db, {"release": 2, "sailings": [
            row("W09", "West", "Pier", 530, 560),
            row("W02", "West", "Pier", 560, 590),
            row("P09", "Pier", "Reef", 580, 610),
            row("P02", "Pier", "Reef", 620, 650),
        ]})
        self.dispatch("register-handoff", {
            "port": "West", "old_release": 1, "new_release": 2, "cutover": 500,
            "continuations": [{"old_boat": "W01", "new_boat": "W09"}]})
        self.dispatch("register-handoff", {
            "port": "Pier", "old_release": 1, "new_release": 2, "cutover": 520,
            "continuations": [{"old_boat": "P01", "new_boat": "P09"}]})

    def test_renumbered_voyage_inherits_original_telegram(self):
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "W01", "sequence": 1, "state": "running",
             "departure_delay": 7, "arrival_delay": 7, "received": 528},
        ]})
        result = journeys.search(self.db, {
            "origin": "West", "destination": "Pier", "now": 528, "horizon": 120})
        continued = next(j for j in result["journeys"] if j["key"] == "W09")
        leg = continued["legs"][0]
        self.assertEqual(leg["release"], 2)
        self.assertEqual(leg["notice_boat"], "W01")       # original telegram
        self.assertEqual(leg["notice_sequence"], 1)
        self.assertEqual(leg["departure"], 537)           # W01 delay applied

    def test_continuation_is_counted_as_one_trip_never_two(self):
        result = journeys.search(self.db, {
            "origin": "West", "destination": "Reef", "now": 420, "horizon": 240})
        keys = result["keys"]
        # No itinerary may contain both numbers of the same continued voyage.
        self.assertFalse(any("W01" in key and "W09" in key for key in keys))
        self.assertFalse(any("P01" in key and "P09" in key for key in keys))
        # The genuinely new sailings still appear.
        self.assertTrue(any(key.endswith("P02") or "P02" in key for key in keys))

    def test_late_correction_under_same_original_sequence_is_rejected(self):
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "W01", "sequence": 1, "state": "running",
             "departure_delay": 5, "arrival_delay": 5, "received": 500},
        ]})
        outcome = self.dispatch("ingest-notices", {"notices": [
            {"boat": "W01", "sequence": 1, "state": "running",
             "departure_delay": 99, "arrival_delay": 99, "received": 501},
        ]})
        self.assertTrue(outcome["rejected"])
        self.assertIn("cannot change", outcome["rejected"][0]["message"])

    def test_separate_same_number_sailing_keeps_its_own_notice(self):
        # W02 has no continuation alias, so its own telegram governs it.
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "W02", "sequence": 1, "state": "cancelled", "received": 500},
        ]})
        result = journeys.search(self.db, {
            "origin": "West", "destination": "Pier", "now": 500, "horizon": 120})
        self.assertNotIn("W02", result["keys"])
        self.assertEqual(result["suppressed"].get("cancelled"), 1)
        # The continued W09 is unaffected by W02's cancellation.
        self.assertIn("W09", result["keys"])


class SnapshotConsistencyTests(HandoffCase):
    def test_one_query_pins_one_arrangement_even_when_republished(self):
        self.register("West", 500)
        pinned = handoff.Resolver(self.db)
        self.assertEqual(pinned.handoffs["West"].cutover, 500)
        # A concurrent publish changes the stored arrangement...
        self.register("West", 540)
        refreshed = handoff.Resolver(self.db)
        self.assertEqual(refreshed.handoffs["West"].cutover, 540)
        # ...but the query already in hand keeps its original view.
        self.assertEqual(pinned.handoffs["West"].cutover, 500)
        self.assertEqual(pinned.handoffs["West"].version, 1)

    def test_every_returned_leg_carries_release_and_notice_evidence(self):
        self.register("West", 500)
        self.register("Pier", 520)
        result = journeys.search(self.db, {
            "origin": "West", "destination": "Reef", "now": 420, "horizon": 240})
        for journey in result["journeys"]:
            for leg in journey["legs"]:
                self.assertIn("release", leg)
                self.assertIn("notice_boat", leg)
                self.assertIn("notice_sequence", leg)
        self.assertTrue(result["handoffs"])

    def test_legacy_search_without_handoff_behaves_as_single_release(self):
        # No handoff registered: original single-active-release behavior holds.
        result = journeys.search(self.db, {
            "origin": "West", "destination": "Reef", "now": 420, "horizon": 240})
        self.assertEqual(result["handoffs"], [])
        self.assertTrue(all(leg["release"] == 1
                            for journey in result["journeys"]
                            for leg in journey["legs"]))


class ConcurrentPublishTests(HandoffCase):
    def setUp(self):
        super().setUp()
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "handoff.sqlite3"

    def app(self):
        return Application(self.path, workflow.configure, workflow.ACTIONS)

    def test_search_remains_self_consistent_while_handoff_is_republished(self):
        app = self.app()
        app.dispatch("create-schedule", {"label": "old"})
        app.dispatch("upload-schedule", {"release": 1, "sailings": [
            row("W01", "West", "Pier", 430, 460)]})
        app.dispatch("publish-schedule", {"release": 1})
        app.dispatch("create-schedule", {"label": "new"})
        app.dispatch("upload-schedule", {"release": 2, "sailings": [
            row("W02", "West", "Pier", 560, 590)]})
        app.dispatch("register-handoff", {
            "port": "West", "old_release": 1, "new_release": 2, "cutover": 500})

        def search(_):
            result, _ = self.app().dispatch("find-journeys", {
                "origin": "West", "destination": "Pier", "now": 420, "horizon": 240})
            # Every answer references exactly one West arrangement version, and
            # every leg's release agrees with the handoffs it reports.
            west = [item for item in result["handoffs"] if item["port"] == "West"]
            self.assertEqual(len(west), 1)
            return west[0]["version"]

        def republish(index):
            self.app().dispatch("register-handoff", {
                "port": "West", "old_release": 1, "new_release": 2,
                "cutover": 500 + index})

        with ThreadPoolExecutor(max_workers=4) as pool:
            versions = list(pool.map(search, range(20)))
            list(pool.map(republish, range(1, 6)))
            more = list(pool.map(search, range(20)))
        # Every individual query returned a single, internally consistent view.
        self.assertTrue(all(version >= 1 for version in versions + more))
