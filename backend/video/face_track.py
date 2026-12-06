"""Dynamic face tracking for vertical crops.

Samples the clip a few times per second, splits it into camera shots, follows
one speaker per shot, and turns the result into a short list of crop-center
keyframes: long holds, short pans when the speaker moves, and hard jumps at
shot cuts or speaker switches. The keyframes become a time-based FFmpeg crop
expression (see `cx_expression`), so the crop follows the speaker instead of
staying wherever the face was on average.

It also reports whether the clip shows two speakers far apart for most of
its length, so the renderer can stack them (dual-face layout), and where a
stationary webcam sits for streamer layouts.
"""

import logging
import os
from statistics import median
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("cheat-clip-pro.face-track")

SAMPLE_FPS = 4.0
DETECT_WIDTH = 640
SHOT_CUT_CORRELATION = 0.55
MIN_FACE_WIDTH = 0.035
DEADZONE = 0.05          # ignore speaker moves smaller than 5% of the frame width
SETTLE_SECONDS = 1.0     # a move must last this long before the crop follows
PAN_SECONDS = 0.6
JUMP_DISTANCE = 0.25     # moves larger than this are cuts, not pans
SWITCH_HOLD_SECONDS = 1.5
SWITCH_SIZE_RATIO = 1.3
DUAL_MIN_SEPARATION = 0.35
DUAL_MIN_SHARE = 0.6
MAX_KEYFRAMES = 80

Keyframe = Tuple[float, float]


def _make_detector(cv2_mod):
    """Return a callable(frame) -> list of face dicts, or None when no detector loads."""
    from backend.video_engine import BASE_DIR, YUNET_MODEL_PATH

    for cand in (YUNET_MODEL_PATH, BASE_DIR / "face_detection_yunet.onnx"):
        if cand.exists():
            try:
                yunet = cv2_mod.FaceDetectorYN.create(str(cand), "", (320, 320), 0.65, 0.3, 5000)
            except Exception as e:  # pragma: no cover - depends on OpenCV build
                logger.warning(f"YuNet unavailable for face tracking: {e}")
                break

            def detect(frame) -> List[Dict[str, float]]:
                fh, fw = frame.shape[:2]
                yunet.setInputSize((fw, fh))
                _, faces = yunet.detect(frame)
                found = []
                if faces is not None:
                    for f in faces:
                        x, y, w, h = (float(v) for v in f[0:4])
                        if w / fw >= MIN_FACE_WIDTH:
                            found.append({
                                "cx": (x + w / 2.0) / fw,
                                "cy": (y + h / 2.0) / fh,
                                "w": w / fw,
                                "h": h / fh,
                            })
                return found

            return detect

    cascade_path = os.path.join(getattr(getattr(cv2_mod, "data", None), "haarcascades", "") or "",
                                "haarcascade_frontalface_default.xml")
    if os.path.exists(cascade_path):
        cascade = cv2_mod.CascadeClassifier(cascade_path)
        if not cascade.empty():
            def detect_haar(frame) -> List[Dict[str, float]]:
                fh, fw = frame.shape[:2]
                gray = cv2_mod.cvtColor(frame, cv2_mod.COLOR_BGR2GRAY)
                min_sz = max(32, int(fh * 0.08))
                faces = cascade.detectMultiScale(gray, 1.1, 6, minSize=(min_sz, min_sz))
                return [
                    {"cx": (x + w / 2.0) / fw, "cy": (y + h / 2.0) / fh, "w": w / fw, "h": h / fh}
                    for (x, y, w, h) in faces
                ]
            return detect_haar
    return None


def sample_video(video_path: str, sample_fps: float = SAMPLE_FPS) -> List[Dict[str, Any]]:
    """Read the clip at `sample_fps` and return [{t, faces, cut}] samples."""
    import cv2

    detect = _make_detector(cv2)
    if detect is None:
        return []
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return []
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    step = max(1, int(round(fps / sample_fps)))
    samples: List[Dict[str, Any]] = []
    prev_hist = None
    idx = 0
    try:
        while True:
            if not cap.grab():
                break
            if idx % step == 0:
                ok, frame = cap.retrieve()
                if ok and frame is not None:
                    h, w = frame.shape[:2]
                    if w > DETECT_WIDTH:
                        frame = cv2.resize(frame, (DETECT_WIDTH, int(h * DETECT_WIDTH / w)))
                    small = cv2.resize(frame, (64, 36))
                    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
                    hist = cv2.calcHist([hsv], [0, 1], None, [16, 16], [0, 180, 0, 256])
                    cv2.normalize(hist, hist)
                    cut = False
                    if prev_hist is not None:
                        corr = cv2.compareHist(prev_hist, hist, cv2.HISTCMP_CORREL)
                        cut = corr < SHOT_CUT_CORRELATION
                    prev_hist = hist
                    try:
                        faces = detect(frame)
                    except Exception:
                        faces = []
                    samples.append({"t": idx / fps, "faces": faces, "cut": cut})
            idx += 1
    finally:
        cap.release()
    return samples


