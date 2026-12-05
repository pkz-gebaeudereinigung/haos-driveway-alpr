"""Conservative association and evidence for a driveway crossing."""
from dataclasses import dataclass, field
from math import hypot
from statistics import median


def area(b):
    return (b[2] - b[0]) * (b[3] - b[1])


def anchor(b):
    return ((b[0] + b[2]) / 2, b[3])


def overlap(a, b):
    intersection = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(
        0, min(a[3], b[3]) - max(a[1], b[1]))
    return intersection / (area(a) + area(b) - intersection)


@dataclass
class Track:
    box: tuple
    frame: int
    seen_at: float
    observations: list = field(default_factory=list)
    reads: dict = field(default_factory=dict)
    emitted: bool = False


class VehicleTracker:
    def __init__(self, axis, line, margin, inside):
        self.axis = 0 if axis == "x" else 1
        self.line = line
        self.margin = margin
        self.inside = inside
        self.frame = 0
        self.tracks = []

    def step(self, vehicles, plates, now):
        self.frame += 1
        self.tracks = [t for t in self.tracks if self.frame - t.frame <= 2 and now - t.seen_at <= 1.8]
        pairs = {}
        for i, t in enumerate(self.tracks):
            for j, b in enumerate(vehicles):
                iou = overlap(t.box, b)
                d = hypot(*(x - y for x, y in zip(anchor(t.box), anchor(b))))
                if iou >= .08 or (d < .16 and .45 <= area(b) / area(t.box) <= 2.2):
                    pairs[i, j] = iou - d
        active = []
        for j, box in enumerate(vehicles):
            candidates = sorted(((s, i) for (i, k), s in pairs.items() if k == j), reverse=True)
            if candidates:
                score, i = candidates[0]
                alternatives = sorted((s for (k, l), s in pairs.items() if k == i and l != j), reverse=True)
                if (len(candidates) > 1 and score - candidates[1][0] < .15) or (
                    alternatives and score - alternatives[0] < .15
                ) or (alternatives and alternatives[0] > score):
                    continue
                track = self.tracks[i]
                if track.frame == self.frame:
                    continue
            else:
                track = Track(box, self.frame, now)
                self.tracks.append(track)
            track.box, track.frame, track.seen_at = box, self.frame, now
            track.observations.append((anchor(box)[self.axis], area(box)))
            active.append(track)

        for plate, (x, y, confidence) in plates.items():
            matching = [t for t in active if t.box[0] <= x <= t.box[2] and t.box[1] <= y <= t.box[3]]
            if len(matching) == 1:
                matching[0].reads.setdefault(plate, []).append((self.frame, confidence, now))

        results = []
        for t in active:
            if t.emitted or len(t.reads) != 1 or len(t.observations) < 3:
                continue
            plate, reads = next(iter(t.reads.items()))
            if len({r[0] for r in reads}) < 2:
                continue
            outside = self.line - self.margin
            inside = self.line + self.margin
            sides = [(idx, "low" if x <= outside else "high") for idx, (x, _) in enumerate(t.observations)
                     if x <= outside or x >= inside]
            if len(sides) < 2 or sides[0][1] == sides[-1][1]:
                continue
            first, last = sides[0][0], sides[-1][0]
            series = t.observations[first:last + 1]
            if len(series) < 3:
                continue
            sign = 1 if sides[-1][1] == "high" else -1
            movements = [sign * (b[0] - a[0]) for a, b in zip(series, series[1:])]
            if sum(d >= -.02 for d in movements) / len(movements) < .75:
                continue
            if sides[-1][1] != self.inside:
                t.emitted = True
                continue
            start_size = median(s for _, s in series[:2])
            end_size = median(s for _, s in series[-2:])
            area_change = 100 * (end_size / start_size - 1)
            t.emitted = True
            results.append({
                "plate": plate, "direction": "arrival",
                "ocr_min": round(min(r[1] for r in reads), 3),
                "ocr_frames": len(reads), "vehicle_frames": len(t.observations),
                "first_match_s": reads[0][2], "area_change_pct": round(area_change, 1),
                "line_displacement": round(series[-1][0] - series[0][0], 3),
            })
        return results
