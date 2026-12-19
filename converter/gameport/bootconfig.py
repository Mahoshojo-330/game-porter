"""The game's boot.config (in *_Data): Unity player start-up settings, one `key=value` per line.

Graphics jobs: a Windows build made with "Graphics Jobs" on has `gfx-enable-gfx-jobs=1` (and often
`gfx-enable-native-gfx-jobs=1`). Unity 2021.1.29f1's Mac player then deadlocks on Metal: the main thread releases a
RenderTexture and waits on the render thread (GfxDeviceWorker::WaitOnCPUFence), while the render thread waits for
the async job frame to end (GfxDeviceMetal::EndAsyncJobFrame), which never happens. Seen as a hang the first time a
screen uses a render texture (e.g. a blurred background). Without those two lines the player starts with
"threaded=1; jobified=0": multithreaded rendering (the render thread) stays on, only graphics jobs are off.

Which Unity versions have the deadlock is not known beyond 2021.1.29f1; "auto" turns graphics jobs off for every
version before 2022.1. local.json "graphics_jobs": "off" turns them off for any version, "keep" never touches them.
"""
import re

FILE = "boot.config"
GRAPHICS_JOBS_KEYS = ("gfx-enable-gfx-jobs", "gfx-enable-native-gfx-jobs")
MODES = ("auto", "off", "keep")
AUTO_BEFORE = (2022, 1)  # "auto" turns graphics jobs off for Unity versions before this


def _lines(text):
    return text.splitlines(keepends=True)


def _key(line):
    return line.split("=", 1)[0].strip() if "=" in line else None


def graphics_jobs(text):
    """{key: value} of the graphics-jobs lines in boot.config text (only the keys that are there)."""
    found = {}
    for line in _lines(text):
        key = _key(line)
        if key in GRAPHICS_JOBS_KEYS:
            found[key] = line.split("=", 1)[1].strip()
    return found


def enabled(settings):
    """True when the settings turn graphics jobs on (Unity writes "1"; an empty value means off)."""
    return any(v not in ("", "0", "false", "False") for v in settings.values())


def without_graphics_jobs(text):
    """boot.config text without its graphics-jobs lines; every other line, and the line endings, stay as they are."""
    return "".join(line for line in _lines(text) if _key(line) not in GRAPHICS_JOBS_KEYS)


def _version(unity):
    m = re.match(r"(\d+)\.(\d+)", str(unity))
    return (int(m.group(1)), int(m.group(2))) if m else None


def decide(unity, settings, mode="auto"):
    """(turn_off, reason) for a game of Unity version `unity` with boot.config graphics-jobs `settings`."""
    if mode not in MODES:
        raise ValueError(f'graphics_jobs in local.json must be one of {", ".join(MODES)}, not {mode!r}')
    if not enabled(settings):
        return False, "The game doesn't use graphics jobs."
    if mode == "keep":
        return False, 'Kept on ("graphics_jobs": "keep" in local.json).'
    if mode == "off":
        return True, 'Turned off ("graphics_jobs": "off" in local.json); multithreaded rendering stays on.'
    version = _version(unity)
    if version is not None and version < AUTO_BEFORE:
        return True, (f"Turned off: with graphics jobs, Unity {unity}'s Mac player can hang (Metal deadlock); "
                      "multithreaded rendering stays on.")
    return False, (f"Kept on: no hang is known for Unity {unity}. If the game hangs, convert again with "
                   '"graphics_jobs": "off" in local.json.')
