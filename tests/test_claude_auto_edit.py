"""Run with: pip install pytest opentimelineio && pytest   (needs ffmpeg)"""
import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import claude_auto_edit as cae  # noqa: E402

otio = pytest.importorskip("opentimelineio")


def make_clip(name="S1_GIRL_01_T1.mov", fps=30.0, seconds=10, audio=True, **extra):
    return dict({"item": name, "name": name, "path": "/film/" + name, "fps": fps,
                 "frames": int(seconds * fps), "duration": float(seconds),
                 "has_audio": audio, "tc_frames": 0}, **extra)


def seg(clip=0, start=1.0, end=4.0, **extra):
    return dict({"clip_index": clip, "start_seconds": start, "end_seconds": end, "scene": "1",
                 "character": "girl", "label": "Alarm", "reason": "Starts the day.",
                 "backup": "", "mirror_group": "", "audio_lead_seconds": 0,
                 "audio_tail_seconds": 0, "transition": "cut", "pause_after_seconds": 0}, **extra)


def cfg(**extra):
    return dict(cae.CONFIG, **extra)


# --- names and timecode ---

@pytest.mark.parametrize("name,want", [
    ("S1_GIRL_08_T2.mov", ("1", "girl", "8", "2")),
    ("s03-boy-12a.mp4", ("3", "boy", "12a", "1")),
    ("IMG_4021.MOV", None),
    ("Sunset_girl_1.mov", None),
])
def test_read_slate(name, want):
    got = cae.read_slate(name)
    assert (got and tuple(got[k] for k in ("scene", "character", "shot", "take"))) == want


def test_choose_scene():
    clips = [make_clip("S1_GIRL_01_T1.mov"), make_clip("S2_GIRL_01_T1.mov"), make_clip("x.mov")]
    assert [c["name"] for c in cae.choose_scene(clips, "2")] == ["S2_GIRL_01_T1.mov"]
    assert cae.choose_scene(clips, "") == clips


@pytest.mark.parametrize("tc,fps,want", [
    ("01:00:00:00", 30, 108000), ("00:01:00;02", 29.97, 1800), ("00:10:00;00", 29.97, 17982),
    ("", 30, 0), ("nonsense", 30, 0),
])
def test_timecode(tc, fps, want):
    assert cae.timecode_to_frames(tc, fps) == want


# --- layout ---

def test_layout_skips_bad_segments_and_stays_inside_the_take():
    plan = {"segments": [seg(9), seg(0, 5, 5), seg(0, -2, 99), seg(0, 8, 12)]}
    shots = cae.layout(plan, [make_clip()], 30)
    assert [(s["at"], s["frames"]) for s in shots] == [(0, 300), (300, 60)]


def test_sound_never_overlaps_on_one_track():
    greedy = [seg(0, 4, 4 + d, audio_lead_seconds=9, audio_tail_seconds=9,
                  pause_after_seconds=p) for d, p in [(1, 0), (.5, 0), (2, 1), (.3, 0), (1, 0)]]
    shots = cae.layout({"segments": greedy}, [make_clip(seconds=30)], 30)
    for n in (1, 2):
        on_track = [s for s in shots if s["audio_track"] == n]
        for a, b in zip(on_track, on_track[1:]):
            assert a["at"] + a["frames"] + a["tail"] <= b["at"] - b["lead"]
    assert shots[0]["lead"] == 0
    assert any(s["lead"] for s in shots) and any(s["tail"] for s in shots)


def test_sound_stops_at_the_ends_of_the_take():
    plan = {"segments": [seg(0, 0, 5), seg(1, .2, 9.9, audio_lead_seconds=2, audio_tail_seconds=2),
                         seg(0, 0, 5)]}
    shot = cae.layout(plan, [make_clip(), make_clip("b.mov")], 30)[1]
    assert (shot["lead"], shot["tail"]) == (6, 3)


# --- timeline file ---

