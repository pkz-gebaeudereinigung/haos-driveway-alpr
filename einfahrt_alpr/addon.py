"""HAOS worker and administrator-only Supervisor ingress."""
import asyncio
from contextlib import aclosing
from collections import deque
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import hashlib
import html
import json
import logging
import multiprocessing
import os
import re
from pathlib import Path
import secrets
import time
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, web
import cv2
import numpy as np
import psutil

from engine import arrival_due, make_model, parse_plates, parse_roi, recognize
from tracker import VehicleTracker

LOG = logging.getLogger("einfahrt")
BASE = "http://supervisor/core"
PROCESS = psutil.Process()
MAX_FRAME = 8 * 1024 * 1024
INGRESS_PROXY = "172.30.32.2"


def inference_process(conn, backend, plates):
    os.environ.pop("SUPERVISOR_TOKEN", None)
    cv2.setNumThreads(1)
    try:
        model = make_model(backend)
        conn.send(("ready", None))
        while True:
            crop = conn.recv()
            start = time.perf_counter()
            cpu = time.process_time()
            hits = recognize(model, crop, plates)
            conn.send((hits, {"ms": round((time.perf_counter() - start) * 1000, 1),
                              "cpu_ms": round((time.process_time() - cpu) * 1000, 1),
                              "rss_mib": round(PROCESS.memory_info().rss / 1024**2, 1)}))
    except EOFError:
        pass
    except Exception as exc:
        conn.send(("error", type(exc).__name__))
    finally:
        conn.close()


class Inference:
    def __init__(self, backend, plates):
        ctx = multiprocessing.get_context("spawn")
        self.conn, child = ctx.Pipe()
        self.process = ctx.Process(target=inference_process, args=(child, backend, plates), daemon=True)
        self.process.start()
        child.close()

    def close(self):
        self.conn.close()
        if self.process.is_alive():
            self.process.terminate()
        self.process.join(2)
        if self.process.is_alive():
            self.process.kill()
            self.process.join()

    async def receive(self, deadline):
        while not self.conn.poll():
            if not self.process.is_alive() or time.monotonic() >= deadline:
                raise TimeoutError("Inference worker timeout")
            await asyncio.sleep(.01)
        return self.conn.recv()

    async def predict(self, crop, deadline):
        await asyncio.to_thread(self.conn.send, crop)
        return await self.receive(deadline)



async def frames(stream):
    buffer = bytearray()
    while chunk := await stream.read(64 * 1024):
        buffer.extend(chunk)
        while True:
            start = buffer.find(b"\xff\xd8\xff")
            end = buffer.find(b"\xff\xd9", start + 3) if start >= 0 else -1
            if end < 0:
                if start > 0:
                    del buffer[:start]
                if len(buffer) > MAX_FRAME:
                    raise ValueError("MJPEG frame limit")
                break
            if end - start > MAX_FRAME:
                raise ValueError("MJPEG frame limit")
            frame = bytes(buffer[start:end + 2])
            del buffer[:end + 2]
            yield frame


def validate_rtsp(value):
    parsed = urlsplit(value)
    if (parsed.scheme != "rtsp" or not parsed.hostname or parsed.port != 8554
            or not re.fullmatch(r"[a-z0-9-]+-ring-mqtt", parsed.hostname)
            or not re.fullmatch(r"/[a-fA-F0-9]{6,32}_live", parsed.path)
            or parsed.query or parsed.fragment or parsed.username or parsed.password):
        raise ValueError("Interne Ring-MQTT-RTSP-Adresse ohne Zugangsdaten erwartet")


async def rtsp_frames(url, record):
    validate_rtsp(url)
    env = {k: v for k, v in os.environ.items() if k != "SUPERVISOR_TOKEN"}
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-rtsp_transport", "tcp", "-timeout", "6500000", "-analyzeduration", "700000",
        "-probesize", "131072", "-threads", "1", "-i", url, "-map", "0:v:0",
        "-an", "-sn", "-dn", "-vf", "fps=4", "-threads", "1",
        "-c:v", "mjpeg", "-f", "image2pipe", "pipe:1",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=env,
    )
    try:
        async for image in frames(process.stdout):
            yield image
        record["decoder_exit"] = await process.wait()
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.communicate()


