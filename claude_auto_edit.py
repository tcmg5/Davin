#!/usr/bin/env python3
"""
Claude Auto Edit: a first-cut assistant for short films and movies.

How it works
------------
1. Collects your takes, either from DaVinci Resolve's Media Pool or, with
   --folder, straight from a folder on disk.
2. For each take, gathers what Claude needs to "watch" it: still frames, how
   loud it is over time, a transcript of any speech, and the scene / character /
   shot / take from the file name (S1_GIRL_08_T2.mov).
3. Sends that to Claude with your film brief and shot list.
4. Claude logs every take, then returns a cut for the stage you asked for:
     selects   the usable part of every good take, in story order
     assembly  the whole story in order, loose and too long on purpose
     rough     shaped for feeling and rhythm, with sound leading or trailing cuts
5. The script builds a new timeline. Picture goes on V1 and sound on A1/A2, and
   each cut gets a marker that says why it's there. A cut sheet shows the running
   time, average shot length and screen time per character.

Your footage and existing timelines are never modified.

Inside Resolve:   Workspace > Scripts > Edit > claude_auto_edit
                  (Python scripts need Resolve Studio from version 21.1 on)
Without scripts:  python3 claude_auto_edit.py --folder ~/Movies/film --stage rough
                  then File > Import > Timeline in Resolve, free or Studio

See README.md for installation.
"""

import argparse
import array
import base64
import datetime
import json
import math
import os
import re
import shutil
import subprocess
import sys

# ---------------------------------------------------------------------------
# Configuration: edit these defaults, or override them from the dialog / CLI.
# ---------------------------------------------------------------------------
CONFIG = {
    # Anything specific you want from this pass.
    "instructions": "Cut this for story and feeling. Follow the film brief.",
    # selects / assembly / rough. See STAGES below.
    "stage": "assembly",
    # Text files that tell Claude what the film is ("" = none).
    "brief": "",
    "shot_list": "",
    # Only use takes from this scene ("" = all). Needs scene numbers in file names.
    "scene": "",
    # Frame rate of the new timeline. Match what you filmed in.
    "fps": 30,
    # Optional target length of the cut in seconds (0 = let the story decide).
    "target_seconds": 0,
    "model": "claude-opus-5-5",
    # low / medium / high / xhigh / max: higher = more careful edit, slower and pricier.
    "effort": "high",
    # Still frames sampled per take and sent to Claude (0 disables; needs ffmpeg).
    "frames_per_clip": 10,
    # Hard cap on frames for the whole request.
    "max_total_frames": 240,
    # Transcribe speech (needs `pip install faster-whisper` or `openai-whisper`).
    "transcribe": True,
    "whisper_model": "base",  # tiny / base / small / medium / large-v3
    # Add a marker with Claude's reasoning at every cut.
    "add_markers": True,
    # Where transcripts, plans, cut sheets and timeline files are saved.
    "work_dir": os.path.join(os.path.expanduser("~"), ".claude_auto_edit"),
}

STAGES = {
    "selects": (
        "STAGE: SELECTS. Do not build scenes yet. Return the usable part of every take "
        "worth keeping, grouped by scene, then shot, best take first. Leave a second or "
        "two of air at each end. Keep a second option whenever it plays differently. "
        "Use audio_lead_seconds, audio_tail_seconds and pause_after_seconds of 0."
    ),
    "assembly": (
        "STAGE: ASSEMBLY. Put the whole story in order using the best take of each beat. "
        "Keep it loose and too long on purpose: it is easier to see what to trim than "
        "what is missing. Do not drop a story beat to save time. If a beat has no usable "
        "take, list it in missing_shots."
    ),
    "rough": (
        "STAGE: ROUGH CUT. Shape every scene for feeling and rhythm. Drop what repeats, "
        "give the important faces room, and use sound to lead or trail the cuts."
    ),
}

SYSTEM_PROMPT = """You are the editor of a narrative short film. You receive the director's
brief, sometimes a shot list, and a set of takes. For each take you get its duration, still
frames at known times, a loudness curve, and a transcript of any speech. You return a log of
the takes and an edit decision list. A person will watch your cut and refine it by hand.

This is a film, not a highlight reel. Nobody is about to scroll away, so do not chase energy,
hooks or constant cutting. A quiet shot that lets us read a face can be the best shot in the film.

Whose film it is: the brief belongs to the director. Treat its story order and its content
rules as fixed. If you think a different order or a missing moment would help, say so in
pitches and leave the cut as written.

How to work, in this order:
1. Read the brief. For each scene, decide what the audience should feel by its last frame.
2. Log every take in takes. Say what the performance does and where its best moment is.
   Judge the acting before the technical quality. A slightly soft shot with a true look beats
   a sharp one with nothing in it, but reject takes that are unusable or break a content rule.
3. Pick shots by asking, in this order: does it carry the feeling, does it move the story,
   is the rhythm right, does the eye know where to look, does the screen direction hold, does
   the space match. When you can't have all six, give up the last ones first.
4. Decide where each shot ends before where it starts. Leave when the thought has landed:
   after the look changes, the breath, or the blink. Do not leave in the middle of it.
5. Give a shot a reason to be there: new information or a new feeling. If it has neither, cut it.

Rhythm:
- Shot length should mean something. Routine can move quickly. Loneliness, doubt and shock hold.
- Vary it. Several shots of the same length in a row feel mechanical unless that is the point.
- When a pattern repeats, such as the same meal or the same morning, keep the framing and
  timing close enough to recognise, then change one thing. The change is the story.
- For two characters whose stories mirror each other, cut matching moments on the same shape,
  action, eyeline or sound, and give both sides a similar weight. Give both halves of a mirrored
  moment the same mirror_group name.
- Do not explain a cut the audience can feel. Trust the face.

Sound:
- audio_lead_seconds starts this shot's sound early, under the end of the previous picture.
  Use it to pull us into the next place, such as an alarm heard before the clock is seen.
- audio_tail_seconds lets this shot's sound carry on over the next picture.
- Most cuts need neither. Usual values are 0.3 to 1.5 seconds.
- Room sound and silence count as sound. Do not assume music will rescue a scene.
- Never cut speech in the middle of a word. Use the transcript times.

Endings: use transition "fade_out" only where the brief asks for a fade or a scene truly ends,
and pause_after_seconds for black before the next shot. Otherwise use "cut" and 0.

Rules for the data:
- clip_index refers to the numbered takes. Times are seconds from the start of that take.
- Segments must lie inside the take, and end must be greater than start.
- Segments are listed in timeline order. The same take may be used more than once.
- reason: one plain sentence a beginner can learn from, saying why this shot, here, this long.
- backup: name the next best take for the moment, or "" if there isn't one."""

