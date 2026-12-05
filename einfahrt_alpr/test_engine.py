import unittest

from engine import parse_plates, normalize, parse_roi, arrival_due
from tracker import VehicleTracker


class RecognitionRules(unittest.TestCase):
    def test_exact_allowlist(self):
        plates = parse_plates(["XX MOCK 1", "XX DEMO 10", "XX TEST 1"])
        for text in ("xx mock-1", "XX DEMO 10", "XX-TEST 1"):
            self.assertIn(normalize(text), plates)
        for text in ("XX DEMO 1O", "XX TEST I", "XX MOCK 11", "XX.TEST1"):
            self.assertNotIn(normalize(text), plates)

    def test_roi_fails_closed(self):
        self.assertEqual(parse_roi("0.1,0.2,0.8,0.9"), (.1, .2, .8, .9))
        for value in ("", "0,0,1", "-0.1,0,1,1", "nan,0,1,1", ".8,0,.1,1"):
            with self.assertRaises(ValueError):
                parse_roi(value)

    def test_crossing_with_plate_only_on_one_side(self):
        for inside, expected in (("high", "arrival"), ("low", "departure")):
            tracker = VehicleTracker("x", .5, .08, inside)
            for i, x in enumerate((.21, .29, .40, .52, .60)):
                boxes = [(x-.15, .2, x+.15, .8)]
                plates = {"XXDEMO10": (x, .5, .92)} if i == 0 else {}
                result = tracker.step(boxes, plates, i * .45)
            if expected == "arrival":
                self.assertEqual(result[0]["direction"], expected)
                self.assertEqual(result[0]["ocr_frames"], 1)
            else:
                self.assertFalse(result)

    def test_no_crossing_or_mismatched_plate(self):
        t = VehicleTracker("x", .5, .08, "high")
        for i in range(5):
            self.assertFalse(t.step([(.6,.2,.9,.8)], {"XXDEMO10": (.7,.5,.95)}, i))
        t = VehicleTracker("x", .5, .08, "high")
        for i, x in enumerate((.21,.29,.4,.52,.6)):
            self.assertFalse(t.step([(x-.15,.2,x+.15,.8)], {"XXDEMO10": (x,.95,.95)}, i))

    def test_confirmation_after_crossing_and_weak_read(self):
        tracker = VehicleTracker("x", .5, .08, "high")
        for i, x in enumerate((.21, .29, .40, .52, .60, .64, .68)):
            confidence = {4: .91, 6: .95}.get(i)
            plates = {"XXDEMO10": (x, .5, confidence)} if confidence else {}
            width = .20 + i * .02
            result = tracker.step([(x-width/2, .2, x+width/2, .8)], plates, i * .4)
            if i < 6:
                self.assertFalse(result)
        self.assertEqual(len(result), 1)
        self.assertAlmostEqual(result[0]["line_crossing_s"], 1.6)
        self.assertGreater(result[0]["area_change_pct"], 0)
        self.assertEqual(result[0]["ocr_best"], .95)
        self.assertFalse(tracker.step([(.55, .2, .85, .8)], {"XXDEMO10": (.7, .5, .99)}, 2.8))

    def test_two_weak_reads_do_not_confirm(self):
        tracker = VehicleTracker("x", .5, .08, "high")
        for i, x in enumerate((.21, .29, .40, .52, .60)):
            self.assertFalse(tracker.step([(x-.15, .2, x+.15, .8)], {"XXDEMO10": (x, .5, .90)}, i * .4))
        track = tracker.diagnostics({"XXDEMO10": "XX DEMO 10"})[0]
        self.assertEqual(track["direction"], "arrival")
        self.assertEqual(track["plate_hits"]["XX DEMO 10"]["count"], 5)
        self.assertIn("Konfidenz", track["decision"])

    def test_unrelated_parked_plate_never_confirms_arrival(self):
        tracker = VehicleTracker("y", .5, .06, "high")
        for i, y in enumerate((.31, .40, .48, .55, .60, .63)):
            self.assertFalse(tracker.step([(.1, y-.16, .37, y), (.65, .6, .95, .88)],
                                          {"XXDEMO10": (.8, .66, .99)}, i * .4))
        self.assertTrue(any(x["direction"] == "arrival" and not x["plate_hits"]
                            for x in tracker.diagnostics({"XXDEMO10": "XX DEMO 10"})))

    def test_parked_vehicle_exclusion_requires_time_and_all_tracks(self):
        tracker = VehicleTracker("y", .5, .06, "high")
        parked = (.65, .6, .95, .88)
        for i in range(8):
            tracker.step([parked], {}, i * .6)
            if i < 7:
                self.assertIsNone(tracker.exclusion())
        self.assertEqual(tracker.exclusion(), "stehend bereits innerhalb")
        tracker.step([parked, (.2, .1, .4, .45)], {}, 4.5)
        self.assertIsNone(tracker.exclusion())

    def test_exit_after_crossing_invalidates_late_read(self):
        tracker = VehicleTracker("x", .5, .06, "high")
        for i, x in enumerate((.29, .4, .47, .54, .62, .68, .59, .48, .4, .35)):
            plates = {"XXDEMO10": (x, .5, .99)} if i >= 7 else {}
            self.assertFalse(tracker.step([(x-.15, .2, x+.15, .8)], plates, i * .4))
        track = tracker.diagnostics({"XXDEMO10": "XX DEMO 10"})[0]
        self.assertEqual(track["direction"], "departure")

    def test_passing_traffic_stays_on_the_road_side(self):
        tracker = VehicleTracker("y", .5, .06, "high")
        for i, x in enumerate((.21, .29, .40, .52, .60, .70, .79)):
            self.assertFalse(tracker.step([(x-.15, .16, x+.15, .37)], {"XXDEMO10": (x, .3, .99)}, i * .4))
        self.assertTrue(all(track["direction"] is None
                            for track in tracker.diagnostics({"XXDEMO10": "XX DEMO 10"})))

    def test_arrival_dedup(self):
        self.assertTrue(arrival_due(None, 1000, 180))
        self.assertFalse(arrival_due(1000, 1179, 180))
        self.assertTrue(arrival_due(1000, 1180, 180))


if __name__ == "__main__":
    unittest.main()
