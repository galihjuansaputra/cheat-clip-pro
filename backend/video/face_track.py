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
# Active-speaker detection: when several faces share a shot, the one whose mouth
# moves most (relative to its own head motion) is treated as the speaker.
MOUTH_PATCH = (24, 12)    # width, height of the normalized mouth/eye patches
ACT_EMA = 0.15            # smoothing of the per-face mouth activity (~1.6 s at 4 fps)
ACT_MIN = 0.8             # below this nobody is clearly talking
ACT_RATIO = 1.6           # the talker must beat the next face by this factor
ACT_MIN_UPDATES = 6       # measurements (~1.5 s) needed before a face's activity is trusted
ACT_KEEP = 0.6            # stay on the current face while it keeps this share of the talker's activity
FACECAM_EDGE = 0.2        # a webcam sits at least this far from the frame center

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
                            item = {
                                "cx": (x + w / 2.0) / fw,
                                "cy": (y + h / 2.0) / fh,
                                "w": w / fw,
                                "h": h / fh,
                                "_box": (x, y, w, h),
                            }
                            if len(f) >= 14:
                                # Landmarks: right eye, left eye, nose, mouth right, mouth left.
                                item["_mouth"] = (float(f[10]), float(f[11]), float(f[12]), float(f[13]))
                                item["_eyes"] = (float(f[4]), float(f[5]), float(f[6]), float(f[7]))
                            found.append(item)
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
                    {"cx": (x + w / 2.0) / fw, "cy": (y + h / 2.0) / fh, "w": w / fw, "h": h / fh,
                     "_box": (float(x), float(y), float(w), float(h))}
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
                    full = frame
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
                    if len(faces) >= 2:
                        # Mouth patches come from the full-resolution frame: in wide
                        # group shots faces are only ~25 px at detection size.
                        gray = cv2.cvtColor(full, cv2.COLOR_BGR2GRAY)
                        scale = full.shape[1] / float(frame.shape[1])
                        for f in faces:
                            _attach_patches(cv2, gray, f, scale)
                    for f in faces:
                        for k in ("_box", "_mouth", "_eyes"):
                            f.pop(k, None)
                    samples.append({"t": idx / fps, "faces": faces, "cut": cut})
            idx += 1
    finally:
        cap.release()
    annotate_activity(samples)
    return samples


def _attach_patches(cv2_mod, gray, f: Dict[str, Any], scale: float = 1.0) -> None:
    """Store small normalized mouth and eye-band patches on a face (numpy arrays)."""
    import numpy as np

    x, y, w, h = (v * scale for v in f["_box"])
    if "_mouth" in f:
        mrx, mry, mlx, mly = (v * scale for v in f["_mouth"])
        mx0, mx1 = min(mrx, mlx) - 0.08 * w, max(mrx, mlx) + 0.08 * w
        my = (mry + mly) / 2.0
        my0, my1 = my - 0.12 * h, my + 0.16 * h
        erx, ery, elx, ely = (v * scale for v in f["_eyes"])
        ex0, ex1 = min(erx, elx) - 0.1 * w, max(erx, elx) + 0.1 * w
        ey = (ery + ely) / 2.0
        ey0, ey1 = ey - 0.1 * h, ey + 0.1 * h
    else:
        mx0, mx1, my0, my1 = x + 0.25 * w, x + 0.75 * w, y + 0.65 * h, y + 0.95 * h
        ex0, ex1, ey0, ey1 = x + 0.15 * w, x + 0.85 * w, y + 0.25 * h, y + 0.45 * h
    gh, gw = gray.shape[:2]

    def patch(x0, x1, y0, y1):
        x0, x1 = int(max(0, x0)), int(min(gw, x1))
        y0, y1 = int(max(0, y0)), int(min(gh, y1))
        if x1 - x0 < 4 or y1 - y0 < 3:
            return None
        p = cv2_mod.resize(gray[y0:y1, x0:x1], MOUTH_PATCH).astype(np.float32)
        return p - float(p.mean())

    f["mouth_patch"] = patch(mx0, mx1, my0, my1)
    f["eye_patch"] = patch(ex0, ex1, ey0, ey1)