def test_otio_matches_layout():
    clips = [make_clip(tc_frames=108000), make_clip("S1_BOY_01_T1.mov", fps=60.0, audio=False),
             make_clip("c.mov", fps=30000 / 1001)]
    plan = {"timeline_name": "Film", "segments": [
        seg(0, 1, 4, audio_tail_seconds=1, mirror_group="alarms"), seg(1, 2, 5),
        seg(2, 2, 6, audio_lead_seconds=1, transition="fade_out", pause_after_seconds=2),
        seg(0, 5, 7)]}
    data, shots = cae.build_otio(plan, clips, cfg())
    timeline = otio.adapters.read_from_string(json.dumps(data), "otio_json")
    picture = timeline.video_tracks()[0]

    items = [c for c in picture if isinstance(c, otio.schema.Clip)]
    for item, shot in zip(items, shots):
        placed = item.range_in_parent()
        assert placed.start_time.to_seconds() * 30 == pytest.approx(shot["at"], abs=.01)
        assert placed.duration.to_seconds() * 30 == pytest.approx(shot["frames"], abs=.01)
    assert timeline.duration().to_seconds() == pytest.approx(3 + 3 + 4 + 2 + 2)
    assert items[0].source_range.start_time.value == 108030  # camera timecode kept
    assert [i.markers[0].color for i in items] == ["PINK", "BLUE", "RED", "BLUE"]
    assert "FADE OUT" in items[2].markers[0].comment

    sound = [c for t in timeline.audio_tracks() for c in t if isinstance(c, otio.schema.Clip)]
    assert len(sound) == 3  # the silent take has none
    first = timeline.audio_tracks()[0][0]
    assert first.source_range.duration.to_seconds() == pytest.approx(4)


# --- inside Resolve, using a stand-in ---

class FakeItem:
    def __init__(self, info, inclusive, rates, fps):
        self.info = info
        frames = info["endFrame"] - info["startFrame"] + (1 if inclusive else 0)
        self.duration = round(frames / rates[info["mediaPoolItem"]] * fps)

    def GetDuration(self):
        return self.duration


class FakeTimeline:
    def __init__(self, fps, can_change):
        self.fps, self.can_change = fps, can_change
        self.items, self.markers, self.audio = [], [], 1

    def GetSetting(self, key): return str(self.fps)

    def SetSetting(self, key, value):
        if key == "timelineFrameRate" and self.can_change:
            self.fps = float(value)
        return self.can_change

    def GetTrackCount(self, kind): return self.audio

    def AddTrack(self, kind, sub):
        self.audio += 1
        return True

    def GetStartFrame(self): return 108000

    def DeleteClips(self, items):
        self.items = [i for i in self.items if i not in items]
        return True

    def AddMarker(self, *a): self.markers.append(a)


class FakePool:
    def __init__(self, clips, inclusive=True, fps=30, can_change=True):
        self.rates = {c["item"]: c["fps"] for c in clips}
        self.inclusive, self.deleted = inclusive, []
        self.timeline = FakeTimeline(fps, can_change)

    def CreateEmptyTimeline(self, name): return self.timeline

    def DeleteTimelines(self, t): self.deleted += t

    def AppendToTimeline(self, infos):
        new = [FakeItem(i, self.inclusive, self.rates, self.timeline.fps) for i in infos]
        self.timeline.items += new
        return new


class FakeProject:
    def SetCurrentTimeline(self, t): return True


@pytest.mark.parametrize("inclusive", [True, False])
def test_resolve_build_has_no_gaps(inclusive):
    clips = [make_clip(), make_clip("b.mov", fps=60.0)]
    pool = FakePool(clips, inclusive, fps=24)
    plan = {"segments": [seg(0, 1, 4, audio_tail_seconds=.5), seg(1, 1, 2.5), seg(0, 5, 6)]}
    cae.build_timeline(FakeProject(), pool, plan, clips, cfg())
    tl = pool.timeline
    assert tl.fps == 30
    picture = [i for i in tl.items if i.info["mediaType"] == 1]
    at = 108000
    for item in picture:
        assert item.info["recordFrame"] == at
        at += item.duration
    assert at - 108000 == 90 + 45 + 30
    sound = [i for i in tl.items if i.info["mediaType"] == 2]
    assert [i.info["trackIndex"] for i in sound] == [1, 2, 1]
    assert sound[0].duration == 105
    assert [m[0] for m in tl.markers] == [0, 90, 135]


