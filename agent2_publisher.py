import asyncio
import json
import math
import re
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import edge_tts
import numpy as np
from dotenv import load_dotenv
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from moviepy import (
    AudioFileClip,
    CompositeVideoClip,
    ImageClip,
    VideoFileClip,
    concatenate_videoclips,
    vfx,
)
from moviepy.audio.AudioClip import CompositeAudioClip
from PIL import Image, ImageDraw, ImageFont

try:
    import cv2
except ImportError:  # logo removal and cut detection are skipped if OpenCV is missing
    cv2 = None

load_dotenv()

SCOPES = [
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
    "https://www.googleapis.com/auth/youtube.upload",
]
CLIENT_SECRETS_FILE = "client_secret.json"
TOKEN_FILE = "token.json"
VOICE = "en-US-AndrewMultilingualNeural"
VOICE_RATE = "+4%"     # a little faster than normal speech keeps the energy up (was -3%)
VOICE_PITCH = "-2Hz"
LOUDNESS_TARGET = -14  # LUFS: normal loudness for Shorts. The old video measured about -21 (too quiet)

FRAME_W, FRAME_H = 1080, 1920
OUTPUT_FPS = 30

# --- Gemini logo removal (inpainting, no cropping, no zoom) -----------------
REMOVE_LOGO = True
LOGO_CENTER_X = 0.8326
LOGO_CENTER_Y = 0.9059
LOGO_RADIUS = 0.034
LOGO_GROW_PX_AT_720 = 5

# --- Scheduled publishing (best time from Studio: "When your viewers are on YouTube") ---
SCHEDULE_PUBLISH = True       # True = YouTube makes the video public by itself at POST_TIME_IST
POST_TIME_IST = "20:00"       # your viewers are most active about 8-10 PM IST
MIN_LEAD_MINUTES = 30         # if less than this is left today, it is scheduled for tomorrow
IST = timezone(timedelta(hours=5, minutes=30))

# --- Automation ---------------------------------------------------------------
AUTO_UPLOAD = True            # upload automatically as PRIVATE when the video is finished
CONFIRM_CLIP_ORDER = False    # True = ask "is this clip order right?" before editing
UPLOAD_CHUNK_BYTES = 4 * 1024 * 1024   # video is sent in 4 MB pieces, so a drop only costs one piece
UPLOAD_MAX_RETRIES = 10

# --- Sync settings ----------------------------------------------------------
LEAD = 0.10            # a picture cut lands this many seconds BEFORE the first word of its sentence
BEAT_PAD_START = 0.05  # voice kept before the first word of a beat
BEAT_PAD_END = 0.20    # voice kept after the last word of a beat
BEAT_GAP = 0.10        # extra silence between beats
SEG_MIN_SPEED = 0.75   # a shot inside a clip may play up to 25% slower ...
SEG_MAX_VALID = 1.50   # ... and a cut is only moved if its shot needs at most this speed-up
SEG_MAX_APPLY = 1.25   # shots are sped up at most 25%; the rest is trimmed off the shot's end
MIN_SPEED = 0.85       # whole-clip fallback limits
MAX_SPEED = 1.20
CUT_MATCH_TOLERANCE = 0.30  # a clip cut is only moved to a sentence start if they are this close (fraction of the beat)

# --- Subtitles ----------------------------------------------------------------
CAPTION_FONT_SIZE = 68
CAPTION_MAX_WORDS = 4
CAPTION_MAX_CHARS = 18
CAPTION_HIGHLIGHT = (255, 215, 0, 255)
HOOK_FONT_SIZE = 72


# ---------------------------------------------------------------------------
# Project + clips
# ---------------------------------------------------------------------------

def get_latest_project_dir() -> Path:
    projects = sorted(Path("projects").glob("short_*"))
    if not projects:
        raise FileNotFoundError("No project folder found. Run agent1_strategist.py first.")
    return projects[-1]


