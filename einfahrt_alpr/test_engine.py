import unittest

from engine import parse_plates, normalize, parse_roi, transition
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
                plates = {"XXDEMO10": (x, .5, .92)} if i < 2 else {}
                result = tracker.step(boxes, plates, i)
            self.assertEqual(result[0]["direction"], expected)
            self.assertEqual(result[0]["ocr_frames"], 2)

    def test_no_crossing_or_mismatched_plate(self):
        t = VehicleTracker("x", .5, .08, "high")
        for i in range(5):
            self.assertFalse(t.step([(.6,.2,.9,.8)], {"XXDEMO10": (.7,.5,.95)}, i))
        t = VehicleTracker("x", .5, .08, "high")
        for i, x in enumerate((.21,.29,.4,.52,.6)):
            self.assertFalse(t.step([(x-.15,.2,x+.15,.8)], {"XXDEMO10": (x,.95,.95)}, i))

    def test_arrival_dedup_and_errors(self):
        self.assertEqual(transition("unknown", "arrival"), ("present", False))
        self.assertEqual(transition("absent", "arrival"), ("present", True))
        self.assertEqual(transition("present", "arrival"), ("present", False))
        self.assertEqual(transition("present", "not_read"), ("present", False))
        self.assertEqual(transition("present", "departure"), ("absent", False))


if __name__ == "__main__":
    unittest.main()