class Worker:
    def __init__(self, options, session, state_path):
        self.options = options
        self.plates = {}
        self.http = session
        self.state_path = state_path
        self.mode = "off"
        self.csrf = secrets.token_urlsafe(24)
        self.report_path = state_path.with_name("test-reports.json")
        try:
            records = json.loads(self.report_path.read_text())
            self.reports = deque(records[:100] if isinstance(records, list) else [], maxlen=100)
        except (OSError, ValueError):
            self.reports = deque(maxlen=100)
        self.models = {}
        self.job = None
        self.arrival_path = state_path.with_name("arrivals.json")
        self.arrivals = {"test": {}, "production": {}}
        self.next_stream_at = 0.0
        self.motion = None
        self.vehicle_event = None
        self.mode_lock = asyncio.Lock()

    def load_arrivals(self):
        try:
            values = json.loads(self.arrival_path.read_text())
            self.arrivals = {
                mode: {k: v for k, v in values.get(mode, {}).items()
                       if k in self.plates and isinstance(v, (int, float))}
                for mode in ("test", "production")
            }
        except (OSError, ValueError, AttributeError):
            self.arrivals = {"test": {}, "production": {}}

    def save_arrivals(self):
        temp = self.arrival_path.with_suffix(".tmp")
        temp.write_text(json.dumps(self.arrivals))
        temp.replace(self.arrival_path)

    def close_models(self):
        for model in self.models.values():
            model.close()
        self.models.clear()

    async def set_mode(self, mode):
        async with self.mode_lock:
            if mode not in ("off", "test", "production"):
                raise ValueError("Unbekannter Modus")
            if mode == "production" and not self.options["production_allowed"]:
                raise ValueError("Produktivmodus ist gesperrt")
            if self.job and not self.job.done():
                if mode != "off":
                    raise ValueError("Bildauswertung läuft noch")
                self.mode = "off"
                self.job.cancel()
                await asyncio.gather(self.job, return_exceptions=True)
            self.mode = "off"
            self.close_models()
            if mode != "off":
                parse_roi(self.options["roi"])
                if self.options.get("rtsp_url"):
                    validate_rtsp(self.options["rtsp_url"])
                self.plates = parse_plates(self.options["plates"])
                self.load_arrivals()
                for key, pattern in (
                    ("motion_entity", r"binary_sensor\.[a-z0-9_]+"),
                    ("camera_entity", r"camera\.[a-z0-9_]+"),
                ):
                    if not re.fullmatch(pattern, self.options[key]):
                        raise ValueError(f"{key} lokal konfigurieren")
                if mode == "production" and not re.fullmatch(r"notify\.[a-z0-9_]+", self.options["notify_service"]):
                    raise ValueError("notify_service lokal konfigurieren")
                try:
                    ZoneInfo(self.options["timezone"])
                except (ValueError, KeyError):
                    raise ValueError("timezone muss eine gültige IANA-Zeitzone sein") from None
                if self.options["boundary"] + self.options["margin"] >= 1 or self.options["boundary"] <= self.options["margin"]:
                    raise ValueError("Richtungslinie liegt zu nah am Rand")
                selected = self.options["backend"]
                backends = ("cpu", "openvino") if mode == "test" else (selected,)
                for backend in backends:
                    await self.load_backend(backend)
                if selected not in self.models:
                    self.close_models()
                    raise ValueError("Gewähltes Backend konnte nicht geladen werden")
            self.motion = None
            self.vehicle_event = None
            self.mode = mode

    async def load_backend(self, backend):
        inference = Inference(backend, tuple(self.plates))
        try:
            status, reason = await inference.receive(time.monotonic() + 40)
            if status != "ready":
                raise ValueError(reason)
        except (TimeoutError, EOFError, OSError, ValueError):
            inference.close()
            LOG.warning("Erkennungsbackend %s konnte nicht geladen werden", backend)
            return False
        except asyncio.CancelledError:
            inference.close()
            raise
        self.models[backend] = inference
        return True

    async def recover_backends(self):
        async with self.mode_lock:
            if self.mode == "off" or (self.job and not self.job.done()):
                return True
            selected = self.options["backend"]
            if selected in self.models:
                return True
            if await self.load_backend(selected):
                LOG.info("Erkennungsbackend %s nach Abbruch wieder bereit", selected)
                return True
            return False

    async def watch(self):
        while True:
            if self.mode == "off":
                await asyncio.sleep(.6)
                continue
            try:
                if not await self.recover_backends():
                    await asyncio.sleep(10)
                    continue
                motion_entity = self.options["motion_entity"]
                async with self.http.get(f"{BASE}/api/states/{motion_entity}", timeout=ClientTimeout(total=4)) as r:
                    r.raise_for_status()
                    payload = await r.json()
                stamp = payload["attributes"].get("lastMotionTime")
                motion = (stamp, payload["state"])
                old = self.motion
                self.motion = motion
                changed = old and ((stamp and stamp != old[0]) or
                                   (motion[1] == "on" and old[1] == "off"))
                trigger = "ring_motion" if changed and payload["state"] not in ("unavailable", "unknown") else None
                entity = self.options.get("vehicle_event_entity", "")
                if entity and self.mode != "off":
                    async with self.http.get(f"{BASE}/api/states/{entity}", timeout=ClientTimeout(total=2)) as r:
                        if r.status == 200:
                            event = (await r.json())["state"]
                            if event not in ("unknown", "unavailable"):
                                if self.vehicle_event and event != self.vehicle_event:
                                    trigger = "ring_vehicle"
                                self.vehicle_event = event
                if trigger and self.mode != "off":
                    if (not self.job or self.job.done()) and time.monotonic() >= self.next_stream_at:
                        self.job = asyncio.create_task(self.analyze(self.mode, trigger, time.monotonic()))
                    else:
                        LOG.info("Ring-Ereignis zusammengefasst")
            except (asyncio.CancelledError, KeyboardInterrupt):
                raise
            except Exception as exc:
                LOG.warning("Ring-Zustand nicht lesbar (%s)", type(exc).__name__)
                await asyncio.sleep(4)
            await asyncio.sleep(0.6)

    async def camera_frames(self, record):
        rtsp_url = self.options.get("rtsp_url")
        if rtsp_url:
            record["transport"] = "rtsp"
            async with aclosing(rtsp_frames(rtsp_url, record)) as video:
                async for jpeg in video:
                    yield jpeg
            return
        record["transport"] = "ha_mjpeg"
        camera = self.options["camera_entity"]
        async with self.http.get(
            f"{BASE}/api/camera_proxy_stream/{camera}",
            timeout=ClientTimeout(sock_connect=4, sock_read=8),
        ) as response:
            record["http_status"] = response.status
            response.raise_for_status()
            if not response.headers.get("Content-Type", "").startswith("multipart/"):
                raise ValueError("unexpected stream response")
            async for jpeg in frames(response.content):
                yield jpeg

    async def read_stream(self, queue, report, deadline):
        used = set()
        next_sample = 0.0
        try:
            for attempt in range(2):
                if deadline - time.monotonic() < 4:
                    break
                record = {"attempt": attempt + 1, "unique_frames": 0}
                report["streams"].append(record)
                try:
                    async with aclosing(self.camera_frames(record)) as video:
                        async for jpeg in video:
                            now = time.monotonic()
                            report.setdefault("first_frame_s", round(now - report["started_monotonic"], 3))
                            if now < next_sample:
                                continue
                            digest = hashlib.sha256(jpeg).digest()
                            if digest in used:
                                continue
                            used.add(digest)
                            record["unique_frames"] += 1
                            next_sample = now + .22
                            if queue.full():
                                queue.get_nowait()
                                report["frames_replaced"] += 1
                            queue.put_nowait(jpeg)
                        record["end"] = "eof"
                except TimeoutError:
                    record["end"] = "read_timeout"
                except ClientError as exc:
                    record["end"] = type(exc).__name__
                    if getattr(exc, "status", 0) in (401, 403, 404):
                        break
                # One provisional reconnect only when the stream yielded almost no data.
                if len(used) >= 3 or attempt == 1:
                    break
                await asyncio.sleep(.8)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            report["stream_error"] = type(exc).__name__
        await queue.put(None)

    async def analyze(self, mode, trigger="ring_motion", trigger_at=None):
        started = time.monotonic()
        trigger_at = started if trigger_at is None else trigger_at
        system_start = psutil.cpu_times()
        report = {"time_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  "mode": mode, "trigger": trigger, "frames": 0,
                  "backends": {}, "result": "keine bestätigte Ankunft",
                  "streams": [], "frames_replaced": 0, "started_monotonic": started}
        tracking = {
            k: VehicleTracker(self.options["direction_axis"], self.options["boundary"],
                              self.options["margin"], self.options["inside"])
            for k in ("cpu", "openvino")
        }
        selected = self.options["backend"]
        backends = (selected, "openvino" if selected == "cpu" else "cpu") if mode == "test" else (selected,)
        report["backends"] = {backend: {"samples": [], "crossings": []} for backend in backends}
        report["geometry"] = {key: self.options[key] for key in ("roi", "direction_axis", "boundary", "margin", "inside")}
        reader = None
        empty_since = None
        empty_frames = 0
        try:
            deadline = started + self.options["max_seconds"]
            queue = asyncio.Queue(maxsize=1)
            reader = asyncio.create_task(self.read_stream(queue, report, deadline))
            async with asyncio.timeout_at(deadline) as analysis_timeout:
                while (jpeg := await queue.get()) is not None:
                    if self.mode != mode:
                        report["result"] = "abgebrochen"
                        return
                    frame = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
                    if frame is None:
                        continue
                    h, w = frame.shape[:2]
                    left, top, right, bottom = parse_roi(self.options["roi"])
                    crop = frame[int(top*h):int(bottom*h), int(left*w):int(right*w)]
                    report["frames"] += 1
                    outcome = None
                    saw_vehicle = None
                    for backend in backends:
                        if backend not in self.models:
                            continue
                        stats = report["backends"][backend]
                        report["pending_backend"] = backend
                        hits, sample = await self.models[backend].predict(crop, deadline)
                        del report["pending_backend"]
                        if hits == "error":
                            self.models.pop(backend).close()
                            stats["error"] = sample
                            continue
                        sample["cpu_percent"] = round(sample["cpu_ms"] * 100 / max(sample["ms"], 0.1), 1)
                        stats["samples"].append(sample)
                        vehicles, plates = hits
                        stats["vehicle_frames"] = stats.get("vehicle_frames", 0) + bool(vehicles)
                        stats["detections"] = stats.get("detections", 0) + len(vehicles)
                        if backend == selected:
                            saw_vehicle = bool(vehicles)
                        elapsed = round(time.monotonic() - started, 3)
                        if plates:
                            stats.setdefault("first_match_s", elapsed)
                            for plate, (_, _, confidence) in plates.items():
                                hit = stats.setdefault("plate_hits", {}).setdefault(
                                    self.plates[plate], {"count": 0, "best": 0})
                                hit["count"] += 1
                                hit["best"] = round(max(hit["best"], confidence), 3)
                        results = tracking[backend].step(vehicles, plates, elapsed)
                        for result in results:
                            perspective = self.options.get("size_evidence", "uncalibrated")
                            change = result["area_change_pct"]
                            if perspective == "uncalibrated":
                                result["size_indication"] = "unkalibriert"
                            elif abs(change) < 10:
                                result["size_indication"] = "neutral"
                            else:
                                grows = (perspective == "grows_inbound") == (result["direction"] == "arrival")
                                result["size_indication"] = "stützt Spur" if (change > 0) == grows else "abweichend"
                            stats["crossings"].append({
                                **result, "plate": self.plates[result["plate"]], "seconds": elapsed,
                            })
                        if backend == selected and len(results) == 1:
                            outcome = results[0]
                    if saw_vehicle:
                        empty_since, empty_frames = None, 0
                    elif saw_vehicle is False:
                        empty_since = empty_since if empty_since is not None else time.monotonic()
                        empty_frames += 1
                        if empty_frames >= 6 and time.monotonic() - empty_since >= 4:
                            report["result"] = "kein Fahrzeug im Einfahrtsbereich"
                            return
                    if outcome and self.mode == mode:
                        plate, direction = outcome["plate"], outcome["direction"]
                        now = time.time()
                        history = self.arrivals[mode]
                        cooldown = self.options.get("arrival_cooldown_seconds", 180)
                        due = arrival_due(history.get(plate), now, cooldown)
                        report.update(result="arrival" if due else "duplicate",
                                      vehicle=self.plates[plate],
                                      crossing_s=round(time.monotonic() - started, 3),
                                      confidence={k: outcome[k] for k in
                                                  ("ocr_best", "ocr_frames", "vehicle_frames", "area_change_pct", "line_displacement", "size_indication", "line_crossing_s")})
                        if due:
                            if mode == "production":
                                report["push_requested_s"] = round(time.monotonic() - trigger_at, 3)
                                analysis_timeout.reschedule(None)
                                try:
                                    await self.notify(plate)
                                except TimeoutError:
                                    report["push"] = "Zeitüberschreitung beim Home-Assistant-Aufruf"
                                    return
                                report["push_accepted_s"] = round(time.monotonic() - trigger_at, 3)
                                report["push"] = "von Home Assistant angenommen"
                            history[plate] = now
                            self.save_arrivals()
                        return
                    exclusion = tracking[selected].exclusion()
                    if exclusion and time.monotonic() - started >= 6:
                        report["result"] = "Ankunft für sichtbare Spuren ausgeschlossen"
                        report["exclusion_reason"] = exclusion
                        return
        except TimeoutError:
            report["limit_reached"] = True
            if report.get("pending_backend") in self.models:
                backend = report.pop("pending_backend")
                self.models.pop(backend).close()
                report["backend_recovery"] = backend
                LOG.warning("Zeitlimit bei %s erreicht, Backend wird neu geladen", backend)
        except Exception as exc:
            report["error"] = type(exc).__name__
            if hasattr(exc, "status"):
                report["http_status"] = exc.status
        finally:
            if reader is not None:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
            for backend in backends:
                report["backends"][backend]["tracks"] = tracking[backend].diagnostics(self.plates)
            self.next_stream_at = time.monotonic() + 4
            report.pop("started_monotonic", None)
            report["duration_s"] = round(time.monotonic() - started, 3)
            system_end = psutil.cpu_times()
            total_change = sum(system_end) - sum(system_start)
            if total_change > 0:
                inactive_change = (system_end.idle + system_end.iowait
                                   - system_start.idle - system_start.iowait)
                report["system_cpu_percent"] = round(100 * (1 - inactive_change / total_change), 1)
            report["system_available_ram_mib"] = round(psutil.virtual_memory().available / 1024**2)
            self.reports.appendleft(report)
            if mode == "test":
                try:
                    draft = self.report_path.with_suffix(".tmp")
                    draft.write_text(json.dumps(list(self.reports), ensure_ascii=False))
                    draft.replace(self.report_path)
                except OSError:
                    LOG.warning("Fahrtestbericht konnte nicht gespeichert werden")
            LOG.info("Fahrtest: %s", json.dumps(report, ensure_ascii=False))

    async def notify(self, plate):
        stamp = datetime.now(ZoneInfo(self.options["timezone"])).strftime("%d.%m.%Y um %H:%M:%S")
        data = {"title": "🚘 Fahrzeug angekommen",
                "message": f"Kennzeichen: {self.plates[plate]}\nIn der Einfahrt erkannt.\n{stamp}"}
        service = self.options["notify_service"].split(".", 1)[1]
        async with self.http.post(f"{BASE}/api/services/notify/{service}",
                                  json=data, timeout=ClientTimeout(total=5)) as r:
            r.raise_for_status()

    async def index(self, request):
        statuses = {"off": "Aus", "test": "Testmodus", "production": "Produktiv"}
        buttons = [("off", "Ausschalten"), ("test", "Fahrtest starten")]
        if self.options["production_allowed"]:
            buttons.append(("production", "Produktiv aktivieren"))
        controls = "".join(f'<button name="mode" value="{key}">{label}</button>' for key, label in buttons)
        report = html.escape(json.dumps(list(self.reports), ensure_ascii=False, indent=2))
        return web.Response(content_type="text/html", text=f"""<!doctype html>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Einfahrt · Kennzeichenerkennung</title>
<style>body{{font:16px system-ui;max-width:56rem;margin:2rem auto;padding:0 1rem}}
button{{padding:.65rem;margin:.25rem}}pre{{white-space:pre-wrap;overflow-wrap:anywhere}}</style>
<h1>Einfahrt · Kennzeichenerkennung</h1><p>Status: <strong>{statuses[self.mode]}</strong></p>
<form method="post"><input type="hidden" name="csrf" value="{self.csrf}">{controls}</form>
<h2>Letzte Analysen</h2><pre>{report}</pre>""")

    async def change(self, request):
        form = await request.json() if request.content_type == "application/json" else await request.post()
        if not isinstance(form, dict) and request.content_type == "application/json":
            raise web.HTTPBadRequest()
        if not secrets.compare_digest(str(form.get("csrf", "")), self.csrf):
            raise web.HTTPForbidden()
        if form.get("mode") == "rtsp_probe":
            async with self.mode_lock:
                if self.job and not self.job.done():
                    raise web.HTTPConflict(text="Analyse läuft")
                result = {}
                async def probe():
                    started = time.monotonic()
                    seen = set()
                    try:
                        async with asyncio.timeout(12):
                            async with aclosing(rtsp_frames(self.options["rtsp_url"], result)) as video:
                                async for frame in video:
                                    result.setdefault("first_frame_s", round(time.monotonic() - started, 3))
                                    if "frame_size" not in result:
                                        decoded = cv2.imdecode(np.frombuffer(frame, np.uint8), cv2.IMREAD_COLOR)
                                        if decoded is not None:
                                            result["frame_size"] = [decoded.shape[1], decoded.shape[0]]
                                    seen.add(hashlib.sha256(frame).digest())
                                    if len(seen) >= 4:
                                        break
                    except TimeoutError:
                        result["timeout"] = True
                    except (ValueError, KeyError, OSError) as exc:
                        result["error"] = type(exc).__name__
                    result["unique_frames"] = len(seen)
                self.job = asyncio.create_task(probe())
                await self.job
                self.next_stream_at = time.monotonic() + 4
                return web.json_response(result)
        try:
            await self.set_mode(form.get("mode"))
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc)) from None
        return await self.index(request)


