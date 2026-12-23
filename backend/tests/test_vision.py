import pytest
import time
import numpy as np
import torch
from backend.app.vision.counter import LineCounter
from backend.app.vision.face_analyzer import (
    categorize_age,
    FaceAnalyzer,
    is_frontal_face,
    is_valid_face_crop,
)
from backend.app.vision.mivolo_engine import MiVOLOEngine
from backend.app.vision.detector import PersonDetector

def test_categorize_age():
    assert categorize_age(5) == "child"
    assert categorize_age(12) == "child"
    assert categorize_age(13) == "teen"
    assert categorize_age(19) == "teen"
    assert categorize_age(20) == "young_adult"
    assert categorize_age(35) == "young_adult"
    assert categorize_age(36) == "adult"
    assert categorize_age(50) == "adult"
    assert categorize_age(51) == "senior"
    assert categorize_age(75) == "senior"
    assert categorize_age(None) == "unknown"

def test_line_counter_horizontal_line():
    counter = LineCounter(line=(0.0, 0.5, 1.0, 0.5), in_direction="right", cooldown_sec=2)

    assert counter.check_crossing(track_id=1, cx=0.5, cy=0.2) is None
    assert counter.check_crossing(track_id=1, cx=0.5, cy=0.3) is None
    res = counter.check_crossing(track_id=1, cx=0.5, cy=0.7)
    assert res in ["in", "out"]
    res2 = counter.check_crossing(track_id=1, cx=0.5, cy=0.2)
    assert res2 is None

def test_line_counter_cooldown():
    counter = LineCounter(line=(0.5, 0.0, 0.5, 1.0), in_direction="right", cooldown_sec=1)

    counter.check_crossing(track_id=42, cx=0.2, cy=0.5)
    first_cross = counter.check_crossing(track_id=42, cx=0.8, cy=0.5)
    assert first_cross is not None
    second_cross = counter.check_crossing(track_id=42, cx=0.2, cy=0.5)
    assert second_cross is None

def test_line_counter_segment_bounds():
    counter = LineCounter(line=(0.2, 0.5, 0.8, 0.5), in_direction="right", cooldown_sec=2)

    # Outside the line segment at x=0.95
    assert counter.check_crossing(track_id=99, cx=0.95, cy=0.2) is None
    assert counter.check_crossing(track_id=99, cx=0.95, cy=0.8) is None

    # Inside the actual line segment at x=0.5
    assert counter.check_crossing(track_id=100, cx=0.5, cy=0.2) is None
    cross = counter.check_crossing(track_id=100, cx=0.5, cy=0.8)
    assert cross is not None

def test_face_analyzer_aggregation():
    analyzer = FaceAnalyzer()
    analyzer._samples[99] = [
        (25, "male", 0.85),
        (27, "male", 0.90),
        (30, "female", 0.75),
    ]
    age, age_group, gender, conf = analyzer.get_final_estimate(99)
    assert age == 27
    assert age_group == "young_adult"
    assert gender == "male"
    assert conf == 0.83

def test_face_analyzer_confidence_weighted_voting():
    analyzer = FaceAnalyzer()
    analyzer._samples[101] = [
        (22, "female", 0.40),
        (23, "female", 0.42),
        (32, "male", 0.95),
    ]
    age, age_group, gender, conf = analyzer.get_final_estimate(101)
    assert gender == "male"
    assert age == 23
    assert age_group == "young_adult"

def test_face_analyzer_empty_handling():
    analyzer = FaceAnalyzer()
    age, age_group, gender, conf = analyzer.get_final_estimate(999)
    assert age is None
    assert age_group == "unknown"
    assert gender == "unknown"
    assert conf is None

def test_person_detector_device_selection():
    detector = PersonDetector()
    expected_device = "cuda:0" if torch.cuda.is_available() else "cpu"
    assert detector.device == expected_device

def test_mivolo_engine_device_and_prediction():
    pytest.importorskip("transformers")
    engine = MiVOLOEngine.get_instance()
    success = engine.initialize()
    assert success is True
    assert engine.is_ready is True
    expected_device = "cuda:0" if torch.cuda.is_available() else "cpu"
    assert engine.device == expected_device

    # Dual-input prediction (person crop + face crop)
    person_crop = np.zeros((120, 60, 3), dtype=np.uint8)
    face_crop = np.zeros((40, 40, 3), dtype=np.uint8)
    res = engine.predict(person_crop, face_crop)
    assert res is not None
    age, gender, conf = res
    assert 1 <= age <= 100
    assert gender in ("male", "female")
    assert 0.0 <= conf <= 1.0

def test_mivolo_engine_body_only_fallback():
    pytest.importorskip("transformers")
    engine = MiVOLOEngine.get_instance()
    person_crop = np.zeros((150, 75, 3), dtype=np.uint8)
    # Face crop is None (e.g. person turned around / face occluded)
    res = engine.predict(person_crop, face_crop=None)
    assert res is not None
    age, gender, conf = res
    assert 1 <= age <= 100
    assert gender in ("male", "female")