def auto_collect_clips(raw_dir: Path, expected_count: int = 4) -> list[Path]:
    """Uses clips already in raw_clips; otherwise takes the newest ones from Downloads."""
    raw_dir.mkdir(parents=True, exist_ok=True)
    existing = list(raw_dir.glob("*.mp4"))
    if existing:
        print(f"Using {len(existing)} clip(s) found in {raw_dir}")
        return existing

    downloads_dir = Path.home() / "Downloads"
    recent_mp4s = sorted(
        downloads_dir.glob("*.mp4"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not recent_mp4s:
        raise FileNotFoundError(
            f"No .mp4 clips found in {raw_dir} or Downloads. Move your Gemini clips into {raw_dir}."
        )

    for src in recent_mp4s[:expected_count]:
        dest = raw_dir / src.name
        shutil.move(str(src), str(dest))
        print(f"Auto-moved from Downloads: {src.name} -> {dest}")

    return list(raw_dir.glob("*.mp4"))


def order_clips_by_download_time(clip_files: list[Path], beat_count: int) -> list[Path]:
    """Clip 1 = first one you downloaded = Beat 1, and so on. No renaming needed."""
    ordered = sorted(clip_files, key=lambda p: p.stat().st_mtime)
    if len(ordered) < beat_count:
        raise RuntimeError(
            f"Found {len(ordered)} clip(s) but the script has {beat_count} beats. "
            f"Add the missing clip(s) to raw_clips."
        )
    if len(ordered) > beat_count:
        print(f"WARNING: {len(ordered)} clips found, script has {beat_count} beats. Using the newest {beat_count}.")
        ordered = ordered[-beat_count:]
    return ordered


# ---------------------------------------------------------------------------
# Voice: one audio file per beat, so every beat start is exact
# ---------------------------------------------------------------------------

def estimate_word_timings(full_text: str, total_dur: float) -> list[dict]:
    """Fallback when edge-tts gives no word timings: spread words across the audio by length."""
    words = full_text.split()
    if not words or total_dur <= 0:
        return []
    weights = []
    for w in words:
        wt = len(w) + 1
        if w[-1] in ".!?":
            wt += 4
        elif w[-1] in ",;:":
            wt += 2
        weights.append(wt)
    total_w = sum(weights)
    t = 0.0
    out = []
    for w, wt in zip(words, weights):
        d = total_dur * wt / total_w
        out.append({"word": w, "start": t, "end": t + d})
        t += d
    return out


# If the main voice keeps failing, the next one is tried. All beats always use the SAME voice.
VOICES = [VOICE, "en-US-AndrewNeural", "en-US-BrianNeural", "en-US-GuyNeural"]


async def _synth_once(text: str, out_path: Path, voice: str, word_boundary: bool) -> list[dict]:
    kwargs = dict(rate=VOICE_RATE, pitch=VOICE_PITCH)
    if word_boundary:
        # Newer edge-tts versions only send sentence timings unless WordBoundary is requested.
        try:
            communicate = edge_tts.Communicate(text, voice, boundary="WordBoundary", **kwargs)
        except TypeError:
            communicate = edge_tts.Communicate(text, voice, **kwargs)
    else:
        communicate = edge_tts.Communicate(text, voice, **kwargs)

    words = []
    got_audio = False
    with open(out_path, "wb") as f:
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                got_audio = True
                f.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                start_sec = chunk["offset"] / 10_000_000
                dur_sec = chunk["duration"] / 10_000_000
                words.append({"word": chunk["text"], "start": start_sec, "end": start_sec + dur_sec})
    if not got_audio:
        raise RuntimeError("the voice service sent no audio")
    return words


async def synth_beat(text: str, out_path: Path, voice: str) -> tuple[list[dict], float]:
    """Speaks one beat with retries. Returns (word timings relative to the file start, file length)."""
    last_error = None
    for attempt in range(4):
        try:
            # first 2 tries ask for word timings; later tries are plainer (timings get estimated)
            words = await _synth_once(text, out_path, voice, word_boundary=attempt < 2)
            break
        except Exception as e:
            last_error = e
            wait = 2 * (attempt + 1)
            print(f"  Voice service problem ({type(e).__name__}). Retry {attempt + 1}/4 in {wait}s...")
            await asyncio.sleep(wait)
    else:
        raise RuntimeError(f"Voice '{voice}' failed 4 times: {last_error}")

    with AudioFileClip(str(out_path)) as a:
        dur = a.duration

    if not words:
        print("  (No word timings from edge-tts for this beat. Estimating.)")
        words = estimate_word_timings(text, dur)
    return words, dur


async def _narrate_with_voice(script_beats: list[dict], project_dir: Path, voice: str):
    beats = []
    T = 0.0
    for i, b in enumerate(script_beats):
        text = b["narration"].strip()
        f = project_dir / f"voice_beat{i + 1}.mp3"
        words, dur = await synth_beat(text, f, voice)
        a0 = max(0.0, words[0]["start"] - BEAT_PAD_START)
        a1 = min(dur, words[-1]["end"] + BEAT_PAD_END)
        abs_words = [
            {"word": w["word"], "start": T + w["start"] - a0, "end": T + w["end"] - a0}
            for w in words
        ]
        beats.append({"index": i, "text": text, "file": f, "a0": a0, "a1": a1, "T": T, "words": abs_words})
        T += (a1 - a0) + BEAT_GAP
        print(f"  Beat {i + 1} voiced ({dur:.1f}s)")
        await asyncio.sleep(0.5)  # small pause so the service is not hit too fast
    return beats, T - BEAT_GAP


async def generate_synced_narration(script_beats: list[dict], project_dir: Path):
    """Returns (beats, total_voice_length). Each beat holds its audio file, trim points,
    start time on the final timeline and its words with ABSOLUTE timings."""
    last_error = None
    for voice in VOICES:
        try:
            if voice != VOICES[0]:
                print(f"  Trying backup voice: {voice} (all beats redone with it)")
            return await _narrate_with_voice(script_beats, project_dir, voice)
        except Exception as e:
            last_error = e
            print(f"  Voice '{voice}' failed: {e}")
    raise RuntimeError(
        "Could not get a voice from the service. Try: pip install -U edge-tts, "
        f"check your internet or VPN, and run again later. Last error: {last_error}"
    )


def compute_windows(beats: list[dict], total_voice: float) -> tuple[list[float], list[float]]:
    """Picture start time and length for every beat. A beat's picture starts just
    before its first spoken word."""
    starts = [0.0]
    for bt in beats[1:]:
        starts.append(max(starts[-1] + 2.0, bt["words"][0]["start"] - LEAD))
    end = total_voice + 0.4
    windows = [
        (starts[k + 1] if k + 1 < len(starts) else end) - starts[k] for k in range(len(starts))
    ]
    return starts, windows


# ---------------------------------------------------------------------------
# Sync: camera cuts inside each clip  <->  sentence starts in the voice
# ---------------------------------------------------------------------------

def detect_cuts(path: Path, min_gap: float = 1.0, edge: float = 0.8) -> list[float]:
    """Finds hard camera cuts in a clip. Returns times (seconds) of the first frame of each new shot."""
    if cv2 is None:
        return []
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        return []
    fps = cap.get(cv2.CAP_PROP_FPS) or 24.0
    prev = None
    diffs = []
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        g = cv2.cvtColor(cv2.resize(frame, (72, 128)), cv2.COLOR_BGR2GRAY).astype(np.float32)
        if prev is not None:
            diffs.append(float(np.mean(np.abs(g - prev))))
        prev = g
    cap.release()
    if len(diffs) < 10:
        return []
    d = np.array(diffs)
    thr = max(25.0, float(np.median(d)) * 6)
    duration = (len(d) + 1) / fps
    cuts = []
    for k in range(len(d)):
        left = d[k - 1] if k > 0 else 0.0
        right = d[k + 1] if k < len(d) - 1 else 0.0
        if d[k] > thr and d[k] >= left and d[k] >= right:
            # +0.5 frame so cutting here lands on the first frame of the new shot
            t = (k + 1.5) / fps
            if edge <= t <= duration - edge and (not cuts or t - cuts[-1] >= min_gap):
                cuts.append(t)
    return cuts


def boundary_times(text: str, words: list[dict], window_start: float, window: float):
    """Times (relative to the beat's picture start) where a new sentence / clause begins."""
    tokens = text.split()
    n, m = len(words), len(tokens)
    if n == 0 or m == 0:
        return [], []

    def tok_start(j: int) -> float:
        return words[j if m == n else min(n - 1, int(j * n / m))]["start"]

    sent, clause = [], []
    for j in range(m - 1):
        last_char = tokens[j][-1]
        if last_char in ".!?":
            sent.append(tok_start(j + 1) - LEAD - window_start)
        elif last_char in ",;:":
            clause.append(tok_start(j + 1) - LEAD - window_start)

    ok = lambda x: 1.2 <= x <= window - 1.0
    sent = [x for x in sent if ok(x)]
    clause = [x for x in clause if ok(x) and all(abs(x - s) >= 1.5 for s in sent)]
    return sent, clause


def plan_anchors(cuts: list[float], sent: list[float], clause: list[float], clip_dur: float, window: float):
    """Pairs camera cuts with sentence starts. Returns [(clip_time, target_time), ...]."""
    anchors = []
    used = set()
    for b in sent + clause:  # sentence starts are tried first
        best, best_d = None, None
        for ci, c in enumerate(cuts):
            if ci in used:
                continue
            dist = abs(c / clip_dur - b / window)
            if best_d is None or dist < best_d:
                best, best_d = ci, dist
        if best is not None and best_d <= CUT_MATCH_TOLERANCE:
            used.add(best)
            anchors.append((cuts[best], b))
    anchors.sort()
    clean = []
    for a in anchors:  # both timelines must keep moving forward
        if not clean or (a[0] > clean[-1][0] + 0.5 and a[1] > clean[-1][1] + 0.5):
            clean.append(a)
    return clean


def segment_ratios(anchors, clip_dur: float, window: float) -> list[float]:
    cb = [0.0] + [a[0] for a in anchors] + [clip_dur]
    tb = [0.0] + [a[1] for a in anchors] + [window]
    return [(cb[i + 1] - cb[i]) / max(tb[i + 1] - tb[i], 0.01) for i in range(len(cb) - 1)]


def prune_anchors(anchors, clip_dur: float, window: float):
    """Drops anchors that would need an unnatural speed change."""
    anchors = list(anchors)
    while anchors:
        ratios = segment_ratios(anchors, clip_dur, window)
        bad = [i for i, r in enumerate(ratios) if r > SEG_MAX_VALID or r < SEG_MIN_SPEED]
        if not bad:
            break
        worst = max(bad, key=lambda i: abs(math.log(ratios[i])))
        anchors.pop(min(worst, len(anchors) - 1))
    return anchors


# ---------------------------------------------------------------------------
# Gemini logo removal
# ---------------------------------------------------------------------------

_mask_cache: dict = {}


def _logo_mask(w: int, h: int):
    key = (w, h)
    if key in _mask_cache:
        return _mask_cache[key]
    cx, cy, r = LOGO_CENTER_X * w, LOGO_CENTER_Y * h, LOGO_RADIUS * w
    yy, xx = np.mgrid[0:h, 0:w]
    mask = (
        (np.abs(xx - cx) / r) ** 0.85 + (np.abs(yy - cy) / r) ** 0.85 <= 1
    ).astype(np.uint8) * 255
    grow = max(2, int(round(LOGO_GROW_PX_AT_720 * w / 720)))
    mask = cv2.dilate(mask, np.ones((2 * grow + 1, 2 * grow + 1), np.uint8))
    ys, xs = np.where(mask > 0)
    pad = max(20, int(0.055 * w))
    box = (
        max(ys.min() - pad, 0), min(ys.max() + pad, h),
        max(xs.min() - pad, 0), min(xs.max() + pad, w),
    )
    _mask_cache[key] = (mask, box)
    return _mask_cache[key]


def remove_logo(frame: np.ndarray) -> np.ndarray:
    """Repaints only the small logo area from the pixels around it. Everything else is untouched."""
    h, w = frame.shape[:2]
    mask, (y0, y1, x0, x1) = _logo_mask(w, h)
    out = np.ascontiguousarray(frame).copy()
    out[y0:y1, x0:x1] = cv2.inpaint(
        np.ascontiguousarray(out[y0:y1, x0:x1]), mask[y0:y1, x0:x1], 5, cv2.INPAINT_TELEA
    )
    return out


def test_logo_removal(clip_path: Path):
    """python agent2_publisher.py --test-logo path\\to\\clip.mp4  ->  logo_test.png (before / after)"""
    if cv2 is None:
        print("OpenCV is not installed. Run: pip install opencv-python-headless")
        return
    with VideoFileClip(str(clip_path)) as v:
        frame = v.get_frame(min(1.0, max(0.0, v.duration - 0.1)))
    after = remove_logo(frame)
    h, w = frame.shape[:2]
    size = int(0.30 * w)
    crop_a = frame[h - size :, w - size :]
    crop_b = after[h - size :, w - size :]
    sheet = np.hstack([crop_a, np.full((size, 10, 3), 255, np.uint8), crop_b])
    Image.fromarray(sheet).resize((sheet.shape[1] * 2, sheet.shape[0] * 2)).save("logo_test.png")
    print("Saved logo_test.png  (left = before, right = after)")


# ---------------------------------------------------------------------------
# Subtitles: phrase-based chunks, current word highlighted
# ---------------------------------------------------------------------------

def build_beat_captions(text: str, words: list[dict]) -> list[list[dict]]:
    """Splits a beat into short phrase chunks. Never crosses a sentence or comma."""
    tokens = text.split()
    n, m = len(words), len(tokens)
    if n == 0 or m == 0:
        return []

    items = []
    for j, tok in enumerate(tokens):
        w = words[j if m == n else min(n - 1, int(j * n / m))]
        clean = tok.strip().strip('.,;:"\u201c\u201d\u2018\u2019()').upper() or tok.upper()
        items.append(
            {"text": clean, "start": w["start"], "end": w["end"], "brk": tok[-1] in ".!?,;:"}
        )

    # 1) split into phrases at punctuation, 2) split long phrases into balanced chunks
    phrases, cur = [], []
    for it in items:
        cur.append(it)
        if it["brk"]:
            phrases.append(cur)
            cur = []
    if cur:
        phrases.append(cur)

    chunks = []
    for ph in phrases:
        L = len(ph)
        chars = len(" ".join(x["text"] for x in ph))
        k = max(math.ceil(L / CAPTION_MAX_WORDS), math.ceil(chars / (CAPTION_MAX_CHARS + 2)), 1)
        k = min(k, L)
        base, extra = divmod(L, k)
        i = 0
        for c in range(k):
            size = base + (1 if c < extra else 0)
            chunks.append(ph[i : i + size])
            i += size
    return chunks


def _make_caption_clip(texts: list[str], active_idx: int, start: float, end: float, y_center: int) -> ImageClip:
    font = _load_font(["C:/Windows/Fonts/arialbd.ttf", "C:/Windows/Fonts/impact.ttf"], CAPTION_FONT_SIZE)
    probe = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    space = probe.textlength(" ", font=font)

    lines, cur, cur_w = [], [], 0.0
    for i, t in enumerate(texts):
        w = probe.textlength(t, font=font)
        add = w if not cur else space + w
        if cur and cur_w + add > 940:
            lines.append(cur)
            cur, cur_w = [i], w
        else:
            cur.append(i)
            cur_w += add
    if cur:
        lines.append(cur)

    try:
        asc, desc = font.getmetrics()
    except Exception:
        asc, desc = CAPTION_FONT_SIZE, int(CAPTION_FONT_SIZE * 0.25)
    lh = asc + desc + 12
    pad = 12
    strip_h = len(lines) * lh + 2 * pad

    img = Image.new("RGBA", (FRAME_W, strip_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    y = pad + asc
    for line in lines:
        total = sum(probe.textlength(texts[i], font=font) for i in line) + space * (len(line) - 1)
        x = (FRAME_W - total) / 2
        for i in line:
            color = CAPTION_HIGHLIGHT if i == active_idx else (255, 255, 255, 255)
            try:
                draw.text((x, y), texts[i], font=font, fill=color,
                          stroke_width=6, stroke_fill=(0, 0, 0, 255), anchor="ls")
            except ValueError:  # bitmap fallback font has no anchor support
                draw.text((x, y - asc), texts[i], font=font, fill=color,
                          stroke_width=6, stroke_fill=(0, 0, 0, 255))
            x += probe.textlength(texts[i], font=font) + space
        y += lh

    top = int(y_center - strip_h / 2)
    return (
        ImageClip(np.array(img))
        .with_start(start)
        .with_duration(max(0.08, end - start))
        .with_position((0, top))
    )


def build_caption_clips(beats: list[dict], video_end: float, y_center: int = 1320) -> tuple[list, int]:
    all_chunks = []
    for bt in beats:
        all_chunks.extend(build_beat_captions(bt["text"], bt["words"]))

    clips = []
    for ci, ch in enumerate(all_chunks):
        chunk_end = ch[-1]["end"] + 0.12
        if ci + 1 < len(all_chunks):
            chunk_end = min(chunk_end, all_chunks[ci + 1][0]["start"])  # never overlap the next chunk
        chunk_end = min(chunk_end, video_end)
        texts = [w["text"] for w in ch]
        for i, w in enumerate(ch):
            s = w["start"]
            e = ch[i + 1]["start"] if i + 1 < len(ch) else chunk_end
            e = min(max(e, s + 0.08), video_end)
            if e > s:
                clips.append(_make_caption_clip(texts, i, s, e, y_center))
    return clips, len(all_chunks)


# ---------------------------------------------------------------------------
# Hook banner text helpers
# ---------------------------------------------------------------------------

def _load_font(font_candidates: list[str], size: int):
    for path in font_candidates:
        if Path(path).exists():
            return ImageFont.truetype(path, size=size)
    print(f"WARNING: none of these fonts found {font_candidates}. Using tiny default font.")
    return ImageFont.load_default()


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> list[str]:
    words = text.split()
    if not words:
        return []
    lines = []
    current = words[0]
    for w in words[1:]:
        test = f"{current} {w}"
        bbox = draw.textbbox((0, 0), test, font=font, stroke_width=5)
        if (bbox[2] - bbox[0]) <= max_width:
            current = test
        else:
            lines.append(current)
            current = w
    lines.append(current)
    return lines


def _make_text_overlay_clip(
    text: str,
    start: float,
    end: float,
    y_center: int,
    fill_color: tuple[int, int, int, int],
    font_size: int = 68,
    font_paths: list[str] | None = None,
) -> ImageClip:
    """Renders outlined text on a transparent strip and places it at y_center."""
    if font_paths is None:
        font_paths = ["C:/Windows/Fonts/arialbd.ttf", "C:/Windows/Fonts/impact.ttf"]

    font = _load_font(font_paths, font_size)
    probe = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    lines = _wrap_text(probe, text, font, max_width=920)

    boxes = [probe.textbbox((0, 0), line, font=font, stroke_width=5) for line in lines]
    line_heights = [(b[3] - b[1]) + 14 for b in boxes]
    pad = 12
    strip_h = sum(line_heights) + 2 * pad

    img = Image.new("RGBA", (FRAME_W, strip_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    y = pad
    for line, box, lh in zip(lines, boxes, line_heights):
        x = (FRAME_W - (box[2] - box[0])) // 2 - box[0]
        draw.text(
            (x, y - box[1]),
            line,
            font=font,
            fill=fill_color,
            stroke_width=5,
            stroke_fill=(0, 0, 0, 255),
        )
        y += lh

    top = int(y_center - strip_h / 2)
    duration = max(0.2, end - start)
    return (
        ImageClip(np.array(img))
        .with_start(start)
        .with_duration(duration)
        .with_position((0, top))
    )


# ---------------------------------------------------------------------------
# Ending card + loudness
# ---------------------------------------------------------------------------

def get_choices(package: dict, last_beat_text: str):
    """The two one-word options for the ending card, e.g. ['CUT', 'JUMP']."""
    opts = package.get("choice_options")
    if isinstance(opts, list) and len(opts) == 2 and all(isinstance(o, str) and o.strip() for o in opts):
        return [o.strip().upper() for o in opts]
    m = re.search(r"comment\s+(\w+)\s+or\s+(\w+)", last_beat_text, re.I)
    if m:
        return [m.group(1).upper(), m.group(2).upper()]
    return None


def find_cta_start(beat: dict, video_end: float) -> float:
    """When the voice starts saying 'Comment ...'. The ending card appears at that moment."""
    tokens = beat["text"].split()
    words = beat["words"]
    n, m = len(words), len(tokens)
    idx = None
    for j, tok in enumerate(tokens):
        if re.sub(r"\W", "", tok).lower() == "comment":
            idx = j
    if idx is None or n == 0:
        return max(0.0, video_end - 3.0)
    w = words[idx if m == n else min(n - 1, int(idx * n / m))]
    return max(0.0, min(w["start"] - LEAD, video_end - 2.0))


def _ffmpeg_exe() -> str:
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def normalize_loudness(video_path: Path):
    """Raises the sound to normal Shorts loudness. The picture is copied untouched (fast)."""
    tmp = video_path.with_name(video_path.stem + "_norm.mp4")
    cmd = [
        _ffmpeg_exe(), "-y", "-i", str(video_path),
        "-c:v", "copy",
        "-af", f"loudnorm=I={LOUDNESS_TARGET}:TP=-1.5:LRA=11",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        "-movflags", "+faststart",
        str(tmp),
    ]
    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True,
            stdin=subprocess.DEVNULL,                                  # needed when there is no console window
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),  # no black window flashing on Windows
        )
        if r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
            tmp.replace(video_path)
            print(f"  Volume set to about {LOUDNESS_TARGET} LUFS (normal Shorts loudness)")
        else:
            print(f"  WARNING: volume step failed, video kept as it was. {r.stderr[-300:]}")
            if tmp.exists():
                tmp.unlink()
    except Exception as e:
        print(f"  WARNING: volume step failed ({e}), video kept as it was.")


# ---------------------------------------------------------------------------
# Video assembly
# ---------------------------------------------------------------------------

def fit_clip_to_window(clip, target: float, min_speed: float = MIN_SPEED, max_speed: float = MAX_SPEED):
    """Fits a piece of video into `target` seconds with a small speed change.
    Only if the speed change would be too big does it trim the end or hold the last frame."""
    d = clip.duration
    try:
        ratio = d / target  # >1: clip is longer than its window (play a bit faster)
        if ratio > max_speed:
            clip = clip.subclipped(0, target * max_speed)
            ratio = max_speed
        if ratio < min_speed:
            slowed_dur = clip.duration / min_speed
            slowed = clip.with_effects([vfx.MultiplySpeed(final_duration=slowed_dur)])
            last = slowed.get_frame(max(0.0, slowed.duration - 0.05))
            hold = ImageClip(last).with_duration(max(0.1, target - slowed_dur))
            return concatenate_videoclips([slowed, hold], method="compose")
        if abs(ratio - 1.0) < 0.02:
            return clip
        return clip.with_effects([vfx.MultiplySpeed(final_duration=target)])
    except Exception as e:
        print(f"  (Speed fit failed: {e}. Falling back to trim/loop.)")
        if d >= target:
            return clip.subclipped(0, target)
        repeats = int(target // d) + 1
        return concatenate_videoclips([clip] * repeats).subclipped(0, target)


def build_synced_beat_clip(clip, anchors, window: float):
    """Cuts the clip at its camera cuts and fits each shot so the cuts land on the voice."""
    cb = [0.0] + [a[0] for a in anchors] + [clip.duration]
    tb = [0.0] + [a[1] for a in anchors] + [window]
    parts = []
    for i in range(len(cb) - 1):
        shot = clip.subclipped(cb[i], cb[i + 1])
        parts.append(fit_clip_to_window(shot, tb[i + 1] - tb[i], SEG_MIN_SPEED, SEG_MAX_APPLY))
    return concatenate_videoclips(parts, method="compose")


def assemble_video(
    clip_files: list[Path],
    beats: list[dict],
    starts: list[float],
    windows: list[float],
    total_voice: float,
    hook_text: str,
    output_path: Path,
    report_path: Path,
    choices=None,
):
    audio_files = []
    parts = []
    for bt in beats:
        ac = AudioFileClip(str(bt["file"]))
        audio_files.append(ac)
        parts.append(ac.subclipped(bt["a0"], bt["a1"]).with_start(bt["T"]))
    narration = CompositeAudioClip(parts)

    use_cv = cv2 is not None
    use_logo_removal = REMOVE_LOGO and use_cv
    if not use_cv:
        print("WARNING: OpenCV missing, logo NOT removed and camera cuts NOT synced. Run: pip install opencv-python-headless")

    report = ["SYNC REPORT (all times in seconds)", ""]
    segments = []
    for i, (path, bt, win) in enumerate(zip(clip_files, beats, windows)):
        cuts = detect_cuts(path) if use_cv else []
        raw = VideoFileClip(str(path)).without_audio()
        clip_dur = raw.duration
        clip = raw.image_transform(remove_logo) if use_logo_removal else raw
        clip = clip.resized((FRAME_W, FRAME_H))

        sent, clause = boundary_times(bt["text"], bt["words"], starts[i], win)
        anchors = prune_anchors(plan_anchors(cuts, sent, clause, clip_dur, win), clip_dur, win)

        if anchors:
            fitted = build_synced_beat_clip(clip, anchors, win)
            mode = "synced cuts"
        else:
            fitted = fit_clip_to_window(clip, win)
            mode = "whole clip fitted"

        first_words = " ".join(bt["text"].split()[:6])
        print(f"  Beat {i + 1} ({path.name}): picture starts {starts[i]:.2f}s, window {win:.1f}s, clip {clip_dur:.1f}s -> {mode}")
        report.append(f"Beat {i + 1}: {path.name}")
        report.append(f"  starts at {starts[i]:.2f}s | window {win:.2f}s | clip {clip_dur:.2f}s | first words: \"{first_words}...\"")
        report.append(f"  camera cuts found in clip: {[round(c, 2) for c in cuts]}")
        report.append(f"  sentence starts in voice (beat time): {[round(s, 2) for s in sent]}  clause starts: {[round(s, 2) for s in clause]}")
        for ct, tt in anchors:
            print(f"      cut at clip {ct:.2f}s -> lands on voice at {starts[i] + tt:.2f}s")
            report.append(f"  ALIGNED: clip cut {ct:.2f}s -> video time {starts[i] + tt:.2f}s")
        if not anchors:
            report.append("  (no cut moved: nothing close enough to a sentence start, or no cuts found)")
        report.append("")
        segments.append(fitted)

    base_video = concatenate_videoclips(segments, method="compose")
    video_end = base_video.duration
    if use_logo_removal:
        print("  Gemini logo removed (no crop, full picture kept)")

    overlays = []
    hook_end = min(3.2, video_end)
    overlays.append(
        _make_text_overlay_clip(
            text=hook_text.upper(),
            start=0.0,
            end=hook_end,
            y_center=240,
            fill_color=(255, 215, 0, 255),
            font_size=HOOK_FONT_SIZE,
            font_paths=["C:/Windows/Fonts/impact.ttf", "C:/Windows/Fonts/arialbd.ttf"],
        )
    )
    print(f"  Hook added: '{hook_text.upper()}' (0.0s - {hook_end:.1f}s)")

    caption_clips, chunk_count = build_caption_clips(beats, video_end)
    overlays.extend(caption_clips)
    if chunk_count == 0:
        print("  WARNING: no subtitles were added.")
    else:
        print(f"  Subtitles added: {chunk_count} phrases, current word highlighted")
    # Ending card: shows the choice at the moment the voice says "Comment ..."
    cta_start = find_cta_start(beats[-1], video_end)
    line1 = f"{choices[0]} OR {choices[1]}?" if choices else "WHAT WOULD YOU DO?"
    overlays.append(
        _make_text_overlay_clip(
            text=line1, start=cta_start, end=video_end, y_center=300,
            fill_color=(255, 215, 0, 255), font_size=96,
            font_paths=["C:/Windows/Fonts/impact.ttf", "C:/Windows/Fonts/arialbd.ttf"],
        )
    )
    overlays.append(
        _make_text_overlay_clip(
            text="COMMENT YOUR CHOICE", start=cta_start, end=video_end, y_center=430,
            fill_color=(255, 255, 255, 255), font_size=58,
            font_paths=["C:/Windows/Fonts/arialbd.ttf"],
        )
    )
    print(f"  Ending card added: '{line1}' from {cta_start:.1f}s")
    report.append(f"Ending card '{line1}' starts at {cta_start:.2f}s")
    report.append(f"Total picture length {video_end:.2f}s | voice length {total_voice:.2f}s | subtitle phrases {chunk_count}")
    report_path.write_text("\n".join(report), encoding="utf-8")
    print(f"  Wrote {report_path.name}")

    final_video = CompositeVideoClip([base_video] + overlays).with_audio(narration)
    final_video.write_videofile(
        str(output_path),
        fps=OUTPUT_FPS,
        codec="libx264",
        audio_codec="aac",
        preset="veryfast",
    )

    try:
        final_video.save_frame(str(output_path.with_name("check_hook.png")), t=1.0)
        if beats:
            mid = beats[min(1, len(beats) - 1)]["words"][2]["start"] if len(beats[min(1, len(beats) - 1)]["words"]) > 2 else 6.0
            final_video.save_frame(str(output_path.with_name("check_subtitles.png")), t=min(mid, max(0.0, video_end - 0.1)))
        corner = final_video.get_frame(min(5.0, max(0.0, video_end - 0.1)))
        Image.fromarray(np.ascontiguousarray(corner)[-400:, -400:]).save(
            output_path.with_name("check_logo_corner.png")
        )
        print("  Saved check_hook.png, check_subtitles.png, check_logo_corner.png in the project folder.")
    except Exception as e:
        print(f"  (Could not save check frames: {e})")

    narration.close()
    for ac in audio_files:
        ac.close()
    final_video.close()

    normalize_loudness(output_path)


# ---------------------------------------------------------------------------
# YouTube upload
# ---------------------------------------------------------------------------

def get_youtube_upload_client():
    creds = None
    if Path(TOKEN_FILE).exists():
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRETS_FILE, SCOPES)
            creds = flow.run_local_server(port=0)
        Path(TOKEN_FILE).write_text(creds.to_json(), encoding="utf-8")
    return build("youtube", "v3", credentials=creds)


def next_publish_time(now=None) -> datetime:
    """Next POST_TIME_IST that is at least MIN_LEAD_MINUTES away."""
    now = (now or datetime.now(IST)).astimezone(IST)
    hh, mm = (int(x) for x in POST_TIME_IST.split(":"))
    t = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if t < now + timedelta(minutes=MIN_LEAD_MINUTES):
        t += timedelta(days=1)
    return t


def _with_shorts_tag(description: str) -> str:
    """YouTube decides a video is a Short from its shape (vertical, up to 3 minutes). The
    #Shorts tag is a harmless extra signal."""
    return description if "#shorts" in description.lower() else description.rstrip() + "\n\n#Shorts"


def upload_short(video_path: Path, metadata: dict, privacy_status: str = "private") -> str:
    """Uploads in small pieces and keeps going if the connection drops. Returns the video ID."""
    import httplib2
    from googleapiclient.errors import HttpError

    youtube = get_youtube_upload_client()
    body = {
        "snippet": {
            "title": metadata["title"][:95],
            "description": _with_shorts_tag(metadata["description"]),
            "tags": ["history", "shorts", "timetravel", "historical", "pov"],
            "categoryId": "27",
        },
        "status": {
            "privacyStatus": privacy_status,
            "selfDeclaredMadeForKids": False,
        },
    }
    if SCHEDULE_PUBLISH and privacy_status == "private":
        when = next_publish_time()
        body["status"]["publishAt"] = when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        print(f"Scheduled to go PUBLIC automatically at {when.strftime('%d %b %Y, %I:%M %p')} IST.")
        print("  To stop it: YouTube Studio -> Content -> change the video's visibility.")
    media = MediaFileUpload(
        str(video_path), chunksize=UPLOAD_CHUNK_BYTES, resumable=True, mimetype="video/mp4"
    )
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    print(f"Uploading Short to YouTube ({video_path.stat().st_size / 1_000_000:.1f} MB)...")
    response = None
    retries = 0
    while response is None:
        error = None
        try:
            status, response = request.next_chunk()
            if status:
                print(f"  Upload progress: {int(status.progress() * 100)}%")
            retries = 0
        except HttpError as e:
            if e.resp.status in (500, 502, 503, 504):
                error = f"YouTube server error {e.resp.status}"
            else:
                raise  # a real problem (permissions, quota ...): retrying will not help
        except (OSError, socket.error, httplib2.HttpLib2Error) as e:
            error = f"connection problem ({type(e).__name__})"

        if error:
            retries += 1
            if retries > UPLOAD_MAX_RETRIES:
                raise RuntimeError(f"Upload failed after {UPLOAD_MAX_RETRIES} retries: {error}")
            wait = min(60, 2 ** retries)
            print(f"  {error}. Resuming in {wait}s (retry {retries}/{UPLOAD_MAX_RETRIES})...")
            time.sleep(wait)

    video_id = response["id"]
    print(f"Upload complete! Video ID: {video_id} (Status: {privacy_status})")
    print(f"Open in Studio: https://studio.youtube.com/video/{video_id}/edit")
    return video_id


def try_upload(video_path: Path, metadata: dict):
    try:
        upload_short(video_path, metadata, privacy_status="private")
    except Exception as e:
        print(f"\nUPLOAD FAILED: {e}")
        print(f"Your finished video is safe at: {video_path}")
        print("Run  python agent2_publisher.py --upload-only  to try the upload again (no re-editing).")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--test-logo":
        test_logo_removal(Path(sys.argv[2]))
        return
    if len(sys.argv) >= 3 and sys.argv[1] == "--test-cuts":
        print("Camera cuts (seconds):", [round(c, 2) for c in detect_cuts(Path(sys.argv[2]))])
        return

    project_dir = get_latest_project_dir()
    print(f"Working on project: {project_dir}")

    package = json.loads((project_dir / "package.json").read_text(encoding="utf-8"))
    metadata = package["youtube_metadata"]
    output_path = project_dir / "final_short.mp4"

    if len(sys.argv) >= 2 and sys.argv[1] == "--upload-only":
        if not output_path.exists():
            raise FileNotFoundError(f"{output_path} not found. Run without --upload-only first.")
        try_upload(output_path, metadata)
        return

    script_beats = package["script_beats"]
    hook_text = package.get("hook_banner_text") or "WHAT WOULD YOU DO?"
    print(f"Hook text: {hook_text}")

    raw_dir = project_dir / "raw_clips"
    found = auto_collect_clips(raw_dir, expected_count=len(script_beats))
    clip_files = order_clips_by_download_time(found, len(script_beats))

    print("\nClip order (first downloaded = Beat 1):")
    for i, (path, beat) in enumerate(zip(clip_files, script_beats), 1):
        preview = " ".join(beat["narration"].split()[:8])
        print(f"  Beat {i}: {path.name}  <-  \"{preview}...\"")
    if CONFIRM_CLIP_ORDER:
        if input("Is this order right? Press Enter to continue, or type n to stop: ").strip().lower() == "n":
            print("Stopped. Fix the clips in raw_clips and run again.")
            return

    report_path = project_dir / "sync_report.txt"

    print("\n1/4 Speaking each beat separately so every beat start is exact...")
    beats, total_voice = asyncio.run(generate_synced_narration(script_beats, project_dir))
    starts, windows = compute_windows(beats, total_voice)
    print(f"  Voice length: {total_voice:.1f}s | picture starts: {[round(s, 1) for s in starts]}")

    print("2/4 Finding camera cuts in each clip and lining them up with the voice...")
    print("3/4 Removing logo, stitching scenes, adding hook & subtitles...")
    choices = get_choices(package, script_beats[-1]["narration"])
    assemble_video(clip_files, beats, starts, windows, total_voice, hook_text, output_path, report_path, choices)

    print(f"\nVideo ready: {output_path}  (also see sync_report.txt and check_*.png)")
    if not AUTO_UPLOAD:
        print("AUTO_UPLOAD is off. Run  python agent2_publisher.py --upload-only  to upload.")
        return

    print("4/4 Uploading to YouTube as PRIVATE (you decide in Studio whether to make it public or delete it)...")
    try_upload(output_path, metadata)


if __name__ == "__main__":
    main()