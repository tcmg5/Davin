# Claude Auto Edit for short films

A first-cut assistant for narrative short films and movies in DaVinci Resolve. Claude looks at your takes, reads your film brief and shot list, and builds a new timeline with a marker on every cut that says why it's there. You and your editor take it from there.

It won't touch your footage or your existing timelines.

## Pick your route

| You have | Use |
|---|---|
| Resolve **Studio**, or a free version older than 21.1 | The script inside Resolve |
| Resolve **free 21.1 or newer** | The `--folder` route, then import the timeline file |

Blackmagic [moved Python scripting to Studio in 21.1](https://www.pugetsystems.com/blog/2026/09/10/how-davinci-resolve-free-v21-1-scripting-changes-affect-puget-bench/), so on the free version the script won't show up in the Scripts menu. Importing timelines is still free. Your version is under **DaVinci Resolve → About DaVinci Resolve**.

## Three stages

Editors don't jump to a finished cut, so the script doesn't either.

| Stage | What you get | Why |
|---|---|---|
| `selects` | The usable part of every good take, grouped by shot | You find out what you really have |
| `assembly` | The whole story in order, too long on purpose | Missing shots show up while you can still film them |
| `rough` | Scenes shaped for feeling and rhythm, with sound leading or trailing some cuts | Now it starts to play like a film |

The fine cut, color, music and sound mix are yours.

## Name your files

Claude can sort takes by scene if you name them like this:

```
S1_GIRL_08_T2.mov   scene 1, girl, shot 8, take 2
```

Other names work too, but `--scene` won't find them.

## Set up

**1. Install the tools.** You need Python 3.10 or newer.

```bash
pip install anthropic
pip install faster-whisper     # optional, only if people talk in your film
brew install ffmpeg            # Mac. On Windows: winget install ffmpeg
```

**2. Give it access to Claude.** This uses the Claude API, which is billed separately from a Claude subscription. Get a key at https://platform.claude.com, then:

```bash
mkdir -p ~/.claude_auto_edit && echo "sk-ant-..." > ~/.claude_auto_edit/api_key
```

Setting `ANTHROPIC_API_KEY` works too, as does signing in with `ant auth login` ([ant CLI](https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart)).

**3. Write a brief.** A plain text file: what the film is about, the scenes in order, what each should feel like, and anything that must never be shown. Claude treats the story order and the rules in it as fixed. Its own ideas go in a separate list for the director.

## Use it with a folder (any Resolve)

```bash
python3 claude_auto_edit.py --folder ~/Movies/film --scene 1 --stage assembly \
  --brief brief.txt --shot-list shots.txt
```

It writes a `.otio` timeline file to `~/.claude_auto_edit/`. In Resolve, choose **File → Import → Timeline** and pick it. Don't move the footage before importing.

## Use it inside Resolve (Studio)

Copy `claude_auto_edit.py` here and restart Resolve:

| OS | Folder |
|---|---|
| macOS | `~/Library/Application Support/Blackmagic Design/DaVinci Resolve/Fusion/Scripts/Edit/` |
| Windows | `%APPDATA%\Blackmagic Design\DaVinci Resolve\Support\Fusion\Scripts\Edit\` |
| Linux | `~/.local/share/DaVinciResolve/Fusion/Scripts/Edit/` |

Select your takes in the Media Pool, or open the bin they're in, then run **Workspace → Scripts → Edit → claude_auto_edit**. Messages appear in **Workspace → Console**.

You can also run it from a terminal without `--folder` while Resolve is open. Set **Preferences → System → General → External scripting using** to **Local** first.

## What you get

- **Timeline.** Picture on V1, sound on A1 and A2 so one shot's sound can run under the next.
- **Markers.** Blue is a normal cut. Pink is one half of a mirrored moment. Red means add a fade out there by hand.
- **Cut sheet** (`_cut_sheet.md`). Running time, average shot length, screen time per scene and character, missing shots, ideas to pitch, and a note on every take.
- **Plan** (`.json`). Change it and rebuild for free with `--from-plan edit_....json`.

## Options

| Option | What it does |
|---|---|
| `--stage` | `selects`, `assembly` or `rough` |
| `--scene 2` | Use one scene's takes. Claude gets a closer look at each |
| `--prompt "..."` | Notes for this pass, like a director would give |
| `--target-seconds 300` | Aim for a length |
| `--fps 24` | Timeline frame rate. The default is 30 |
| `--from-plan file.json` | Rebuild a saved plan without calling Claude |
| `--plan-only` | Save the plan and stop |
| `--effort`, `--model`, `--frames-per-clip`, `--no-transcribe`, `--no-markers` | Fine control |

The `CONFIG` block at the top of the script sets the defaults.

## Good to know

- **Claude sees stills, not motion.** It gets about 10 frames per take plus a loudness curve. It can miss a small look between two frames, so always watch the takes yourself.
- **Your footage leaves your computer.** Still frames, transcripts, your brief and your shot list are sent to the Claude API. Check that the people in it are okay with that.
- **Frame rate.** Film everything at the timeline's rate. The script warns about takes that don't match and about phone video with a rate that wanders.
- **Not handled:** music, separately recorded sound, titles, color and effects.
- **Refusals.** If a safety filter declines a request, the API retries it on a fallback model.

## Tests

```bash
pip install pytest opentimelineio && pytest
```

They need ffmpeg. They use a stand-in for Resolve, so do a quick check in the real app after changing the timeline code.
