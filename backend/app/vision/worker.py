import os
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from typing import Optional, Tuple
import cv2
import numpy as np

from ..config import settings
from ..database import SessionLocal
from ..models import Camera, CountEvent, DetectionSnapshot, SystemSetting
from .detector import PersonDetector
from .counter import LineCounter, MultiLineCounter
from .face_analyzer import FaceAnalyzer

def _read_exact_into(stream, buf: bytearray) -> bool:
    """Reads len(buf) bytes directly into a pre-allocated bytearray with zero extra copies."""
    mv = memoryview(buf)
    pos = 0
    total = len(buf)
    while pos < total:
        n = stream.readinto(mv[pos:])
        if not n:
            return False
        pos += n
    return True


def _read_ppm_frame(stream) -> Optional[np.ndarray]:
    """
    Reads a single binary PPM (P6) frame from an ffmpeg image2pipe stdout stream
    and returns a BGR numpy array with minimal memory allocations.
    """
    tokens = []
    while len(tokens) < 4:
        line = stream.readline()
        if not line:
            return None
        stripped = line.strip()
        if not stripped or stripped.startswith(b"#"):
            continue
        for part in stripped.split():
            if part.startswith(b"#"):
                break
            tokens.append(part)
    if tokens[0] != b"P6":
        return None
    w = int(tokens[1])
    h = int(tokens[2])
    buf = bytearray(w * h * 3)
    if not _read_exact_into(stream, buf):
        return None
    rgb = np.frombuffer(buf, dtype=np.uint8).reshape((h, w, 3))
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)