def test_is_frontal_face_geometry():
    bbox = np.array([10.0, 10.0, 70.0, 80.0])
    # Valid frontal 5-point landmarks
    valid_kps = np.array([
        [25.0, 30.0],  # left eye
        [55.0, 30.0],  # right eye
        [40.0, 45.0],  # nose
        [30.0, 62.0],  # left mouth
        [50.0, 62.0],  # right mouth
    ])
    assert is_frontal_face(valid_kps, bbox=bbox) is True

    # Upside-down / reflection artifact (mouth above eyes)
    inverted_kps = np.array([
        [25.0, 62.0],
        [55.0, 62.0],
        [40.0, 45.0],
        [30.0, 30.0],
        [50.0, 30.0],
    ])
    assert is_frontal_face(inverted_kps, bbox=bbox) is False

    # Profile face (nose pushed far past right eye)
    profile_kps = np.array([
        [20.0, 30.0],
        [35.0, 30.0],
        [55.0, 45.0],
        [30.0, 62.0],
        [45.0, 62.0],
    ])
    assert is_frontal_face(profile_kps, bbox=bbox) is False


def test_is_valid_face_crop_glare_and_flat():
    # Uniform flat tile/wall crop -> rejected
    flat = np.full((50, 50, 3), 120, dtype=np.uint8)
    assert is_valid_face_crop(flat) is False

    # Specular ceiling light glare (>45% saturated white) -> rejected
    glare = np.full((50, 50, 3), 252, dtype=np.uint8)
    glare[:10, :10] = 20
    assert is_valid_face_crop(glare) is False

    # Textured sharp crop -> accepted
    rng = np.random.default_rng(42)
    textured = rng.integers(30, 200, size=(50, 50, 3), dtype=np.uint8)
    assert is_valid_face_crop(textured, min_variance=10.0) is True


def test_face_analyzer_respects_threshold_even_when_forced():
    class FakeFace:
        det_score = 0.55
        bbox = np.array([10.0, 10.0, 60.0, 70.0])
        kps = np.array([
            [22.0, 28.0],
            [48.0, 28.0],
            [35.0, 42.0],
            [26.0, 56.0],
            [44.0, 56.0],
        ])
        age = 29
        gender = 1

    class FakeApp:
        def __init__(self):
            self.calls = 0

        def get(self, img):
            self.calls += 1
            return [FakeFace()]

    analyzer = FaceAnalyzer(model_name="buffalo_s", confidence_threshold=0.70, lazy_init=True)
    analyzer._initialized = True
    analyzer.active_model = "buffalo_s"
    analyzer.app = FakeApp()

    rng = np.random.default_rng(7)
    person_crop = rng.integers(30, 200, size=(200, 100, 3), dtype=np.uint8)

    res = analyzer.analyze_crop(track_id=1, person_crop=person_crop, force=True)
    assert res is None
    assert 1 not in analyzer._samples
    assert 1 not in analyzer._latest_face_info
    # Should only search upper head region once, never fallback to full body
    assert analyzer.app.calls == 1


def test_line_counter_hysteresis_and_no_split_double_count():
    # Horizontal line left->right (0.0, 0.5) -> (1.0, 0.5)
    # With in_direction="right", normal points up (negative y) -> moving y=0.7 -> y=0.3 is "in"
    counter = LineCounter(line=(0.0, 0.5, 1.0, 0.5), in_direction="right", cooldown_sec=10)

    # 1. Jitter right on the line (within 0.008 dead-zone) should NOT count
    assert counter.check_crossing(track_id=5, cx=0.5, cy=0.503) is None
    assert counter.check_crossing(track_id=5, cx=0.5, cy=0.497) is None
    assert counter.check_crossing(track_id=5, cx=0.5, cy=0.502) is None

    # 2. Smooth walk from bottom (y=0.7) to top (y=0.3) with separate feet & center
    # Should count exactly ONCE as "in", never double-count feet then center
    events = []
    steps = [
        (0.70, 0.80),
        (0.60, 0.70),
        (0.52, 0.62),
        (0.45, 0.55),
        (0.38, 0.48),
        (0.30, 0.40),
    ]
    for cy, by in steps:
        ev = counter.check_crossing(track_id=7, cx=0.5, cy=cy, bottom_x=0.5, bottom_y=by)
        if ev is not None:
            events.append(ev)

    assert events == ["in"]


def test_worker_static_ghost_filter():
    from backend.app.vision.worker import CameraWorker

    worker = CameraWorker(camera_id=99, source="0")

    # 1. Stationary reflection at (0.31, 0.35) with conf=0.50 -> becomes static ghost at 6 hits
    for _ in range(6):
        meta = worker._update_track_meta(tid=17, cx=0.31, cy=0.35, p_conf=0.50)
    assert meta["is_static_ghost"] is True

    # 2. Moving person who walks in (>= 0.015 displacement) and then pauses -> never flagged as ghost
    for i in range(8):
        cx = 0.20 + (0.01 * i if i < 4 else 0.04)
        meta_real = worker._update_track_meta(tid=18, cx=cx, cy=0.50, p_conf=0.50)
    assert meta_real["is_static_ghost"] is False


def test_read_ppm_frame():
    import io
    from backend.app.vision.worker import _read_ppm_frame

    # 2x2 RGB image: top-left red (255,0,0), top-right green (0,255,0), bottom-left blue (0,0,255), bottom-right white
    rgb = bytes([
        255, 0, 0,   0, 255, 0,
        0, 0, 255,   255, 255, 255,
    ])
    stream = io.BytesIO(b"P6\n2 2\n255\n" + rgb)
    bgr = _read_ppm_frame(stream)
    assert bgr is not None
    assert bgr.shape == (2, 2, 3)
    # RGB(255,0,0) -> BGR(0,0,255)
    assert tuple(bgr[0, 0]) == (0, 0, 255)
    assert tuple(bgr[1, 0]) == (255, 0, 0)
