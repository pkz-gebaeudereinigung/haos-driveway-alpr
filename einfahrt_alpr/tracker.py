"""Conservative association and evidence for a driveway crossing."""
from dataclasses import dataclass, field
from math import hypot
from statistics import median

HIGH_OCR_CONFIDENCE = .92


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
    direction: str | None = None
    crossing: dict = field(default_factory=dict)


class VehicleTracker:
    def __init__(self, axis, line, margin, inside):
        self.axis = 0 if axis == "x" else 1
        self.line = line
        self.margin = margin
        self.inside = inside
        self.frame = 0
        self.tracks = []
        self.finished = []
        self.active = []
        self.ambiguous = False

    def step(self, vehicles, plates, now):
        self.frame += 1
        live = []
        for track in self.tracks:
            if self.frame - track.frame <= 2 and now - track.seen_at <= 1.8:
                live.append(track)
            else:
                self.finished.append(track)
        self.tracks = live
        self.ambiguous = False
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
                    self.ambiguous = True
                    continue
                track = self.tracks[i]
                if track.frame == self.frame:
                    continue
            else:
                track = Track(box, self.frame, now)
                self.tracks.append(track)
            track.box, track.frame, track.seen_at = box, self.frame, now
            track.observations.append((now, *anchor(box), area(box)))
            active.append(track)

        for plate, (x, y, confidence) in plates.items():
            matching = [t for t in active if t.box[0] <= x <= t.box[2] and t.box[1] <= y <= t.box[3]]
            if len(matching) == 1:
                matching[0].reads.setdefault(plate, []).append((self.frame, confidence, now))

        self.active = active
        results = []
        for t in active:
            self.update_direction(t)
            if (t.emitted or t.direction != "arrival" or self.side(t.observations[-1]) != self.inside
                    or len(t.reads) != 1):
                continue
            plate, reads = next(iter(t.reads.items()))
            best = max(confidence for _, confidence, _ in reads)
            if best < HIGH_OCR_CONFIDENCE:
                continue
            t.emitted = True
            results.append({
                **t.crossing, "plate": plate, "direction": "arrival",
                "ocr_best": round(best, 3), "ocr_frames": len(reads),
                "vehicle_frames": len(t.observations), "first_match_s": reads[0][2],
            })
        return results

    def update_direction(self, track):
        observations = track.observations
        sides = [(idx, side) for idx, point in enumerate(observations)
                 if (side := self.side(point)) is not None]
        if len(sides) < 2:
            return
        last, side = sides[-1]
        previous = next((idx for idx, prior in reversed(sides[:-1]) if prior != side), None)
        if previous is None:
            return
        pos = self.axis + 1
        sign = 1 if side == "high" else -1
        first = previous
        if last == first + 1 and first and sign * (
            observations[first][pos] - observations[first - 1][pos]
        ) >= 0:
            first -= 1
        series = observations[first:last + 1]
        if len(series) < 3:
            return
        movements = [sign * (b[pos] - a[pos]) for a, b in zip(series, series[1:])]
        if sum(d >= -.02 for d in movements) / len(movements) < .75:
            return
        start_size = median(p[3] for p in series[:2])
        end_size = median(p[3] for p in series[-2:])
        direction = "arrival" if side == self.inside else "departure"
        # Keep the first crossing time while the track continues on this side.
        if direction != track.direction:
            track.direction = direction
            track.crossing = {
                "line_crossing_s": observations[last][0],
                "area_change_pct": round(100 * (end_size / start_size - 1), 1),
                "line_displacement": round(series[-1][pos] - series[0][pos], 3),
            }

    def side(self, point):
        position = point[self.axis + 1]
        if position <= self.line - self.margin:
            return "low"
        if position >= self.line + self.margin:
            return "high"
        return None

    def exclusion(self):
        if not self.active or self.ambiguous:
            return None
        reasons = set()
        for track in self.active:
            points = track.observations
            if len(points) < 6 or points[-1][0] - points[0][0] < 4:
                return None
            if track.direction == "arrival":
                return None
            if track.direction == "departure":
                if self.side(points[-1]) == self.inside:
                    return None
                reasons.add("ausfahrend")
                continue
            if any(self.side(p) != self.inside for p in points):
                return None
            if max(hypot(p[1] - points[0][1], p[2] - points[0][2]) for p in points) > .035:
                return None
            if max(p[3] for p in points) / min(p[3] for p in points) > 1.20:
                return None
            reasons.add("stehend bereits innerhalb")
        return ", ".join(sorted(reasons))

    def diagnostics(self, labels):
        reports = []
        for track in self.finished + self.tracks:
            points = track.observations
            best = {labels[plate]: {
                "best": round(max(r[1] for r in reads), 3),
                "count": len(reads), "first_s": reads[0][2],
            } for plate, reads in track.reads.items()}
            sides = {self.side(p) for p in points}
            if track.emitted:
                reason = "bestätigt"
            elif track.direction == "departure":
                reason = "Ausfahrt"
            elif track.direction is None:
                reason = "keine gerichtete Linienquerung" if {"high", "low"} <= sides else "nur eine Linienseite erfasst"
            elif not best:
                reason = "kein zugeordnetes freigegebenes Kennzeichen"
            elif len(best) > 1:
                reason = "widersprüchliche Kennzeichen auf derselben Spur"
            else:
                reason = "Kennzeichen unter hoher Konfidenzschwelle"
            reports.append({
                "positions": [[p[0], round(p[1], 3), round(p[2], 3), round(p[3], 4)] for p in points],
                "area_change_pct": round(100 * (points[-1][3] / points[0][3] - 1), 1),
                "direction": track.direction, "crossing": track.crossing,
                "plate_hits": best, "decision": reason,
            })
        return reports