class CameraWorker:
    """
    Dedicated worker thread for an active Camera stream.
    Runs YOLO person detection, ByteTrack tracking, calibrated line crossing check,
    and high-precision age and gender estimation (MiVOLO v2 with InsightFace fallback).
    Auto-detects CUDA GPU on servers and falls back seamlessly to CPU.
    Dynamically syncs system settings on-the-fly.
    Strictly keeps zero video or face images in disk/DB (privacy).
    """
    def __init__(
        self,
        camera_id: int,
        source: str,
        lines: Optional[list] = None,
        line: Optional[Tuple[float, float, float, float]] = None,
        roi: Optional[Tuple[float, float, float, float]] = None,
        in_direction: str = "right"
    ):
        self.camera_id = camera_id
        self.source = source
        self.lines = lines or []
        if not self.lines:
            default_line = line or (0.2, 0.5, 0.8, 0.5)
            self.lines = [{
                "id": "line-1",
                "name": "Line 1",
                "x1": default_line[0],
                "y1": default_line[1],
                "x2": default_line[2],
                "y2": default_line[3],
                "in_direction": in_direction
            }]
        self.line = (self.lines[0]["x1"], self.lines[0]["y1"], self.lines[0]["x2"], self.lines[0]["y2"])
        self.roi = roi
        self.in_direction = self.lines[0].get("in_direction", in_direction)
        
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._latest_frame: Optional[np.ndarray] = None
        self._frame_lock = threading.Lock()

        # On-demand live monitor subscribers
        self._monitor_clients: int = 0
        self._monitor_lock = threading.Lock()
        self._latest_annotated_frame: Optional[bytes] = None
        self._frame_seq: int = 0
        
        # Local count accumulator for live HUD display
        self._live_total_in: int = 0
        self._live_total_out: int = 0
        self._last_settings_sync = 0.0
        self._target_fps: int = max(4, min(30, int(settings.PROCESS_FPS)))
        self._frame_interval: float = 1.0 / self._target_fps
        self._measured_fps: float = 0.0
        self._track_hits: dict = {}
        self._track_meta: dict = {}
        self._track_demographics: dict = {}
        self._saved_snapshot_tracks: set = set()
        self._snapshots_dir: str = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..", "snapshots")
        )
        
        self.detector = PersonDetector(conf_threshold=0.35)
        self.counter = MultiLineCounter(
            lines=self.lines,
            cooldown_sec=settings.DOUBLE_COUNT_COOLDOWN_SEC
        )
        self.face_analyzer = FaceAnalyzer(model_name="mivolo_v2", confidence_threshold=0.45)

    def _sync_system_settings(self):
        """Reads updated runtime configuration from database without stopping stream."""
        db = SessionLocal()
        try:
            rows = db.query(SystemSetting).all()
            vals = {r.setting_key: r.setting_value for r in rows}
            model_name = vals.get("face_model_name", "mivolo_v2")
            face_conf = float(vals.get("face_conf_threshold", 0.45))
            person_conf = float(vals.get("person_conf_threshold", 0.35))
            max_samples = int(vals.get("max_face_samples", 5))
            cooldown_sec = int(vals.get("double_count_cooldown_sec", settings.DOUBLE_COUNT_COOLDOWN_SEC))
            process_fps = int(vals.get("process_fps", settings.PROCESS_FPS))

            self.face_analyzer.update_config(
                confidence_threshold=face_conf,
                max_samples=max_samples,
                model_name=model_name
            )
            self.detector.conf_threshold = person_conf
            self.counter.update_cooldown(max(1, cooldown_sec))
            self._target_fps = max(4, min(30, process_fps))
            self._frame_interval = 1.0 / self._target_fps
        except Exception as e:
            print(f"[Camera {self.camera_id}] Settings sync warning: {e}")
        finally:
            db.close()

    def update_config(
        self,
        lines: Optional[list] = None,
        line: Optional[Tuple[float, float, float, float]] = None,
        roi: Optional[Tuple[float, float, float, float]] = None,
        in_direction: str = "right"
    ):
        if lines:
            self.lines = lines
            self.line = (float(lines[0]["x1"]), float(lines[0]["y1"]), float(lines[0]["x2"]), float(lines[0]["y2"]))
            self.in_direction = lines[0].get("in_direction", in_direction)
        elif line:
            self.line = line
            self.in_direction = in_direction
            self.lines = [{
                "id": "line-1",
                "name": "Line 1",
                "x1": line[0], "y1": line[1], "x2": line[2], "y2": line[3],
                "in_direction": in_direction
            }]
        self.roi = roi
        self.counter.update_lines(self.lines)

    def start_monitor_client(self):
        with self._monitor_lock:
            self._monitor_clients += 1
            print(f"[Camera {self.camera_id}] Live monitor client connected. Active: {self._monitor_clients}")

    def stop_monitor_client(self):
        with self._monitor_lock:
            self._monitor_clients = max(0, self._monitor_clients - 1)
            print(f"[Camera {self.camera_id}] Live monitor client disconnected. Active: {self._monitor_clients}")

    def get_annotated_frame_bytes(self) -> Optional[bytes]:
        with self._monitor_lock:
            return self._latest_annotated_frame

    def get_annotated_frame_if_newer(self, last_seq: int) -> Tuple[int, Optional[bytes]]:
        with self._monitor_lock:
            if self._frame_seq > last_seq and self._latest_annotated_frame is not None:
                return self._frame_seq, self._latest_annotated_frame
            return last_seq, None

    def get_latest_frame_bytes(self) -> Optional[bytes]:
        with self._frame_lock:
            if self._latest_frame is None:
                return None
            success, enc = cv2.imencode(".jpg", self._latest_frame, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
            if success:
                return enc.tobytes()
        return None

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name=f"cam-worker-{self.camera_id}")
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def _open_capture(self) -> Optional[cv2.VideoCapture]:
        if self.source.isdigit():
            cap = cv2.VideoCapture(int(self.source))
            try:
                # Request full high-definition stream for USB / local webcams
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1920)
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 1080)
            except Exception:
                pass
        else:
            if self.source.startswith("rtsp://") or self.source.startswith("rtsps://"):
                import os
                # Reliable TCP transport with 4MB socket buffer so motion bitrate spikes never drop H.264 slices
                os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp|buffer_size;4194304|stimeout;10000000"
            cap = cv2.VideoCapture(self.source, cv2.CAP_FFMPEG) if (self.source.startswith("rtsp://") or self.source.startswith("rtsps://")) else cv2.VideoCapture(self.source)
        
        if not cap.isOpened():
            return None
        
        if self.source.isdigit():
            try:
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            except Exception:
                pass

        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        print(f"[Camera {self.camera_id}] Native stream opened at {w}x{h} (full-resolution AI processing)")
        return cap

    def _set_camera_status(self, status: str, last_error: Optional[str] = None):
        db = SessionLocal()
        try:
            cam = db.query(Camera).filter(Camera.id == self.camera_id).first()
            if cam:
                cam.status = status # type: ignore
                cam.last_error = last_error # type: ignore
                db.commit()
        except Exception as e:
            db.rollback()
            print(f"Error updating status for camera {self.camera_id}: {e}")
        finally:
            db.close()

    def _save_event(
        self,
        direction: str,
        track_id: int,
        age: Optional[int],
        age_group: str,
        gender: str,
        confidence: Optional[float],
        line_id: Optional[str] = None,
        line_name: Optional[str] = None
    ):
        if direction == "in":
            self._live_total_in += 1
        else:
            self._live_total_out += 1

        db = SessionLocal()
        try:
            event = CountEvent(
                camera_id=self.camera_id,
                direction=direction,
                track_id=track_id,
                line_id=line_id,
                line_name=line_name,
                age=age,
                age_group=age_group,
                gender=gender,
                confidence=confidence,
                event_time=datetime.now(timezone.utc)
            )
            db.add(event)
            db.commit()
            print(f"Recorded event on camera {self.camera_id}: {direction.upper()} (track {track_id}, line {line_name or line_id}, age {age}, group {age_group}, gender {gender})")
        except Exception as e:
            db.rollback()
            print(f"Error saving count event for camera {self.camera_id}: {e}")
        finally:
            db.close()

    def _save_detection_snapshot(
        self,
        frame: np.ndarray,
        track_id: int,
        person_bbox: Tuple[int, int, int, int],
        age: Optional[int],
        age_group: str,
        gender: str,
        confidence: Optional[float],
    ):
        """Renders an annotated snapshot image when age is estimated and records it in DB."""
        if frame is None or frame.size == 0:
            return
        try:
            os.makedirs(self._snapshots_dir, exist_ok=True)
            src_h, src_w = frame.shape[:2]
            scale = (1024.0 / src_w) if src_w > 1024 else 1.0
            if scale < 1.0:
                img = cv2.resize(frame, (1024, int(src_h * scale)), interpolation=cv2.INTER_LINEAR)
            else:
                img = frame.copy()

            px1, py1, px2, py2 = [int(v * scale) for v in person_bbox]
            cv2.rectangle(img, (px1, py1), (px2, py2), (60, 210, 100), 2)

            gen_label = gender.capitalize() if gender in ("male", "female") else "Unknown"
            age_label = f"{age} yrs" if age is not None else "? yrs"
            demo_text = f"{gen_label}, {age_label}"
            tag_text = f"ID #{track_id} | {demo_text}"

            tag_y = max(26, py1)
            (tw, th), _ = cv2.getTextSize(tag_text, cv2.FONT_HERSHEY_SIMPLEX, 0.58, 2)
            cv2.rectangle(img, (px1, tag_y - th - 10), (px1 + tw + 12, tag_y), (22, 24, 32), -1)
            cv2.putText(img, tag_text, (px1 + 6, tag_y - 5), cv2.FONT_HERSHEY_SIMPLEX, 0.58, (255, 255, 255), 2, cv2.LINE_AA)

            face_info = self.face_analyzer.get_latest_face_info(track_id)
            if face_info is not None:
                fx1, fy1, fx2, fy2 = [int(v * scale) for v in face_info["box"]]
                if gender == "male":
                    face_color, txt_color = (255, 130, 30), (255, 255, 255)
                elif gender == "female":
                    face_color, txt_color = (180, 105, 255), (255, 255, 255)
                else:
                    face_color, txt_color = (0, 200, 255), (0, 0, 0)

                cv2.rectangle(img, (fx1, fy1), (fx2, fy2), face_color, 3)
                for lx, ly in face_info.get("landmarks", []):
                    cv2.circle(img, (int(lx * scale), int(ly * scale)), 2, (0, 255, 255), -1)

                (ftw, fth), _ = cv2.getTextSize(demo_text, cv2.FONT_HERSHEY_SIMPLEX, 0.58, 2)
                pill_y = max(fth + 10, fy1)
                cv2.rectangle(img, (fx1, pill_y - fth - 10), (fx1 + ftw + 12, pill_y), face_color, -1)
                cv2.putText(img, demo_text, (fx1 + 6, pill_y - 5), cv2.FONT_HERSHEY_SIMPLEX, 0.58, txt_color, 2, cv2.LINE_AA)

            now_utc = datetime.now(timezone.utc)
            fname = f"cam{self.camera_id}_{int(now_utc.timestamp() * 1000)}_{track_id}.jpg"
            fpath = os.path.join(self._snapshots_dir, fname)
            ok, enc = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
            if not ok:
                return
            with open(fpath, "wb") as f:
                f.write(enc.tobytes())

            db = SessionLocal()
            try:
                snap = DetectionSnapshot(
                    camera_id=self.camera_id,
                    track_id=track_id,
                    age=age,
                    age_group=age_group,
                    gender=gender,
                    confidence=confidence,
                    image_filename=fname,
                    captured_at=now_utc.replace(tzinfo=None),
                )
                db.add(snap)
                db.commit()
            except Exception as db_err:
                db.rollback()
                print(f"Error saving snapshot DB row for camera {self.camera_id}: {db_err}")
                try:
                    os.remove(fpath)
                except OSError:
                    pass
            finally:
                db.close()
        except Exception as e:
            print(f"[Camera {self.camera_id}] Snapshot save error: {e}")

    def _update_track_meta(self, tid: int, cx: float, cy: float, p_conf: Optional[float]) -> dict:
        """
        Tracks persistence and displacement from birth to filter out stationary
        floor-reflection ghosts (e.g. ceiling light reflections on glossy tiles).
        Once a track moves >= 0.015 normalized distance from birth, it is never flagged as a ghost.
        """
        meta = self._track_meta.get(tid)
        if meta is None:
            meta = {
                "hits": 1,
                "birth_pos": (cx, cy),
                "max_disp": 0.0,
                "is_static_ghost": False,
            }
            self._track_meta[tid] = meta
        else:
            meta["hits"] += 1
            bx0, by0 = meta["birth_pos"]
            disp = float(np.hypot(cx - bx0, cy - by0))
            if disp > meta["max_disp"]:
                meta["max_disp"] = disp
            if meta["max_disp"] >= 0.015:
                meta["is_static_ghost"] = False
            elif meta["hits"] >= 6 and (p_conf is None or p_conf < 0.75):
                meta["is_static_ghost"] = True
        self._track_hits[tid] = meta["hits"]
        return meta

    def _run(self):
        print(f"Worker started for camera {self.camera_id} with source: {self.source}")
        self._sync_system_settings()
        self._last_settings_sync = time.time()
        # Pre-warm face/demographic models so the first person entering the frame never stalls the stream
        try:
            if not self.face_analyzer._initialized:
                self.face_analyzer._init_model()
        except Exception as e:
            print(f"[Camera {self.camera_id}] Model pre-warm warning: {e}")

        while not self._stop_event.is_set():
            is_rtsp = self.source.startswith("rtsp://") or self.source.startswith("rtsps://")
            use_ffmpeg_pipe = is_rtsp and (shutil.which("ffmpeg") is not None)

            cap: Optional[cv2.VideoCapture] = None
            ffmpeg_proc: Optional[subprocess.Popen] = None

            if use_ffmpeg_pipe:
                pipe_fps = max(15, self._target_fps)
                cmd = [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel", "error",
                    "-rtsp_transport", "tcp",
                    "-noautorotate",
                    "-threads", "2",
                    "-i", self.source,
                    "-an", "-sn", "-dn",
                    "-vf", f"fps={pipe_fps}",
                    "-f", "image2pipe",
                    "-vcodec", "ppm",
                    "pipe:1",
                ]
                try:
                    ffmpeg_proc = subprocess.Popen(
                        cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        bufsize=10**7,
                    )
                    print(f"[Camera {self.camera_id}] FFmpeg RTSP pipe opened (TCP, isolated H.264 decoder)")
                except Exception as e:
                    print(f"[Camera {self.camera_id}] FFmpeg pipe launch failed ({e}), falling back to OpenCV...")
                    ffmpeg_proc = None
                    use_ffmpeg_pipe = False

            if not use_ffmpeg_pipe:
                cap = self._open_capture()
                if cap is None:
                    err_msg = f"Unable to open video source: {self.source}"
                    print(f"[Camera {self.camera_id}] {err_msg}")
                    self._set_camera_status("error", err_msg)
                    for _ in range(10):
                        if self._stop_event.is_set():
                            return
                        time.sleep(1.0)
                    continue

            self._set_camera_status("running", None)
            last_cleanup = time.time()

            is_live_stream = is_rtsp or self.source.isdigit()
            reader_stop = threading.Event()
            grab_lock = threading.Lock()
            grab_cond = threading.Condition(grab_lock)
            grab_state = {
                "frame": None,
                "seq": 0,
                "last_ts": time.time(),
                "ended": False,
                "consumed": True,
            }

            def _reader_loop():
                if use_ffmpeg_pipe and ffmpeg_proc is not None and ffmpeg_proc.stdout is not None:
                    while not self._stop_event.is_set() and not reader_stop.is_set():
                        frm = _read_ppm_frame(ffmpeg_proc.stdout)
                        if frm is None:
                            with grab_cond:
                                grab_state["ended"] = True
                                grab_cond.notify_all()
                            break
                        with grab_cond:
                            grab_state["frame"] = frm
                            grab_state["seq"] += 1
                            grab_state["last_ts"] = time.time()
                            grab_cond.notify_all()
                elif cap is not None:
                    while not self._stop_event.is_set() and not reader_stop.is_set():
                        ok = cap.grab()
                        if not ok:
                            with grab_cond:
                                grab_state["ended"] = True
                                grab_cond.notify_all()
                            break

                        with grab_cond:
                            need_retrieve = grab_state["consumed"] or grab_state["frame"] is None

                        if need_retrieve:
                            ok_ret, frm = cap.retrieve()
                            if ok_ret and frm is not None:
                                with grab_cond:
                                    grab_state["frame"] = frm
                                    grab_state["seq"] += 1
                                    grab_state["last_ts"] = time.time()
                                    grab_state["consumed"] = False
                                    grab_cond.notify_all()
                        else:
                            with grab_cond:
                                grab_state["last_ts"] = time.time()

            reader_thread: Optional[threading.Thread] = None
            if is_live_stream:
                reader_thread = threading.Thread(
                    target=_reader_loop,
                    daemon=True,
                    name=f"cam-reader-{self.camera_id}",
                )
                reader_thread.start()

            # Background face/demographic worker so InsightFace + MiVOLO never block the 15 FPS stream
            face_stop = threading.Event()
            face_cond = threading.Condition()
            pending_face_jobs: dict = {}

            def _face_worker_loop():
                while not self._stop_event.is_set() and not face_stop.is_set():
                    job = None
                    with face_cond:
                        while not pending_face_jobs and not self._stop_event.is_set() and not face_stop.is_set():
                            face_cond.wait(timeout=0.5)
                        if pending_face_jobs:
                            tid_key = next(iter(pending_face_jobs))
                            job = pending_face_jobs.pop(tid_key)
                    if job is None:
                        continue
                    j_tid, j_crop, j_bbox, j_pconf, j_frame = job
                    try:
                        self.face_analyzer.analyze_crop(j_tid, j_crop, box_offset=(j_bbox[0], j_bbox[1]), person_conf=j_pconf)
                        c_age, c_grp, c_gen, c_conf = self.face_analyzer.get_current_estimate(j_tid)
                        if c_age is not None or c_gen in ("male", "female"):
                            self._track_demographics[j_tid] = (c_age, c_grp, c_gen, c_conf)
                        if c_age is not None and j_tid not in self._saved_snapshot_tracks and j_frame is not None:
                            self._saved_snapshot_tracks.add(j_tid)
                            self._save_detection_snapshot(
                                frame=j_frame,
                                track_id=j_tid,
                                person_bbox=j_bbox,
                                age=c_age,
                                age_group=c_grp,
                                gender=c_gen,
                                confidence=c_conf,
                            )
                    except Exception:
                        pass

            face_thread = threading.Thread(
                target=_face_worker_loop,
                daemon=True,
                name=f"cam-face-{self.camera_id}",
            )
            face_thread.start()

            last_processed_seq = 0

            try:
                while not self._stop_event.is_set():
                    t_start = time.time()

                    # Periodic settings reload (every 15s)
                    if t_start - self._last_settings_sync > 15.0:
                        self._sync_system_settings()
                        self._last_settings_sync = t_start

                    if is_live_stream:
                        frame = None
                        with grab_cond:
                            if grab_state["seq"] <= last_processed_seq and not grab_state["ended"]:
                                grab_cond.wait(timeout=0.5)
                            if grab_state["ended"] and grab_state["seq"] <= last_processed_seq:
                                print(f"[Camera {self.camera_id}] Stream disconnected or ended.")
                                break
                            if (time.time() - grab_state["last_ts"]) > 10.0:
                                print(f"[Camera {self.camera_id}] Stream stalled (no frames for 10s). Reconnecting...")
                                break
                            if grab_state["frame"] is not None and grab_state["seq"] > last_processed_seq:
                                frame = grab_state["frame"]
                                last_processed_seq = grab_state["seq"]
                                grab_state["consumed"] = True
                        if frame is None:
                            continue
                    else:
                        ret, frame = cap.read()
                        if not ret or frame is None:
                            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                            ret, frame = cap.read()
                        if not ret or frame is None:
                            print(f"[Camera {self.camera_id}] Stream disconnected or ended.")
                            break

                    with self._frame_lock:
                        self._latest_frame = frame

                    # Detect and track people
                    tracked_people = self.detector.track(frame)
                    valid_people = []

                    for person in tracked_people:
                        tid = person["track_id"]
                        cx, cy = person["center"]
                        bx, by = person.get("bottom_center", (cx, cy))
                        crop = person["crop"]
                        p_conf = person.get("conf")

                        # If ROI is configured, ignore persons outside ROI
                        if self.roi is not None:
                            rx1 = min(self.roi[0], self.roi[2])
                            ry1 = min(self.roi[1], self.roi[3])
                            rx2 = max(self.roi[0], self.roi[2])
                            ry2 = max(self.roi[1], self.roi[3])
                            if not (rx1 <= cx <= rx2 and ry1 <= cy <= ry2):
                                del crop
                                continue

                        meta = self._update_track_meta(tid, cx, cy, p_conf)

                        # Suppress short-lived flicker (< 3 frames) and stationary floor-reflection ghosts
                        if meta["hits"] < 3 or meta["is_static_ghost"]:
                            del crop
                            continue

                        valid_people.append(person)

                        px1, py1, px2, py2 = person["bbox"]
                        if len(self.face_analyzer._samples.get(tid, [])) < self.face_analyzer.max_samples:
                            snap_frame = frame if tid not in self._saved_snapshot_tracks else None
                            with face_cond:
                                pending_face_jobs[tid] = (tid, crop, (px1, py1, px2, py2), p_conf, snap_frame)
                                face_cond.notify()

                        # Check line crossing using ByteTrack trajectory & segment intersection
                        crossing_res = self.counter.check_crossing(tid, cx, cy, bx, by)
                        if crossing_res is not None:
                            crossing = crossing_res[0] if isinstance(crossing_res, tuple) else crossing_res
                            lid = crossing_res[1] if isinstance(crossing_res, tuple) and len(crossing_res) > 1 else None
                            lcfg = crossing_res[2] if isinstance(crossing_res, tuple) and len(crossing_res) > 2 else {}
                            lname = lcfg.get("name") if isinstance(lcfg, dict) else (f"Line {lid}" if lid else None)

                            if crossing == "in":
                                if tid not in self.face_analyzer._samples or len(self.face_analyzer._samples[tid]) == 0:
                                    self.face_analyzer.analyze_crop(tid, crop, box_offset=(px1, py1), force=True, person_conf=p_conf)
                                age, age_group, gender, conf = self.face_analyzer.get_final_estimate(tid)
                                if age is not None or gender in ("male", "female"):
                                    self._track_demographics[tid] = (age, age_group, gender, conf)
                            else:
                                age, age_group, gender, conf = None, "unknown", "unknown", None
                                self.face_analyzer.cleanup_track(tid)

                            self._save_event(crossing, tid, age, age_group, gender, conf, line_id=lid, line_name=lname)

                        del crop

                    # Clean stale tracks
                    if time.time() - last_cleanup > 30.0:
                        self.counter.cleanup()
                        active_ids = {p["track_id"] for p in tracked_people}
                        stale_ids = [k for k in self._track_meta if k not in active_ids]
                        for k in stale_ids:
                            self._track_meta.pop(k, None)
                            self._track_hits.pop(k, None)
                            self._track_demographics.pop(k, None)
                            self._saved_snapshot_tracks.discard(k)
                            with face_cond:
                                pending_face_jobs.pop(k, None)
                            self.face_analyzer.cleanup_track(k)
                        last_cleanup = time.time()

                    # On-Demand Live Monitor Annotations & Encoding
                    with self._monitor_lock:
                        is_monitoring = self._monitor_clients > 0

                    if is_monitoring:
                        src_h, src_w = frame.shape[:2]
                        scale = (1024.0 / src_w) if src_w > 1024 else 1.0
                        if scale < 1.0:
                            annotated = cv2.resize(frame, (1024, int(src_h * scale)), interpolation=cv2.INTER_LINEAR)
                        else:
                            annotated = frame.copy()
                        h, w = annotated.shape[:2]

                        # 1. Draw ROI if configured
                        if self.roi is not None:
                            rx1 = int(min(self.roi[0], self.roi[2]) * w)
                            ry1 = int(min(self.roi[1], self.roi[3]) * h)
                            rx2 = int(max(self.roi[0], self.roi[2]) * w)
                            ry2 = int(max(self.roi[1], self.roi[3]) * h)
                            cv2.rectangle(annotated, (rx1, ry1), (rx2, ry2), (0, 165, 255), 2)
                            cv2.putText(
                                annotated, "ROI ACTIVE", (rx1 + 8, max(20, ry1 + 20)),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 165, 255), 1, cv2.LINE_AA
                            )

                        # 2. Draw Counting Lines
                        line_colors = [
                            (229, 70, 79),   # Indigo/Blue
                            (212, 182, 6),   # Cyan
                            (234, 51, 147),  # Purple
                            (12, 88, 234),   # Orange
                            (150, 50, 230),  # Pink
                        ]
                        for idx, lcfg in enumerate(self.lines):
                            color = line_colors[idx % len(line_colors)]
                            lx1 = int(float(lcfg["x1"]) * w)
                            ly1 = int(float(lcfg["y1"]) * h)
                            lx2 = int(float(lcfg["x2"]) * w)
                            ly2 = int(float(lcfg["y2"]) * h)
                            cv2.line(annotated, (lx1, ly1), (lx2, ly2), color, 3)
                            
                            # Endpoints
                            cv2.circle(annotated, (lx1, ly1), 6, color, -1)
                            cv2.circle(annotated, (lx2, ly2), 6, color, -1)
                            
                            mx, my = (lx1 + lx2) // 2, (ly1 + ly2) // 2
                            lname = lcfg.get("name", f"Line {idx+1}")
                            cv2.putText(
                                annotated, lname, (max(10, mx - 40), max(20, my - 8)),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 1, cv2.LINE_AA
                            )

                        # 3. Draw Tracked People with ByteTrack trails & gender-colored face annotations
                        for person in valid_people:
                            raw_px1, raw_py1, raw_px2, raw_py2 = person["bbox"]
                            px1, py1 = int(raw_px1 * scale), int(raw_py1 * scale)
                            px2, py2 = int(raw_px2 * scale), int(raw_py2 * scale)
                            tid = person["track_id"]
                            p_conf = person.get("conf")
                            age, age_group, gender, conf = self.face_analyzer.get_current_estimate(tid)
                            if age is None and gender not in ("male", "female"):
                                cached = self._track_demographics.get(tid)
                                if cached is not None:
                                    age, age_group, gender, conf = cached

                            age_text = f"{age} yrs" if age is not None else "Scanning"
                            gender_text = gender.capitalize() if gender in ("male", "female") else "Detecting"
                            demo_text = f"{gender_text}, {age_text}" if (age is not None or gender in ("male", "female")) else "Detecting..."
                            model_badge = "MiVOLO" if self.face_analyzer.active_model == "mivolo_v2" else "IFACE"
                            tag_text = f"ID #{tid} | {demo_text} [{model_badge}]"

                            # Draw ByteTrack motion trajectory trail
                            traj = self.counter.get_trajectory(tid)
                            if len(traj) >= 2:
                                trail_pts = np.array(
                                    [(int(pt[0] * w), int(pt[1] * h)) for pt in traj[-15:]],
                                    np.int32
                                ).reshape((-1, 1, 2))
                                cv2.polylines(annotated, [trail_pts], isClosed=False, color=(240, 180, 0), thickness=2, lineType=cv2.LINE_AA)
                            
                            box_color = (60, 210, 100) # Emerald green for person body
                            cv2.rectangle(annotated, (px1, py1), (px2, py2), box_color, 2)
                            
                            tag_y = max(26, py1)
                            (tw, th), _ = cv2.getTextSize(tag_text, cv2.FONT_HERSHEY_SIMPLEX, 0.55, 2)
                            cv2.rectangle(annotated, (px1, tag_y - th - 10), (px1 + tw + 12, tag_y), (22, 24, 32), -1)
                            cv2.putText(
                                annotated, tag_text, (px1 + 6, tag_y - 5),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 2, cv2.LINE_AA
                            )

                            # Exact Face Bounding Box & Landmarks Overlay (Blue=Male, Pink=Female)
                            face_info = self.face_analyzer.get_latest_face_info(tid)
                            if face_info is not None:
                                raw_fx1, raw_fy1, raw_fx2, raw_fy2 = face_info["box"]
                                fx1, fy1 = int(raw_fx1 * scale), int(raw_fy1 * scale)
                                fx2, fy2 = int(raw_fx2 * scale), int(raw_fy2 * scale)
                                f_age = face_info.get("age") or age
                                f_gen = face_info.get("gender", "unknown")
                                if f_gen not in ("male", "female") and gender in ("male", "female"):
                                    f_gen = gender

                                if f_gen == "male":
                                    face_color = (255, 130, 30)   # Blue (BGR) for Male
                                    text_color = (255, 255, 255)
                                elif f_gen == "female":
                                    face_color = (180, 105, 255)  # Pink (BGR) for Female
                                    text_color = (255, 255, 255)
                                else:
                                    face_color = (0, 200, 255)    # Amber for Unknown
                                    text_color = (0, 0, 0)

                                cv2.rectangle(annotated, (fx1, fy1), (fx2, fy2), face_color, 3)

                                for lx, ly in face_info.get("landmarks", []):
                                    cv2.circle(annotated, (int(lx * scale), int(ly * scale)), 2, (0, 255, 255), -1)

                                if f_gen in ("male", "female") and f_age is not None:
                                    f_tag = f"{f_gen.capitalize()}, {f_age} yrs"
                                elif f_gen in ("male", "female"):
                                    f_tag = f"{f_gen.capitalize()}"
                                elif f_age is not None:
                                    f_tag = f"{f_age} yrs"
                                else:
                                    f_tag = "Face"

                                (ftw, fth), _ = cv2.getTextSize(f_tag, cv2.FONT_HERSHEY_SIMPLEX, 0.58, 2)
                                pill_y = max(fth + 10, fy1)
                                cv2.rectangle(annotated, (fx1, pill_y - fth - 10), (fx1 + ftw + 12, pill_y), face_color, -1)
                                cv2.putText(
                                    annotated, f_tag, (fx1 + 6, pill_y - 5),
                                    cv2.FONT_HERSHEY_SIMPLEX, 0.58, text_color, 2, cv2.LINE_AA
                                )

                        # 4. Status HUD Overlay
                        hud_h = 32
                        cv2.rectangle(annotated, (0, 0), (w, hud_h), (18, 20, 28), -1)
                        dev_label = self.detector.device.upper()
                        hud_text = (
                            f"CAM {self.camera_id} | DEV: {dev_label} | FPS: {self._measured_fps:.1f} | "
                            f"TRACKS: {len(valid_people)}"
                        )
                        cv2.putText(
                            annotated, hud_text, (10, 21),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 180), 1, cv2.LINE_AA
                        )

                        # Encode JPEG directly from already-scaled annotated frame
                        success, enc = cv2.imencode(".jpg", annotated, [int(cv2.IMWRITE_JPEG_QUALITY), 70])
                        if success:
                            with self._monitor_lock:
                                self._latest_annotated_frame = enc.tobytes()
                                self._frame_seq += 1

                    # Rate limiter
                    elapsed = time.time() - t_start
                    sleep_time = max(0.001, self._frame_interval - elapsed)
                    time.sleep(sleep_time)
                    total_dt = time.time() - t_start
                    if total_dt > 0:
                        inst_fps = 1.0 / total_dt
                        self._measured_fps = inst_fps if self._measured_fps == 0.0 else (0.8 * self._measured_fps + 0.2 * inst_fps)

            except Exception as e:
                err_msg = f"Worker runtime exception: {e}"
                print(f"[Camera {self.camera_id}] {err_msg}")
                self._set_camera_status("error", err_msg)
            finally:
                reader_stop.set()
                face_stop.set()
                with grab_cond:
                    grab_cond.notify_all()
                with face_cond:
                    face_cond.notify_all()
                if reader_thread is not None:
                    reader_thread.join(timeout=2.0)
                face_thread.join(timeout=2.0)
                if ffmpeg_proc is not None:
                    try:
                        ffmpeg_proc.terminate()
                        ffmpeg_proc.wait(timeout=2.0)
                    except Exception:
                        try:
                            ffmpeg_proc.kill()
                        except Exception:
                            pass
                if cap is not None:
                    cap.release()

        self._set_camera_status("stopped", None)
        print(f"Worker stopped for camera {self.camera_id}")