def annotate_activity(samples: Sequence[Dict[str, Any]]) -> None:
    """Give each face a smoothed mouth-activity score `act` and drop the patches.

    Faces are matched to the nearest face of the previous sample. Activity is how
    much the mouth patch changed minus how much the eye band changed, so nodding
    or walking does not count as talking. Only computed when a sample has 2+ faces.
    """
    import numpy as np

    prev: List[Dict[str, Any]] = []
    for s in samples:
        faces = s.get("faces") or []
        if s.get("cut"):
            prev = []
        for f in faces:
            mp, ep = f.pop("mouth_patch", None), f.pop("eye_patch", None)
            match = None
            best = 1e9
            for g in prev:
                d = abs(g["cx"] - f["cx"]) + abs(g["cy"] - f["cy"])
                if d < best and abs(g["cx"] - f["cx"]) < 0.06 and abs(g["cy"] - f["cy"]) < 0.1:
                    best, match = d, g
            raw = None
            if match is not None and mp is not None and match.get("_mp") is not None:
                mouth_change = float(np.mean(np.abs(mp - match["_mp"])))
                eye_change = 0.0
                if ep is not None and match.get("_ep") is not None:
                    eye_change = float(np.mean(np.abs(ep - match["_ep"])))
                raw = max(0.0, mouth_change - eye_change)
            prev_act = match.get("act") if match is not None else None
            n = match.get("act_n", 0) if match is not None else 0
            if raw is None:
                act = prev_act
            elif prev_act is None:
                # Start from zero so one noisy first measurement cannot win.
                act, n = ACT_EMA * raw, 1
            else:
                act, n = ACT_EMA * raw + (1.0 - ACT_EMA) * prev_act, n + 1
            if act is not None:
                f["act"] = round(act, 3)
                f["act_n"] = n
            f["_mp"], f["_ep"] = mp, ep
        # Patches are only needed by the next sample.
        for g in prev:
            g.pop("_mp", None)
            g.pop("_ep", None)
        prev = faces
    for g in prev:
        g.pop("_mp", None)
        g.pop("_ep", None)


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


def _clear_talker(faces: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The face whose mouth clearly moves most, or None when it is not clear."""
    scored = sorted(
        (f for f in faces if f.get("act") is not None and f.get("act_n", ACT_MIN_UPDATES) >= ACT_MIN_UPDATES),
        key=lambda f: f["act"], reverse=True,
    )
    if len(faces) < 2 or not scored:
        return None
    top = scored[0]
    second = scored[1]["act"] if len(scored) > 1 else 0.0
    if top["act"] >= ACT_MIN and top["act"] >= ACT_RATIO * max(second, 0.5):
        return top
    return None


def _first_talker(shot: Sequence[Dict[str, Any]], start: int, faces: Sequence[Dict[str, Any]], lookahead: int) -> Optional[Dict[str, Any]]:
    """Pick the opening face from whoever talks first in the next few samples.

    Activity needs a couple of samples to build up, so at the start of a shot
    nobody is a clear talker yet; the clip is processed offline, so look ahead.
    """
    for s in shot[start:start + lookahead]:
        talker = _clear_talker(s.get("faces") or [])
        if talker is not None:
            near = [f for f in faces if abs(f["cx"] - talker["cx"]) < 0.12 and abs(f["cy"] - talker["cy"]) < 0.2]
            return max(near, key=_area) if near else None
    return None


def follow_speaker(shot: Sequence[Dict[str, Any]], sample_fps: float = SAMPLE_FPS) -> List[Optional[float]]:
    """Per-sample target cx for one shot, sticking to one face until another clearly dominates.

    Returns None for samples before any face is seen.
    """
    hold_n = max(2, int(round(SWITCH_HOLD_SECONDS * sample_fps)))
    locked: Optional[Dict[str, float]] = None
    challenger_streak = 0
    miss_streak = 0
    targets: List[Optional[float]] = []
    for i, s in enumerate(shot):
        faces = s.get("faces") or []
        if not faces:
            miss_streak += 1
            targets.append(locked["cx"] if locked else None)
            continue
        if locked is None:
            locked = _first_talker(shot, i, faces, len(shot)) or max(faces, key=_primary_score)
            targets.append(locked["cx"])
            continue
        near = [f for f in faces if abs(f["cx"] - locked["cx"]) < 0.12 and abs(f["cy"] - locked["cy"]) < 0.2]
        current = max(near, key=_area) if near else None

        talker = _clear_talker(faces)
        if talker is not None:
            # Someone is clearly talking: follow them, but only switch away from the
            # current face once the talker has stayed ahead for the hold time.
            if current is not None and (
                talker is current or (current.get("act") or 0.0) >= ACT_KEEP * talker["act"]
            ):
                miss_streak = 0
                challenger_streak = 0
                locked = current
            elif current is None and miss_streak + 1 < hold_n:
                miss_streak += 1
            else:
                miss_streak = 0
                challenger_streak += 1
                if challenger_streak >= hold_n:
                    locked = talker
                    challenger_streak = 0
                elif current is not None:
                    locked = current
            targets.append(locked["cx"])
            continue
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
        # With mouth activity available, a bigger face is not a reason to move:
        # only a clear talker (handled above) may take the crop.
        has_activity = any(f.get("act") is not None for f in faces)
        if (not has_activity and biggest_other is not None
                and _area(biggest_other) > SWITCH_SIZE_RATIO * _area(current)):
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
    cam = {k: round(float(median(f[k] for f in best)), 4) for k in ("cx", "cy", "w", "h")}
    # A webcam overlay sits toward an edge or corner. A still face near the center
    # is just a static camera on a seated speaker (interviews, podcasts).
    if abs(cam["cx"] - 0.5) < FACECAM_EDGE and abs(cam["cy"] - 0.5) < FACECAM_EDGE:
        return None
    return cam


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