def test_wrong_project_rate_stops_before_editing():
    clips = [make_clip()]
    pool = FakePool(clips, fps=24, can_change=False)
    with pytest.raises(RuntimeError, match="24 fps, not 30"):
        cae.build_timeline(FakeProject(), pool, {"segments": [seg()]}, clips, cfg())
    assert pool.deleted == [pool.timeline] and not pool.timeline.items


# --- the whole folder route, with real video files ---

@pytest.fixture(scope="module")
def footage(tmp_path_factory):
    folder = tmp_path_factory.mktemp("footage")

    def make(name, *args):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc2=size=320x180:rate=30:duration=4", *args, str(folder / name)],
                       check=True)
    tone = ["-f", "lavfi", "-i", "sine=duration=2,apad=whole_dur=4", "-shortest"]
    make("S1_GIRL_01_T1.mov", *tone, "-timecode", "01:00:00:00")
    make("S1_BOY_01_T1.mov")
    (folder / "notes.txt").write_text("not a video")
    return folder


def test_folder_route(footage, tmp_path, monkeypatch, capsys):
    brief = tmp_path / "brief.txt"
    brief.write_text("Nobody speaks.")
    plan = {"timeline_name": "Mornings", "summary": "Two alarms.", "scene_feelings": [],
            "takes": [{"clip_index": 0, "rating": "best", "best_moment_seconds": 1, "note": "Still."}],
            "segments": [seg(1, 0, 2), seg(0, 1, 3, character="boy")],
            "missing_shots": ["Shoes"], "pitches": []}
    sent = {}
    monkeypatch.setattr(cae, "ask_claude", lambda content, c: sent.update(content=content) or plan)
    monkeypatch.setitem(cae.CONFIG, "work_dir", str(tmp_path / "out"))
    base = ["x", "--folder", str(footage), "--no-transcribe"]
    monkeypatch.setattr(sys, "argv", base + ["--brief", str(brief), "--stage", "rough"])
    cae.main()

    text = "\n".join(b["text"] for b in sent["content"] if b["type"] == "text")
    assert "Nobody speaks." in text and "STAGE: ROUGH CUT" in text
    assert "Scene 1, boy, shot 1, take 1" in text
    levels = text.split("per 0.5 s: ")[1].split("\n")[0].split()
    assert int(levels[1]) > -30 and int(levels[-1]) < -80  # tone, then silence
    assert sum(b["type"] == "image" for b in sent["content"]) == 20

    out = sorted(os.listdir(tmp_path / "out"))
    assert [n.split(".")[-1] for n in out] == ["json", "otio", "md"]
    timeline = otio.adapters.read_from_file(str(tmp_path / "out" / out[1]))
    clip = timeline.video_tracks()[0][0]
    assert clip.source_range.start_time.value == 108000
    assert os.path.exists(clip.media_reference.target_url)
    sheet = (tmp_path / "out" / out[2]).read_text()
    assert "Shoes" in sheet and "0:04.0 long" in sheet

    # Rebuild from the saved plan: no call to Claude.
    monkeypatch.setattr(cae, "ask_claude", lambda *a: pytest.fail("asked Claude again"))
    monkeypatch.setattr(sys, "argv", base + ["--from-plan", str(tmp_path / "out" / out[0])])
    cae.main()
    assert "Done." in capsys.readouterr().out


def test_errors_reach_the_terminal(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["x", "--folder", str(tmp_path)])
    with pytest.raises(SystemExit):
        cae.main()
    assert "No takes found" in capsys.readouterr().out


def test_schema_requires_every_field():
    def check(node):
        if node.get("type") == "object":
            assert node["required"] == list(node["properties"])
            assert node["additionalProperties"] is False
        for child in list(node.get("properties", {}).values()) + [node.get("items")]:
            if child:
                check(child)
    check(cae.EDIT_SCHEMA)