async def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    os.umask(0o077)
    cv2.setNumThreads(1)
    os.environ["ORT_DISABLE_TELEMETRY_EVENTS"] = "1"
    options = json.loads(Path("/data/options.json").read_text())
    event = options.get("vehicle_event_entity", "")
    if event and not re.fullmatch(r"event\.[a-z0-9_]+", event):
        raise SystemExit("vehicle_event_entity muss eine Home-Assistant-Ereignisentität sein")
    async with ClientSession(headers={"Authorization": "Bearer " + os.environ["SUPERVISOR_TOKEN"]}) as http:
        worker = Worker(options, http, Path("/data/presence.json"))
        @web.middleware
        async def ingress_only(request, handler):
            if request.remote != INGRESS_PROXY:
                raise web.HTTPForbidden()
            response = await handler(request)
            response.headers["Cache-Control"] = "no-store"
            return response

        app = web.Application(client_max_size=4096, middlewares=[ingress_only])
        app.router.add_get("/", worker.index)
        app.router.add_post("/", worker.change)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", 8090).start()
        startup_mode = (
            "production" if options.get("production_allowed") and options.get("production_on_start")
            else "test" if options.get("test_on_start", True) else "off"
        )
        if startup_mode != "off":
            try:
                await worker.set_mode(startup_mode)
            except ValueError as exc:
                LOG.info("Startmodus wartet auf lokale Konfiguration: %s", exc)
        await worker.watch()


if __name__ == "__main__":
    asyncio.run(main())
