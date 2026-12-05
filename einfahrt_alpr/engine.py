"""Recognition and conservative direction filtering without storing images."""
import os
import re

PROVIDERS = {"cpu": "CPUExecutionProvider", "openvino": "OpenVINOExecutionProvider"}


def normalize(text):
    return re.sub(r"[\s-]+", "", text.upper())


def parse_plates(values):
    plates = {}
    for value in values:
        label = " ".join(value.strip().upper().split())
        key = normalize(label)
        if not re.fullmatch(r"[A-Z0-9]{2,12}", key) or key in plates:
            raise ValueError("Kennzeichenliste enthält einen ungültigen oder doppelten Eintrag")
        plates[key] = label
    if not plates:
        raise ValueError("Mindestens ein Kennzeichen lokal konfigurieren")
    return plates


def parse_roi(text):
    try:
        bounds = tuple(float(part) for part in text.split(","))
    except ValueError:
        raise ValueError("ROI benötigt vier relative Zahlen") from None
    if len(bounds) != 4:
        raise ValueError("ROI benötigt vier Werte")
    left, top, right, bottom = bounds
    if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
        raise ValueError("ROI außerhalb des Bilds")
    return bounds


def transition(current, direction):
    if direction == "arrival":
        return "present", current == "absent"
    if direction == "departure":
        return "absent", False
    return current, False


def make_model(backend):
    import onnxruntime as ort
    from fast_alpr import ALPR
    from vehicle import VehicleDetector

    provider = PROVIDERS[backend]
    if provider not in ort.get_available_providers():
        raise RuntimeError("Gewähltes Backend ist nicht verfügbar")
    # OpenVINO targets the Intel CPU, not the optional iGPU.
    providers = [(provider, {"device_type": "CPU"})] if backend == "openvino" else [provider]

    def options():
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        if backend == "openvino":
            opts.add_session_config_entry("session.disable_cpu_ep_fallback", "1")
        return opts

    alpr = ALPR(detector_providers=providers, ocr_providers=providers, ocr_device="cpu",
                detector_sess_options=options(), ocr_sess_options=options())
    return VehicleDetector(providers, options()), alpr


def recognize(models, crop, plates):
    detector, alpr = models
    vehicles = detector.predict(crop)
    if not vehicles:
        return vehicles, {}
    hits = {}
    for result in alpr.predict(crop):
        ocr = result.ocr
        if ocr is None or not ocr.text:
            continue
        plate = normalize(ocr.text)
        if plate not in plates:
            continue
        scores = ocr.confidence if isinstance(ocr.confidence, list) else [ocr.confidence]
        box = result.detection.bounding_box
        if not scores or min(scores) < 0.70 or result.detection.confidence < 0.55:
            continue
        if box.x2 - box.x1 < 70:
            continue
        hit = ((box.x1 + box.x2) / 2 / crop.shape[1],
               (box.y1 + box.y2) / 2 / crop.shape[0], float(min(scores)))
        hits[plate] = None if plate in hits else hit
    return vehicles, {plate: hit for plate, hit in hits.items() if hit is not None}



if __name__ == "__main__":
    # Preload models while building the image. No downloads during operation.
    os.environ["ORT_DISABLE_TELEMETRY_EVENTS"] = "1"
    make_model("cpu")