def split_shots(samples: Sequence[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    shots: List[List[Dict[str, Any]]] = []
    for s in samples:
        if not shots or s.get("cut"):
            shots.append([])
        shots[-1].append(s)
    return shots


def _area(f: Dict[str, float]) -> float:
    return f["w"] * f["h"]


def _primary_score(f: Dict[str, float]) -> float:
    return _area(f) * (1.0 - 0.35 * abs(f["cx"] - 0.5))


def follow_speaker(shot: Sequence[Dict[str, Any]], sample_fps: float = SAMPLE_FPS) -> List[Optional[float]]:
    """Per-sample target cx for one shot, sticking to one face until another clearly dominates.

    Returns None for samples before any face is seen.
    """
    hold_n = max(2, int(round(SWITCH_HOLD_SECONDS * sample_fps)))
    locked: Optional[Dict[str, float]] = None
    challenger_streak = 0
    miss_streak = 0
    targets: List[Optional[float]] = []
    for s in shot:
        faces = s.get("faces") or []
        if not faces:
            miss_streak += 1
            targets.append(locked["cx"] if locked else None)
            continue
        if locked is None:
            locked = max(faces, key=_primary_score)
            targets.append(locked["cx"])
            continue
        near = [f for f in faces if abs(f["cx"] - locked["cx"]) < 0.12 and abs(f["cy"] - locked["cy"]) < 0.2]
        current = max(near, key=_area) if near else None
        others = [f for f in faces if f is not current]
        biggest_other = max(others, key=_area) if others else None

        if current is None:
            miss_streak += 1
            if miss_streak >= hold_n and biggest_other is not None:
                locked = biggest_other
                miss_streak = 0
                challenger_streak = 0
            targets.append(locked["cx"])
            continue

        miss_streak = 0
        if biggest_other is not None and _area(biggest_other) > SWITCH_SIZE_RATIO * _area(current):
            challenger_streak += 1
        else:
            challenger_streak = 0
        if challenger_streak >= hold_n and biggest_other is not None:
            locked = biggest_other
            challenger_streak = 0
        else:
            locked = current
        targets.append(locked["cx"])
    return targets


def _fill_gaps(values: List[Optional[float]], fallback: float) -> List[float]:
    first = next((v for v in values if v is not None), fallback)
    out: List[float] = []
    last = first
    for v in values:
        if v is not None:
            last = v
        out.append(last)
    return out


def shot_keyframes(times: Sequence[float], targets: Sequence[float], sample_fps: float = SAMPLE_FPS) -> List[Keyframe]:
    """Hold the crop still and only move it once the speaker has settled somewhere new."""
    if not times:
        return []
    settle_n = max(1, int(round(SETTLE_SECONDS * sample_fps)))
    cur = float(median(targets[: max(1, min(4, len(targets)))]))
    keys: List[Keyframe] = [(times[0], cur)]
    pending: List[int] = []
    for i, x in enumerate(targets):
        if abs(x - cur) > DEADZONE:
            if pending and abs(x - targets[pending[0]]) > JUMP_DISTANCE:
                pending = []
            pending.append(i)
            if len(pending) >= settle_n:
                new = float(median([targets[j] for j in pending]))
                t0 = times[pending[0]]
                if abs(new - cur) > JUMP_DISTANCE:
                    keys.append((t0, cur))
                    keys.append((t0 + 0.04, new))
                else:
                    keys.append((t0, cur))
                    keys.append((t0 + PAN_SECONDS, new))
                cur = new
                pending = []
        else:
            pending = []
    return keys


def _normalize_keyframes(keys: List[Keyframe]) -> List[Keyframe]:
    """Sort, make times strictly increasing, drop redundant holds, cap the count."""
    out: List[Keyframe] = []
    for t, x in sorted(keys, key=lambda k: k[0]):
        x = round(max(0.0, min(1.0, x)), 4)
        t = round(max(0.0, t), 3)
        if out and t <= out[-1][0]:
            t = round(out[-1][0] + 0.01, 3)
        out.append((t, x))
    # Drop middle keyframes of three equal values in a row (pure holds).
    pruned: List[Keyframe] = []
    for i, k in enumerate(out):
        if 0 < i < len(out) - 1 and out[i - 1][1] == k[1] == out[i + 1][1]:
            continue
        pruned.append(k)
    while len(pruned) > MAX_KEYFRAMES:
        # Merge the smallest move into a hold until under the cap.
        diffs = [(abs(pruned[i + 1][1] - pruned[i][1]), i) for i in range(len(pruned) - 1)]
        _, i = min(diffs)
        pruned[i + 1] = (pruned[i + 1][0], pruned[i][1])
        pruned = _normalize_keyframes_no_cap(pruned)
    return pruned


def _normalize_keyframes_no_cap(keys: List[Keyframe]) -> List[Keyframe]:
    pruned: List[Keyframe] = []
    for i, k in enumerate(keys):
        if 0 < i < len(keys) - 1 and keys[i - 1][1] == k[1] == keys[i + 1][1]:
            continue
        pruned.append(k)
    return pruned


def build_track(samples: Sequence[Dict[str, Any]], sample_fps: float = SAMPLE_FPS, fallback_cx: float = 0.5) -> Dict[str, Any]:
    """Turn samples into crop keyframes plus dual-speaker and coverage stats."""
    keys: List[Keyframe] = []
    prev_end = fallback_cx
    for shot in split_shots(samples):
        times = [s["t"] for s in shot]
        raw = follow_speaker(shot, sample_fps)
        if all(v is None for v in raw):
            targets = [prev_end] * len(shot)
        else:
            targets = _fill_gaps(raw, prev_end)
        shot_keys = shot_keyframes(times, targets, sample_fps)
        if keys and shot_keys:
            # Hard cut: hold the old position right up to the new shot.
            keys.append((max(keys[-1][0], shot_keys[0][0] - 0.01), keys[-1][1]))
        keys.extend(shot_keys)
        if shot_keys:
            prev_end = shot_keys[-1][1]

    with_faces = [s for s in samples if s.get("faces")]
    dual_samples = []
    for s in with_faces:
        big = sorted((f for f in s["faces"] if f["w"] >= 0.05), key=_area, reverse=True)[:2]
        if len(big) == 2 and abs(big[0]["cx"] - big[1]["cx"]) >= DUAL_MIN_SEPARATION:
            left, right = sorted(big, key=lambda f: f["cx"])
            dual_samples.append((left, right))

    dual = None
    if with_faces and len(dual_samples) / len(with_faces) >= DUAL_MIN_SHARE and len(dual_samples) >= 3:
        def med(side: int, key: str) -> float:
            return round(float(median(p[side][key] for p in dual_samples)), 4)
        dual = {
            "left": {k: med(0, k) for k in ("cx", "cy", "w", "h")},
            "right": {k: med(1, k) for k in ("cx", "cy", "w", "h")},
            "share": round(len(dual_samples) / len(with_faces), 3),
        }

    all_cy = [f["cy"] for s in with_faces for f in s["faces"]]
    return {
        "keyframes": _normalize_keyframes(keys),
        "cy": round(float(median(all_cy)), 4) if all_cy else None,
        "face_coverage": round(len(with_faces) / len(samples), 3) if samples else 0.0,
        "shots": len(split_shots(samples)),
        "dual": dual,
    }


def find_stationary_facecam(samples: Sequence[Dict[str, Any]], min_share: float = 0.4) -> Optional[Dict[str, float]]:
    """Locate a webcam that stays in one place (streamer layouts).

    Returns the median face box of the largest cluster of faces that appears
    in at least `min_share` of the samples, or None.
    """
    faces = [f for s in samples for f in (s.get("faces") or [])]
    if not samples or len(faces) < 4:
        return None
    best: List[Dict[str, float]] = []
    for ref in faces:
        near = [g for g in faces if abs(g["cx"] - ref["cx"]) < 0.045 and abs(g["cy"] - ref["cy"]) < 0.065]
        if len(near) > len(best):
            best = near
    if len(best) < max(4, int(len(samples) * min_share)):
        return None
    return {k: round(float(median(f[k] for f in best)), 4) for k in ("cx", "cy", "w", "h")}


def cx_expression(keyframes: Sequence[Keyframe]) -> str:
    """FFmpeg expression of `t` that interpolates the crop center (0-1) linearly between keyframes."""
    keys = list(keyframes)
    if not keys:
        return "0.5"
    if len(keys) == 1:
        return f"{keys[0][1]:.4f}"
    expr = f"{keys[-1][1]:.4f}"
    for (t0, x0), (t1, x1) in reversed(list(zip(keys[:-1], keys[1:]))):
        if x0 == x1:
            seg = f"{x0:.4f}"
        else:
            span = max(0.001, t1 - t0)
            seg = f"({x0:.4f}+({x1 - x0:.4f})*(t-{t0:.3f})/{span:.3f})"
        expr = f"if(lt(t,{t1:.3f}),{seg},{expr})"
    return f"if(lt(t,{keys[0][0]:.3f}),{keys[0][1]:.4f},{expr})"


def analyze_clip(video_path: str) -> Optional[Dict[str, Any]]:
    """Run sampling + tracking for a clip file. Returns None when it cannot run."""
    if not video_path or not os.path.exists(video_path):
        return None
    try:
        samples = sample_video(video_path)
    except Exception as e:
        logger.warning(f"Face tracking sampling failed: {e}")
        return None
    if not samples:
        return None
    track = build_track(samples)
    track["facecam"] = find_stationary_facecam(samples)
    logger.info(
        f"Face track: {len(track['keyframes'])} keyframes, {track['shots']} shots, "
        f"coverage {track['face_coverage']:.0%}, dual={'yes' if track['dual'] else 'no'}, "
        f"facecam={'yes' if track['facecam'] else 'no'}"
    )
    return track