_STR = {"type": "string"}
_NUM = {"type": "number"}
_INT = {"type": "integer"}


def _obj(props):
    return {"type": "object", "properties": props, "required": list(props),
            "additionalProperties": False}


EDIT_SCHEMA = _obj({
    "timeline_name": _STR,
    "summary": _STR,
    "scene_feelings": {"type": "array", "items": _obj({"scene": _STR, "feeling": _STR})},
    "takes": {"type": "array", "items": _obj({
        "clip_index": _INT,
        "rating": {"type": "string", "enum": ["best", "usable", "reject"]},
        "best_moment_seconds": _NUM,
        "note": _STR,
    })},
    "segments": {"type": "array", "items": _obj({
        "clip_index": _INT,
        "start_seconds": _NUM,
        "end_seconds": _NUM,
        "scene": _STR,
        "character": _STR,
        "label": _STR,
        "reason": _STR,
        "backup": _STR,
        "mirror_group": _STR,
        "audio_lead_seconds": _NUM,
        "audio_tail_seconds": _NUM,
        "transition": {"type": "string", "enum": ["cut", "fade_out"]},
        "pause_after_seconds": _NUM,
    })},
    "missing_shots": {"type": "array", "items": _STR},
    "pitches": {"type": "array", "items": _STR},
})

VIDEO_TYPES = ("Video", "Video + Audio")
VIDEO_EXTENSIONS = (".mov", ".mp4", ".m4v", ".mxf", ".avi", ".mkv", ".mts")


def log(msg):
    print("[Claude Auto Edit] " + str(msg), flush=True)


# ---------------------------------------------------------------------------
# Resolve connection
# ---------------------------------------------------------------------------
def get_resolve():
    """Return the Resolve object whether we run inside Resolve or externally."""
    g = globals()
    if g.get("resolve"):  # Injected when launched from Workspace > Scripts
        return g["resolve"]
    if g.get("app"):
        try:
            return g["app"].GetResolve()
        except Exception:
            pass
    try:
        import DaVinciResolveScript as dvr  # noqa: N813
    except ImportError:
        # Default module locations so external runs work without extra setup.
        candidates = {
            "darwin": "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules",
            "win32": os.path.join(os.environ.get("PROGRAMDATA", r"C:\ProgramData"),
                                  "Blackmagic Design", "DaVinci Resolve", "Support",
                                  "Developer", "Scripting", "Modules"),
            "linux": "/opt/resolve/Developer/Scripting/Modules",
        }
        path = candidates.get(sys.platform if sys.platform != "linux2" else "linux")
        if path and path not in sys.path:
            sys.path.append(path)
        import DaVinciResolveScript as dvr  # noqa: N813
    resolve = dvr.scriptapp("Resolve")
    if resolve is None:
        raise RuntimeError("Could not connect to DaVinci Resolve. Is it running, and is "
                           "Preferences > System > General > External scripting set to Local?")
    return resolve


def collect_clips(media_pool):
    """Selected Media Pool clips, or every video clip in the current bin."""
    items = []
    try:
        items = media_pool.GetSelectedClips() or []
        if isinstance(items, dict):
            items = list(items.values())
    except Exception:
        items = []
    source = "selected clips"
    if not items:
        items = media_pool.GetCurrentFolder().GetClipList() or []
        source = "current bin"

    clips = []
    for item in items:
        props = item.GetClipProperty() or {}
        if props.get("Type") not in VIDEO_TYPES:
            continue
        try:
            fps = float(props.get("FPS") or 0) or 24.0
            frames = int(float(props.get("Frames") or 0))
        except ValueError:
            continue
        if frames <= 0:
            continue
        clips.append({
            "item": item,
            "name": item.GetName(),
            "path": props.get("File Path", ""),
            "fps": fps,
            "frames": frames,
            "duration": frames / fps,
            "has_audio": props.get("Type") == "Video + Audio",
            "tc_frames": 0,
        })
    log("Found %d video clip(s) from %s." % (len(clips), source))
    return clips


