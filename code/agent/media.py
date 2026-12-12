"""Creative inspection: ad copy plus vision descriptions of images and video frames."""
from __future__ import annotations
import os

import base64
import re
import subprocess
import tempfile
from pathlib import Path

from . import llm
from .store import DATASET, Store

IMG_EXT = {".jpg", ".jpeg", ".png", ".webp"}
PROMPT = ("Describe each labeled image factually in one or two short sentences: people, product, on-screen text "
          "(quote it exactly), setting/background. No speculation. Output exactly one line per image, formatted "
          "'<label>: <description>' using the given label, and nothing else.")


def _run(cmd: list[str]) -> bytes:
    return subprocess.run(cmd, check=True, capture_output=True, timeout=60).stdout


def duration_s(path: Path) -> float:
    out = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)])
    return float(out.decode().strip() or 0)


def frame_jpeg(path: Path, t: float | None = None) -> bytes:
    """Return a downscaled JPEG of an image or of the video frame at t seconds."""
    cmd = ["ffmpeg", "-v", "error"] + (["-ss", f"{t:.2f}"] if t is not None else []) + ["-i", str(path)]
    return _run(cmd + ["-frames:v", "1", "-vf", "scale='min(640,iw)':-2", "-f", "image2pipe", "-vcodec", "mjpeg", "-"])


def frame_times(dur: float, boundaries_ms: list[int] | None = None, n: int = 4) -> list[float]:
    if boundaries_ms:
        ts = sorted({b / 1000 for b in boundaries_ms})
        ts = ts[:n] if len(ts) > n else ts
    else:
        ts = [dur * (i + 0.5) / n for i in range(n)]
    return [round(min(t, max(dur - 0.1, 0)), 2) for t in ts]


def describe(frames: list[tuple[str, bytes]]) -> dict[str, str]:
    content = [{"type": "text", "text": PROMPT}]
    for label, jpg in frames:
        content.append({"type": "text", "text": f"{label}:"})
        content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpg).decode()}})
    text = llm.chat([{"role": "user", "content": content}], model=llm.VISION_MODEL(), max_tokens=500, base_url=os.environ.get("VISION_BASE_URL", "http://localhost:11434/v1") or None)["content"] or ""
    out = {}
    for label, _ in frames:
        m = re.search(rf"^\W*{re.escape(label)}\W*:\s*(.+)$", text, re.M)
        out[label] = m[1].strip() if m else ""
    if len(frames) == 1 and not out[frames[0][0]]:
        out[frames[0][0]] = re.sub(r"^\W*\w{1,12}\s*:\s*", "", " ".join(text.split()))[:400]
    return out


def mmss(t: float) -> str:
    return f"{int(t // 60):02d}:{int(t % 60):02d}"


def inspect_creative(store: Store, ad_id: str, boundaries_ms: list[int] | None = None, vision: bool = True) -> dict:
    ad = store.ad(ad_id)
    if not ad:
        return {"error": f"unknown ad {ad_id}"}
    out = {"ad_id": ad_id, "brand": ad["brand"], "ad_source": ad["ad_source"], "ad_copy": ad["ad_copy"], "cta": ad["cta"]}
    path = DATASET / ad["media_path"] if ad["media_path"] else None
    if not path or not path.exists():
        return out | {"media": "none"}
    if not vision:
        return out | {"media": path.suffix.lstrip(".")}
    try:
        if path.suffix.lower() in IMG_EXT:
            out["media"] = "image"
            out["image"] = describe([("image", frame_jpeg(path))]).get("image", "")
        else:
            dur = duration_s(path)
            ts = frame_times(dur, boundaries_ms)
            labels = [f"t={mmss(t)}" for t in ts]
            # one frame per call: small local VLMs drop multi-image label formats
            desc = {l: describe([(l, frame_jpeg(path, t))])[l] for l, t in zip(labels, ts)}
            out["media"], out["duration_s"] = "video", round(dur, 1)
            out["frames"] = [{"t": l[2:], "desc": desc.get(l, "")} for l in labels]
    except (llm.LLMError, subprocess.SubprocessError, OSError) as e:
        out["media_error"] = str(e)[:200]
    return out