def timecode_to_frames(tc, fps):
    """Turn a camera timecode such as 14:03:22:10 into a frame count."""
    m = re.match(r"^(\d+):(\d+):(\d+)([:;.])(\d+)$", (tc or "").strip())
    if not m:
        return 0
    h, mi, sec, frame = (int(m.group(i)) for i in (1, 2, 3, 5))
    base = int(round(fps))
    total = ((h * 60 + mi) * 60 + sec) * base + frame
    if m.group(4) == ";" and base % 30 == 0:  # Drop-frame skips labels, not frames.
        minutes = h * 60 + mi
        total -= (base // 15) * (minutes - minutes // 10)
    return total


def probe_file(path):
    """Read one video file with ffprobe. Returns None if it has no usable video."""
    cmd = ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", path]
    try:
        info = json.loads(subprocess.run(cmd, capture_output=True, timeout=60).stdout or b"{}")
    except (ValueError, subprocess.TimeoutExpired):
        return None
    streams = info.get("streams", [])
    video = next((x for x in streams if x.get("codec_type") == "video"
                  and not x.get("disposition", {}).get("attached_pic")), None)
    if not video:
        return None

    def rate(text):
        n, _, d = (text or "0/1").partition("/")
        return float(n) / float(d or 1) if float(d or 1) else 0.0

    nominal, average = rate(video.get("r_frame_rate")), rate(video.get("avg_frame_rate"))
    # r_frame_rate can be a huge tick rate on variable-frame-rate phone video.
    fps = nominal if 0 < nominal <= 240 else average
    duration = float(video.get("duration") or info.get("format", {}).get("duration") or 0)
    frames = int(round(duration * fps))
    if frames <= 0:
        return None
    if average and abs(average - fps) / fps > 0.01:
        log("%s has a variable frame rate (about %.2f, not a steady %.2f). If its sound drifts, "
            "convert it to a constant rate first." % (os.path.basename(path), average, fps))
    tags = [x.get("tags", {}) for x in streams] + [info.get("format", {}).get("tags", {})]
    tc = next((t["timecode"] for t in tags if t.get("timecode")), "")
    return {
        "item": None, "name": os.path.basename(path), "path": os.path.abspath(path),
        "fps": fps, "frames": frames, "duration": frames / fps,
        "has_audio": any(x.get("codec_type") == "audio" for x in streams),
        "tc_frames": timecode_to_frames(tc, fps),
    }


def collect_folder(folder):
    """Every video file in a folder and its subfolders, sorted by path."""
    if not shutil.which("ffprobe"):
        raise RuntimeError("--folder needs ffmpeg installed (it includes ffprobe).")
    folder = os.path.abspath(os.path.expanduser(folder))
    if not os.path.isdir(folder):
        raise RuntimeError("No folder at %s" % folder)
    paths = []
    for root, dirs, files in os.walk(folder):
        dirs.sort()
        paths += [os.path.join(root, f) for f in sorted(files)
                  if f.lower().endswith(VIDEO_EXTENSIONS) and not f.startswith(".")]
    clips = [c for c in (probe_file(p) for p in paths) if c]
    log("Found %d video file(s) in %s." % (len(clips), folder))
    return clips


SLATE = re.compile(r"^S(?P<scene>\d+)[_-](?P<character>[A-Za-z]+)[_-](?P<shot>\d+[A-Za-z]?)"
                   r"(?:[_-]T(?P<take>\d+))?(?=[_.\s-]|$)", re.I)


def read_slate(name):
    """Scene, character, shot and take from names like S1_GIRL_08_T2.mov, else None."""
    m = SLATE.match(name)
    if not m:
        return None
    return {"scene": str(int(m.group("scene"))), "character": m.group("character").lower(),
            "shot": m.group("shot").lstrip("0") or "0", "take": m.group("take") or "1"}


def choose_scene(clips, scene):
    """Keep only one scene's takes, the way an editor works through a film."""
    if not scene:
        return clips
    kept = [c for c in clips if (read_slate(c["name"]) or {}).get("scene") == str(scene)]
    log("Scene %s: using %d of %d takes." % (scene, len(kept), len(clips)))
    return kept


# ---------------------------------------------------------------------------
# Analysis: transcripts and frames
# ---------------------------------------------------------------------------
_whisper = None


def transcribe(path, cfg):
    """Return [(start, end, text), ...], cached on disk. Empty list if unavailable."""
    global _whisper
    if not cfg["transcribe"] or not path or not os.path.exists(path):
        return []
    st = os.stat(path)
    key = "%s_%d_%d_%s" % (os.path.basename(path), st.st_size, int(st.st_mtime), cfg["whisper_model"])
    cache = os.path.join(cfg["work_dir"], "transcripts", key + ".json")
    if os.path.exists(cache):
        with open(cache, "r", encoding="utf-8") as f:
            return [tuple(s) for s in json.load(f)]

    segments = None
    try:
        from faster_whisper import WhisperModel
        if _whisper is None:
            log("Loading faster-whisper model '%s'..." % cfg["whisper_model"])
            _whisper = ("faster", WhisperModel(cfg["whisper_model"], compute_type="int8"))
        segs, _ = _whisper[1].transcribe(path, vad_filter=True)
        segments = [(round(s.start, 2), round(s.end, 2), s.text.strip()) for s in segs]
    except ImportError:
        try:
            import whisper
            if _whisper is None:
                log("Loading openai-whisper model '%s'..." % cfg["whisper_model"])
                _whisper = ("openai", whisper.load_model(cfg["whisper_model"]))
            result = _whisper[1].transcribe(path)
            segments = [(round(s["start"], 2), round(s["end"], 2), s["text"].strip())
                        for s in result["segments"]]
        except ImportError:
            log("No Whisper package installed; skipping transcripts "
                "(pip install faster-whisper to enable).")
            cfg["transcribe"] = False
            return []
    except Exception as e:  # Clip without audio, codec issue, etc.
        log("Transcription failed for %s: %s" % (os.path.basename(path), e))
        return []

    os.makedirs(os.path.dirname(cache), exist_ok=True)
    with open(cache, "w", encoding="utf-8") as f:
        json.dump(segments, f)
    return segments


def extract_frames(path, duration, count):
    """Return [(timestamp, jpeg_bytes), ...] sampled evenly through the clip."""
    if count <= 0 or not path or not os.path.exists(path) or not shutil.which("ffmpeg"):
        return []
    frames = []
    for i in range(count):
        t = duration * (i + 0.5) / count
        cmd = ["ffmpeg", "-loglevel", "error", "-ss", "%.3f" % t, "-i", path,
               "-frames:v", "1", "-vf", "scale=512:-2", "-q:v", "5",
               "-f", "image2pipe", "-vcodec", "mjpeg", "-"]
        try:
            out = subprocess.run(cmd, capture_output=True, timeout=60).stdout
        except Exception:
            out = b""
        if out:
            frames.append((round(t, 2), out))
    return frames


def loudness_curve(path, step=0.5):
    """Average level in dB for each step of the clip, so Claude knows where the sound is."""
    if not path or not os.path.exists(path) or not shutil.which("ffmpeg"):
        return []
    rate = 8000
    cmd = ["ffmpeg", "-loglevel", "error", "-i", path, "-vn", "-ac", "1", "-ar", str(rate),
           "-f", "s16le", "-"]
    try:
        raw = subprocess.run(cmd, capture_output=True, timeout=300).stdout
    except subprocess.TimeoutExpired:
        return []
    samples = array.array("h")
    samples.frombytes(raw[:len(raw) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    size = int(rate * step)
    levels = []
    for i in range(0, len(samples), size):
        part = samples[i:i + size]
        rms = math.sqrt(sum(x * x for x in part) / len(part))
        levels.append(int(round(20 * math.log10(max(rms, 1) / 32768.0))))
    return levels


def read_text_file(path, what):
    if not path:
        return ""
    path = os.path.expanduser(path)
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except (OSError, UnicodeDecodeError) as e:
        raise RuntimeError("Could not read the %s at %s: %s" % (what, path, e))


def build_request_content(clips, cfg):
    """Build the user message: brief and shot list, each take, then the request."""
    content = []
    for key, title in (("brief", "Film brief"), ("shot_list", "Shot list")):
        text = read_text_file(cfg[key], title.lower())
        if text:
            content.append({"type": "text", "text": "# %s\n%s" % (title, text)})
    frame_budget = cfg["max_total_frames"]
    per_clip = cfg["frames_per_clip"]
    if clips and per_clip * len(clips) > frame_budget:
        per_clip = frame_budget // len(clips)
        log("Many takes, so only %d frame(s) from each. Cut one scene at a time with --scene "
            "to give Claude a closer look." % per_clip)

    if not shutil.which("ffmpeg") and per_clip:
        log("ffmpeg not found on PATH; Claude can't see the footage and will work from names and transcripts.")

    for idx, clip in enumerate(clips):
        log("Analysing clip %d/%d: %s" % (idx + 1, len(clips), clip["name"]))
        transcript = transcribe(clip["path"], cfg)
        lines = ["## Clip %d: %s" % (idx, clip["name"]),
                 "Duration: %.2f s  |  Frame rate: %.3f fps" % (clip["duration"], clip["fps"])]
        slate = read_slate(clip["name"])
        if slate:
            lines.append("Scene %(scene)s, %(character)s, shot %(shot)s, take %(take)s" % slate)
        levels = loudness_curve(clip["path"]) if clip["has_audio"] else []
        if levels:
            lines.append("Loudness in dB, one value per 0.5 s: " + " ".join(map(str, levels)))
        if transcript:
            lines.append("Transcript (start-end seconds):")
            lines += ["[%.2f-%.2f] %s" % s for s in transcript]
        elif cfg["transcribe"]:
            lines.append("Transcript: (no speech detected)")
        content.append({"type": "text", "text": "\n".join(lines)})

        for t, jpg in extract_frames(clip["path"], clip["duration"], per_clip):
            content.append({"type": "text", "text": "Clip %d frame at %.2f s:" % (idx, t)})
            content.append({"type": "image", "source": {
                "type": "base64", "media_type": "image/jpeg",
                "data": base64.b64encode(jpg).decode("ascii")}})

    request = "# %s\n\n# Notes for this pass\n%s" % (STAGES[cfg["stage"]], cfg["instructions"].strip())
    if cfg["target_seconds"]:
        request += "\n\nTarget total length: about %d seconds." % cfg["target_seconds"]
    request += ("\n\nUse clip_index values 0-%d. Return the segments in the order they "
                "should appear on the timeline." % (len(clips) - 1))
    content.append({"type": "text", "text": request})
    return content


# ---------------------------------------------------------------------------
# Claude
# ---------------------------------------------------------------------------
def make_client():
    import anthropic

    # Apps launched from the Dock/Start menu often don't see shell env vars,
    # so also accept a key stored in ~/.claude_auto_edit/api_key.
    if os.environ.get("ANTHROPIC_API_KEY"):
        return anthropic.Anthropic()
    key_file = os.path.join(CONFIG["work_dir"], "api_key")
    if os.path.exists(key_file):
        with open(key_file, "r", encoding="utf-8") as f:
            return anthropic.Anthropic(api_key=f.read().strip())
    return anthropic.Anthropic()  # Falls back to `ant auth login` profiles, etc.


def ask_claude(content, cfg):
    import anthropic

    client = make_client()
    log("Asking %s for an edit (this can take a minute or two)..." % cfg["model"])
    try:
        with client.beta.messages.stream(
            model=cfg["model"],
            max_tokens=64000,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": content}],
            output_config={
                "effort": cfg["effort"],
                "format": {"type": "json_schema", "schema": EDIT_SCHEMA},
            },
            # If a safety classifier declines, retry automatically on a fallback model.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        ) as stream:
            response = stream.get_final_message()
    except anthropic.AuthenticationError:
        raise RuntimeError("Anthropic API key missing or invalid. Set ANTHROPIC_API_KEY or put "
                           "your key in %s" % os.path.join(cfg["work_dir"], "api_key"))
    except anthropic.RateLimitError:
        raise RuntimeError("Rate limited by the Anthropic API; wait a moment and try again.")
    except anthropic.APIStatusError as e:
        raise RuntimeError("Anthropic API error %s: %s" % (e.status_code, e.message))
    except anthropic.APIConnectionError:
        raise RuntimeError("Could not reach the Anthropic API; check your internet connection.")

    if response.stop_reason == "refusal":
        raise RuntimeError("Claude declined to edit this material.")
    if response.stop_reason == "max_tokens":
        raise RuntimeError("Claude's response was cut off; try fewer clips.")
    if response.stop_reason == "schema_enforcement_failed":
        raise RuntimeError("Claude's plan came back in the wrong shape; run it again.")
    text = next(b.text for b in response.content if b.type == "text")
    u = response.usage
    log("Tokens used: %d in / %d out." % (u.input_tokens, u.output_tokens))
    return json.loads(text)


# ---------------------------------------------------------------------------
# From Claude's plan to exact frames
# ---------------------------------------------------------------------------
def layout(plan, clips, fps):
    """Check Claude's segments and place them on the timeline, in timeline frames.

    Sound alternates between two tracks so it can start before its picture or run on
    after it. Each overlap stops at the middle of the neighbouring shot, so two sounds
    on the same track can never collide."""
    shots, at = [], 0
    for seg in plan.get("segments", []):
        idx = seg.get("clip_index")
        if not isinstance(idx, int) or not 0 <= idx < len(clips):
            log("Skipping segment with invalid clip_index %r" % idx)
            continue
        clip = clips[idx]
        start = max(0.0, float(seg["start_seconds"]))
        end = min(clip["duration"], float(seg["end_seconds"]))
        frames = int(round((end - start) * fps))
        # Rounding up must not ask for picture past the end of the take.
        frames = min(frames, int((clip["duration"] - start) * fps + 1e-6))
        if frames < 2:
            log("Skipping too-short segment in %s (%.2f-%.2f s)" %
                (clip["name"], seg["start_seconds"], seg["end_seconds"]))
            continue
        pause = int(round(max(0.0, float(seg.get("pause_after_seconds") or 0)) * fps))
        shots.append({"seg": seg, "clip": clip, "start": start, "frames": frames,
                      "at": at, "pause": pause, "lead": 0, "tail": 0})
        at += frames + pause

    for i, shot in enumerate(shots):
        shot["audio_track"] = i % 2 + 1
        lead = int(round(float(shot["seg"].get("audio_lead_seconds") or 0) * fps))
        tail = int(round(float(shot["seg"].get("audio_tail_seconds") or 0) * fps))
        # Black belongs to the sound before it, which may ring out. Nothing leads into it.
        room_before = shots[i - 1]["frames"] // 2 if i and not shots[i - 1]["pause"] else 0
        room_after = shot["pause"] + (shots[i + 1]["frames"] // 2 if i + 1 < len(shots) else 0)
        source_before = int(shot["start"] * fps + 1e-6)
        source_after = int((shot["clip"]["duration"] - shot["start"]) * fps + 1e-6) - shot["frames"]
        shot["lead"] = max(0, min(lead, room_before, source_before))
        shot["tail"] = max(0, min(tail, room_after, source_after))
    return shots


def marker_for(shot):
    """(colour, title, note) for a shot. Pink = mirrored moment, Red = needs a fade by hand."""
    seg = shot["seg"]
    note = [seg.get("reason", "")]
    if seg.get("mirror_group"):
        note.append("Mirrors: %s." % seg["mirror_group"])
    if seg.get("backup"):
        note.append("Backup: %s." % seg["backup"].rstrip("."))
    colour = "Pink" if seg.get("mirror_group") else "Blue"
    if seg.get("transition") == "fade_out":
        colour = "Red"
        note.append("ADD A FADE OUT at the end of this shot.")
    return colour, (seg.get("label") or "Cut")[:60], " ".join(n for n in note if n)


# ---------------------------------------------------------------------------
# Build inside Resolve
# ---------------------------------------------------------------------------
def append_exact(media_pool, timeline, infos, wanted):
    """Append clips and make sure they came out the right length.

    Resolve versions differ on whether endFrame is included. Getting it wrong leaves a
    one-frame black flash at every cut, so measure the result and redo it if needed."""
    items = media_pool.AppendToTimeline(infos)
    if not items or len(items) != len(infos) or not all(items):
        raise RuntimeError("Resolve refused to append the clips to the timeline.")
    short = [i.GetDuration() < w for i, w in zip(items, wanted)]
    if any(short):
        timeline.DeleteClips(items)
        infos = [dict(i, endFrame=i["endFrame"] + 1) if s else i for i, s in zip(infos, short)]
        items = media_pool.AppendToTimeline(infos)
        if not items or len(items) != len(infos) or not all(items):
            raise RuntimeError("Resolve refused to append the clips to the timeline.")


def build_timeline(project, media_pool, plan, clips, cfg):
    fps = float(cfg["fps"])
    shots = layout(plan, clips, fps)
    if not shots:
        raise RuntimeError("Claude's plan contained no usable segments.")

    name = timeline_name(plan, cfg)
    timeline = media_pool.CreateEmptyTimeline(name)
    if not timeline:
        raise RuntimeError("Resolve could not create timeline '%s'." % name)
    project.SetCurrentTimeline(timeline)

    if abs(float(timeline.GetSetting("timelineFrameRate") or 0) - fps) > 0.01:
        timeline.SetSetting("useCustomSettings", "1")
        timeline.SetSetting("timelineFrameRate", "%g" % fps)
        actual = float(timeline.GetSetting("timelineFrameRate") or 0)
        if abs(actual - fps) > 0.01:
            media_pool.DeleteTimelines([timeline])
            raise RuntimeError(
                "This project runs at %g fps, not %g. Set the timeline frame rate in "
                "File > Project Settings before importing footage, or run with --fps %g."
                % (actual, fps, actual))

    while timeline.GetTrackCount("audio") < 2:
        if not timeline.AddTrack("audio", "stereo"):
            raise RuntimeError("Resolve could not add a second audio track.")

    origin = timeline.GetStartFrame()

    def info(shot, media_type, track, before, after):
        rate = shot["clip"]["fps"]
        first = int(round((shot["start"] - before / fps) * rate))
        count = int(round((before + shot["frames"] + after) / fps * rate))
        return {"mediaPoolItem": shot["clip"]["item"], "startFrame": first,
                "endFrame": first + count - 1, "mediaType": media_type,
                "trackIndex": track, "recordFrame": origin + shot["at"] - before}

    append_exact(media_pool, timeline, [info(s, 1, 1, 0, 0) for s in shots],
                 [s["frames"] for s in shots])
    heard = [s for s in shots if s["clip"]["has_audio"]]
    if heard:
        append_exact(media_pool, timeline,
                     [info(s, 2, s["audio_track"], s["lead"], s["tail"]) for s in heard],
                     [s["lead"] + s["frames"] + s["tail"] for s in heard])

    if cfg["add_markers"]:
        for shot in shots:
            colour, title, note = marker_for(shot)
            timeline.AddMarker(shot["at"], colour, title, note, 1, "")

    log("Built timeline '%s'." % name)
    return shots


# ---------------------------------------------------------------------------
# Build without Resolve: an OpenTimelineIO file that Resolve can import
# ---------------------------------------------------------------------------
def _time(value, rate):
    return {"OTIO_SCHEMA": "RationalTime.1", "rate": float(rate), "value": float(value)}


def _range(start, duration, rate):
    return {"OTIO_SCHEMA": "TimeRange.1", "start_time": _time(start, rate),
            "duration": _time(duration, rate)}


def _otio_gap(frames, fps):
    return {"OTIO_SCHEMA": "Gap.1", "metadata": {}, "name": "", "effects": [], "markers": [],
            "enabled": True, "source_range": _range(0, frames, fps)}


def _otio_clip(shot, fps, before, after, marker):
    clip = shot["clip"]
    rate, offset = clip["fps"], clip["tc_frames"]
    first = offset + round((shot["start"] - before / fps) * rate)
    # Kept unrounded so picture and sound stay in sync when a take isn't at the film's rate.
    count = (before + shot["frames"] + after) / fps * rate
    markers = []
    if marker:
        colour, title, note = marker
        markers = [{"OTIO_SCHEMA": "Marker.2", "metadata": {}, "name": title,
                    "color": colour.upper(), "comment": note,
                    "marked_range": _range(first, 1, rate)}]
    return {"OTIO_SCHEMA": "Clip.1", "metadata": {}, "name": clip["name"], "effects": [],
            "markers": markers, "enabled": True, "source_range": _range(first, count, rate),
            "media_reference": {"OTIO_SCHEMA": "ExternalReference.1", "metadata": {},
                                "name": clip["name"], "target_url": clip["path"],
                                "available_range": _range(offset, clip["frames"], rate)}}


def build_otio(plan, clips, cfg):
    """Return (timeline dict, shots). Same layout as build_timeline."""
    fps = float(cfg["fps"])
    shots = layout(plan, clips, fps)
    if not shots:
        raise RuntimeError("Claude's plan contained no usable segments.")

    def track(name, kind, chosen, spread):
        children, at = [], 0
        for shot in chosen:
            before, after = (shot["lead"], shot["tail"]) if spread else (0, 0)
            begins = shot["at"] - before
            if begins > at:
                children.append(_otio_gap(begins - at, fps))
            marker = marker_for(shot) if cfg["add_markers"] and not spread else None
            children.append(_otio_clip(shot, fps, before, after, marker))
            at = shot["at"] + shot["frames"] + after
        return {"OTIO_SCHEMA": "Track.1", "metadata": {}, "name": name, "kind": kind,
                "effects": [], "markers": [], "enabled": True, "source_range": None,
                "children": children}

    heard = [s for s in shots if s["clip"]["has_audio"]]
    tracks = [track("Video 1", "Video", shots, False)]
    for n in (1, 2):
        chosen = [s for s in heard if s["audio_track"] == n]
        if chosen:
            tracks.append(track("Audio %d" % n, "Audio", chosen, True))
    timeline = {"OTIO_SCHEMA": "Timeline.1", "metadata": {}, "name": timeline_name(plan, cfg),
                "global_start_time": _time(3600 * round(fps), fps),
                "tracks": {"OTIO_SCHEMA": "Stack.1", "metadata": {}, "name": "tracks",
                           "effects": [], "markers": [], "enabled": True,
                           "source_range": None, "children": tracks}}
    return timeline, shots


# ---------------------------------------------------------------------------
# Saved files: the plan, the cut sheet and the timeline
# ---------------------------------------------------------------------------
def timeline_name(plan, cfg):
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H%M%S")
    base = (plan.get("timeline_name") or "Claude Edit").strip()[:60]
    return "%s - %s (%s)" % (base, cfg["stage"], stamp)


def clock(frames, fps):
    seconds = frames / fps
    return "%d:%04.1f" % (int(seconds // 60), seconds % 60)


def cut_sheet(plan, shots, clips, cfg):
    """A page to read next to the timeline: the numbers, then every cut and why."""
    fps = float(cfg["fps"])
    total = shots[-1]["at"] + shots[-1]["frames"]
    out = ["# %s" % (plan.get("timeline_name") or "Claude Edit"), "",
           plan.get("summary", ""), "",
           "%s cut, %s long, %d shots, %g fps." % (cfg["stage"].capitalize(), clock(total, fps),
                                                  len(shots), fps), ""]

    def table(title, key):
        groups = {}
        for s in shots:
            groups.setdefault(s["seg"].get(key) or "not set", []).append(s["frames"])
        out.extend(["| %s | Screen time | Shots | Average shot |" % title, "|---|---|---|---|"])
        for name, lengths in groups.items():
            out.append("| %s | %s | %d | %.1f s |" % (
                name, clock(sum(lengths), fps), len(lengths), sum(lengths) / fps / len(lengths)))
        out.append("")

    table("Scene", "scene")
    table("Character", "character")
    for title, items in (
            ("What each scene should feel like",
             ["Scene %s: %s" % (f["scene"], f["feeling"]) for f in plan.get("scene_feelings", [])]),
            ("Missing shots", plan.get("missing_shots", [])),
            ("Ideas to pitch to the director", plan.get("pitches", []))):
        if items:
            out += ["## " + title, ""] + ["- " + i for i in items] + [""]
    out += ["## Cuts", ""]
    for n, s in enumerate(shots, 1):
        _, title, note = marker_for(s)
        out.append("%d. **%s** %s, %.1f s, `%s`. %s" % (
            n, clock(s["at"], fps), title, s["frames"] / fps, s["clip"]["name"], note))
    if plan.get("takes"):
        out += ["", "## Take log", ""]
        for t in plan["takes"]:
            if 0 <= t["clip_index"] < len(clips):
                out.append("- `%s` %s, best moment %.1f s. %s" % (
                    clips[t["clip_index"]]["name"], t["rating"],
                    t["best_moment_seconds"], t["note"]))
    return "\n".join(out) + "\n"


def write_output(cfg, stamp, suffix, text):
    os.makedirs(cfg["work_dir"], exist_ok=True)
    path = os.path.join(cfg["work_dir"], "edit_%s%s" % (stamp, suffix))
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    log("Saved %s" % path)
    return path


def save_plan(plan, clips, cfg, stamp):
    write_output(cfg, stamp, ".json", json.dumps(
        {"clips": [{"index": i, "name": c["name"], "path": c["path"]}
                   for i, c in enumerate(clips)], "plan": plan}, indent=2))


def load_plan(path, clips):
    """Read a saved plan and point it at the current clips, matching by file name."""
    try:
        saved = json.loads(read_text_file(path, "plan"))
    except ValueError as e:
        raise RuntimeError("%s is not valid JSON: %s" % (path, e))
    by_path = {c["path"]: i for i, c in enumerate(clips) if c["path"]}
    by_name = {}
    for i, c in enumerate(clips):
        by_name.setdefault(c["name"], []).append(i)
    moved = {}
    for c in saved["clips"]:
        same = by_name.get(c["name"], [])
        if c.get("path") in by_path:
            moved[c["index"]] = by_path[c["path"]]
        elif len(same) == 1:
            moved[c["index"]] = same[0]
    plan = saved["plan"]
    needed = {s["clip_index"] for s in plan["segments"]}
    missing = [c["name"] for c in saved["clips"] if c["index"] in needed - set(moved)]
    if missing:
        raise RuntimeError("The plan uses takes I can't find, or that share a name: %s"
                           % ", ".join(missing))
    plan["segments"] = [dict(s, clip_index=moved[s["clip_index"]]) for s in plan["segments"]]
    plan["takes"] = [dict(t, clip_index=moved[t["clip_index"]])
                     for t in plan.get("takes", []) if t["clip_index"] in moved]
    return plan


# ---------------------------------------------------------------------------
# Optional dialog (Resolve's built-in UI Manager)
# ---------------------------------------------------------------------------
def show_dialog(cfg):
    """Ask for instructions in a Resolve dialog. Returns False if cancelled.
    Silently keeps the CONFIG defaults if the UI Manager isn't available."""
    g = globals()
    fu, bmd_mod = g.get("fusion"), g.get("bmd")
    if fu is None or bmd_mod is None:
        try:
            fu = get_resolve().Fusion()
            import DaVinciResolveScript as bmd_mod  # noqa: N813
        except Exception:
            return True
    try:
        ui = fu.UIManager
        disp = bmd_mod.UIDispatcher(ui)
    except Exception:
        return True

    win = disp.AddWindow(
        {"ID": "ClaudeAutoEdit", "WindowTitle": "Claude Auto Edit",
         "Geometry": [200, 200, 600, 460]},
        ui.VGroup([
            ui.HGroup({"Weight": 0}, [
                ui.Label({"Text": "Stage:"}), ui.ComboBox({"ID": "Stage"}),
                ui.Label({"Text": "Scene (blank = all):"}),
                ui.LineEdit({"ID": "Scene", "Text": cfg["scene"]}),
            ]),
            ui.HGroup({"Weight": 0}, [
                ui.Label({"Text": "Film brief (file path):"}),
                ui.LineEdit({"ID": "Brief", "Text": cfg["brief"]}),
            ]),
            ui.HGroup({"Weight": 0}, [
                ui.Label({"Text": "Shot list (file path):"}),
                ui.LineEdit({"ID": "ShotList", "Text": cfg["shot_list"]}),
            ]),
            ui.Label({"Text": "Notes for this pass:", "Weight": 0}),
            ui.TextEdit({"ID": "Instructions", "PlainText": cfg["instructions"]}),
            ui.HGroup({"Weight": 0}, [
                ui.Label({"Text": "Target length (s, 0 = auto):"}),
                ui.SpinBox({"ID": "Target", "Minimum": 0, "Maximum": 36000,
                            "Value": cfg["target_seconds"]}),
            ]),
            ui.HGroup({"Weight": 0}, [
                ui.CheckBox({"ID": "Transcribe", "Text": "Transcribe speech",
                             "Checked": cfg["transcribe"]}),
                ui.CheckBox({"ID": "Frames", "Text": "Send frames",
                             "Checked": cfg["frames_per_clip"] > 0}),
                ui.CheckBox({"ID": "Markers", "Text": "Add markers",
                             "Checked": cfg["add_markers"]}),
            ]),
            ui.HGroup({"Weight": 0}, [
                ui.Button({"ID": "Cancel", "Text": "Cancel"}),
                ui.Button({"ID": "Run", "Text": "Edit with Claude"}),
            ]),
        ]),
    )
    result = {"run": False}
    items = win.GetItems()
    items["Stage"].AddItems(list(STAGES))
    items["Stage"].CurrentText = cfg["stage"]

    def on_run(ev):
        cfg["stage"] = items["Stage"].CurrentText or cfg["stage"]
        cfg["scene"] = items["Scene"].Text.strip()
        cfg["brief"] = items["Brief"].Text.strip()
        cfg["shot_list"] = items["ShotList"].Text.strip()
        cfg["instructions"] = items["Instructions"].PlainText or cfg["instructions"]
        cfg["target_seconds"] = int(items["Target"].Value)
        cfg["transcribe"] = bool(items["Transcribe"].Checked)
        if not items["Frames"].Checked:
            cfg["frames_per_clip"] = 0
        cfg["add_markers"] = bool(items["Markers"].Checked)
        result["run"] = True
        disp.ExitLoop()

    def on_close(ev):
        disp.ExitLoop()

    win.On.Run.Clicked = on_run
    win.On.Cancel.Clicked = on_close
    win.On.ClaudeAutoEdit.Close = on_close
    win.Show()
    disp.RunLoop()
    win.Hide()
    return result["run"]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def parse_args(cfg):
    p = argparse.ArgumentParser(description="Make a first cut of a short film with Claude.")
    p.add_argument("--folder", help="Read takes from this folder and write a timeline file "
                                    "to import, instead of talking to Resolve.")
    p.add_argument("--stage", choices=list(STAGES))
    p.add_argument("--scene", help="Only use takes from this scene number.")
    p.add_argument("--brief", help="Text file describing the film and its rules.")
    p.add_argument("--shot-list", help="Text file with the shot list.")
    p.add_argument("--prompt", dest="instructions", help="Notes for this pass (skips the dialog).")
    p.add_argument("--fps", type=float)
    p.add_argument("--target-seconds", type=int)
    p.add_argument("--from-plan", help="Rebuild from a saved plan without asking Claude.")
    p.add_argument("--model")
    p.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
    p.add_argument("--frames-per-clip", type=int)
    p.add_argument("--no-transcribe", action="store_true")
    p.add_argument("--no-markers", action="store_true")
    p.add_argument("--plan-only", action="store_true",
                   help="Save Claude's plan without building a timeline.")
    args, _ = p.parse_known_args()
    for k in ("instructions", "stage", "scene", "brief", "shot_list", "fps", "target_seconds",
              "model", "effort", "frames_per_clip"):
        if getattr(args, k) is not None:
            cfg[k] = getattr(args, k)
    if args.no_transcribe:
        cfg["transcribe"] = False
    if args.no_markers:
        cfg["add_markers"] = False
    return args


def warn_about_rates(clips, fps):
    odd = [c for c in clips if abs(c["fps"] - fps) > 0.05]
    if odd:
        log("%d take(s) aren't %g fps, so their motion may stutter: %s" % (
            len(odd), fps, ", ".join("%s (%.2f)" % (c["name"], c["fps"]) for c in odd[:8])))


def run(cfg, args):
    project = media_pool = None
    if args.folder:
        clips = collect_folder(args.folder)
    else:
        project = get_resolve().GetProjectManager().GetCurrentProject()
        if not project:
            raise RuntimeError("Open a project first.")
        media_pool = project.GetMediaPool()
        if not args.instructions and not args.from_plan and not show_dialog(cfg):
            log("Cancelled.")
            return
        clips = collect_clips(media_pool)

    if not args.from_plan:
        clips = choose_scene(clips, cfg["scene"])
    if not clips:
        raise RuntimeError("No takes found. Check the folder, the selected clips or the scene "
                           "number (scenes come from names like S1_GIRL_08_T2.mov).")
    warn_about_rates(clips, float(cfg["fps"]))

    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    if args.from_plan:
        plan = load_plan(args.from_plan, clips)
    else:
        plan = ask_claude(build_request_content(clips, cfg), cfg)
        log("Claude's plan: " + plan.get("summary", ""))
        save_plan(plan, clips, cfg, stamp)
    if args.plan_only:
        return

    if args.folder:
        timeline, shots = build_otio(plan, clips, cfg)
        path = write_output(cfg, stamp, ".otio", json.dumps(timeline, indent=2))
        log("In Resolve, choose File > Import > Timeline and pick %s" % path)
    else:
        shots = build_timeline(project, media_pool, plan, clips, cfg)
    write_output(cfg, stamp, "_cut_sheet.md",
                 cut_sheet(plan, shots, clips, cfg))
    log("Done.")


def main():
    cfg = dict(CONFIG)
    args = parse_args(cfg)
    try:
        run(cfg, args)
    except Exception as e:
        log("ERROR: %s" % e)
        if args.folder:  # Started from a terminal, so report failure there too.
            sys.exit(1)


# Resolve injects `resolve` into the script globals when run from Workspace > Scripts.
if __name__ == "__main__" or "resolve" in globals():
    main()
