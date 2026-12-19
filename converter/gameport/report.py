"""Plain-language summary of a conversion, and the report files <Name>-report.json and <Name>-report.md.

summarize(report) turns the technical report into {status, headline, evidence, attention, what_we_did, checks,
whats_missing, next_steps} for someone who is not a porting expert. write_reports() stores it as report["summary"]
and writes the Markdown report with those sections first and the technical step list last.
"""
import collections
import json
from fnmatch import fnmatchcase
from pathlib import Path

from .fmod import FMOD_CORE_PLUGIN_FILES
from .paths import shown
from .tools import package_dir

GRAPHICS_APIS = {2: "DirectX 11", 16: "Metal", 17: "OpenGL", 18: "DirectX 12", 21: "Vulkan"}
BACKENDS = {"mono": "Mono", "il2cpp": "IL2CPP"}

# Windows-only native plug-ins seen in real games, the most serious first. stems: file names (lower case, no .dll; "*"
# matches anything); companions: more files of the same plug-in, recognized only next to one of the stems; note: what is
# lost without it; status: what the check before a conversion (preflight.py) makes of it ("unsupported" stops the
# conversion unless the user lets it go on, "warning" and "optional" don't). Steam's and FMOD's own libraries are
# looked at by preflight.py itself, since their Mac versions can be added.
Plugin = collections.namedtuple("Plugin", "name status stems note companions", defaults=((),))
PLUGINS = [
    Plugin("FMOD sound", "unsupported", {"fmod", "fmodl", "fmodstudio", "fmodstudiol"},
           "The game's sound engine (FMOD) is Windows-only, so the game will probably have no sound, and it may not "
           "start"),
    Plugin("Wwise Audio", "unsupported", {"aksoundengine"},
           "The game's sound engine (Wwise) is Windows-only, so the game will probably have no sound, and it may not "
           "start", companions=("ak*",)),
    Plugin("Anti-cheat", "unsupported",
           {"easyanticheat*", "beclient*", "battleye*", "eos_anticheat*", "nprotect*", "gameguard*", "vgk",
            "anticheat"},
           "The game's anti-cheat is Windows-only, so online play that checks for it won't work, and the game may "
           "refuse to start"),
    # FMOD for Unity turns all its sound off when an add-on its settings list can't be loaded (CheckInitResult in its
    # RuntimeManager.cs), so this isn't only about 3D effects
    Plugin("FMOD 3D audio add-on", "warning", {"resonanceaudio", "gvraudio"},
           "A 3D audio spatializer (an add-on for the FMOD sound engine) is Windows-only; a game that loads it may "
           "have no sound, while other games sound the same without it"),
    Plugin("Unity Burst code", "optional", {"lib_burst_generated"},
           "Faster versions of some of the game's code (made with Unity's Burst) are Windows-only; the game runs its "
           "normal code instead, which works but can be slower"),
    Plugin("Steam", "warning", {"steam_api", "steam_api64", "csteamworks"},
           "Steam features such as achievements are unavailable; the game decides for itself whether it needs Steam"),
    Plugin("GOG Galaxy", "unsupported", {"galaxy", "galaxy64", "galaxycsharpglue"},
           "GOG Galaxy features such as achievements are unavailable"),
    Plugin("Epic Online Services", "unsupported", {"eossdk-win64-shipping", "eossdk-win32-shipping"},
           "Epic Online Services features, such as Epic sign-in, achievements and online play through Epic, are "
           "unavailable"),
    Plugin("Windows controller helper", "optional", {"xinputinterface", "xinputinterface64"},
           "A Windows controller helper is left out; Unity's own controller support remains"),
    Plugin("InControl controller helper", "optional", {"incontrolnative"},
           "A native controller helper is left out; controllers usually still work through Unity's input"),
    Plugin("Discord status", "optional", {"discord_game_sdk"},
           "Discord status, which shows friends what you are playing, is unavailable"),
    Plugin("FBX model helper", "optional", {"unityfbxsdknative"},
           "A helper for loading 3D model files while the game runs is left out; games rarely use it"),
    Plugin("Windows runtime files", "optional",
           {"vcruntime*", "msvcp*", "ucrtbase*", "concrt*", "d3dcompiler_*", "api-ms-win-*"},
           "Microsoft's runtime files, which only Windows programs need, are left out"),
]
# Windows-only engine modules that Unity's Mac player does not have.
MODULES = {"UnityEngine.NVIDIAModule.dll": "NVIDIA DLSS upscaling", "UnityEngine.AMDModule.dll": "AMD FSR upscaling"}
STAGES = {"inspect": "looking at the game folder", "tools": "looking for the tools it needs",
          "shaders": "translating graphics effects", "graphics_api": "switching the graphics to Metal",
          "video": "preparing the videos", "adapters": "applying game-specific fixes",
          "assemble": "building the app", "shader_check": "checking the graphics effects on this Mac",
          "boot_test": "test-starting the game", "report": "writing the report"}
CHECKS = (("shader_check", "Graphics check", "the graphics check"), ("boot_test", "Test start", "the test start"))
STATE_WORDS = {"passed": "passed", "failed": "failed", "unavailable": "not possible here", "skipped": "skipped"}
# Unity versions whose Mac player can't open built-in videos from an app path with a space (Hollow Knight on
# 6000.0.61f1, HK4). Unity 2020.3.25f1 and 6000.3.24f1 played them from such paths in tests. Apps
# with the launcher (helpers/launcher.c) avoid it; these warnings are for apps made without it.
SPACE_PATH_VIDEO_BUG = ("6000.0.",)
FMOD_LEFT_OUT = ("no_mac_library", "version_mismatch", "incompatible_arch", "unreadable_bindings")  # "fmod" step
CONVERT_ANYWAY = ("To try the game without the parts named above, convert again with --allow-missing-packages. What "
                  "needs them won't work, and the game may not start.")
PLAYTHROUGH = "a playthrough (gameplay, controls, saving and loading, later scenes, audio and videos)"
PROTECTION = ("the game runs without internet, can't read your other files, and can only save inside its test-mode "
              "folder")


def short(v):
    """Scalars and short lists of numbers go on the summary line; long lists are listed below it."""
    if isinstance(v, dict):
        return False
    if isinstance(v, list):
        return len(v) <= 4 and all(isinstance(x, (int, float)) for x in v)
    return True


def _n(count, word, plural=None):
    return f"{count:,} {word if count == 1 else plural or word + 's'}"


def _describe(p):
    return f"{p.get('product')}, Unity {p.get('unity')}, {BACKENDS.get(p.get('backend'), 'unknown')} scripting"


def file_counts(manifest):
    """Sort the assemble manifest (origins written by assemble.py) into what happened to each game file."""
    c = {"unchanged": 0, "converted": 0, "mac": 0, "added": 0, "edited": 0, "modules": [], "plugins": []}
    for key, v in manifest.items():
        origin = v if isinstance(v, str) else v["origin"]
        if origin in ("windows", "converted", "added"):
            c["unchanged" if origin == "windows" else origin] += 1
        elif origin.startswith("unity-install") or "template" in origin:
            c["mac"] += 1          # replaced by the Mac player's own copy
        elif "engine module" in origin:
            c["modules"].append(Path(key).name)
        elif "plug-in" in origin:
            c["plugins"].append(Path(key).name)
        else:
            c["edited"] += 1       # ScriptingAssemblies.json without the dropped modules
    c["game"] = len(manifest) - c["added"]
    return c


def known_plugins(plugins):
    """([(PLUGINS entry, its files)], [the other files]) for native plug-ins (file names or Data-relative paths)."""
    known, left = [], list(plugins)
    for entry in PLUGINS:
        files = [p for p in left if _named(p, entry.stems)]
        if files:
            files += [p for p in left if p not in files and _named(p, entry.companions)]
            left = [p for p in left if p not in files]
            known.append((entry, files))
    return known, left


def _named(path, stems):
    return any(fnmatchcase(Path(path).stem.lower(), stem) for stem in stems)


def plugin_notes(plugins):
    """One plain sentence per Windows-only feature lost with the native plug-ins (Data-relative paths)."""
    known, unknown = known_plugins(sorted({Path(p).name for p in plugins}, key=str.lower))
    notes = []
    for entry, files in known:
        label = "Windows-only file" if len(files) == 1 else "Windows-only files"
        notes.append(f"{entry.note} ({label}: {', '.join(files)}).")
    notes += [f"An unknown Windows-only add-on ({n}) is left out. If the game needs it, a feature may be missing or "
              "the game may not work." for n in unknown]
    return notes


def code_patcher_note(patchers):
    """Harmony and MonoMod change game code while it runs (usually for mods); older versions fail on arm64."""
    if not patchers:
        return []
    names = ", ".join(sorted({Path(p).name for p in patchers}, key=str.lower))
    return [f"The game includes Harmony or MonoMod ({names}), which change the game's code while it runs, usually "
            "for mods. Older versions of them don't work on Apple Silicon Macs: if the game crashes when it starts "
            "or loads mods, it needs newer versions of these files."]


def dropped_notes(dropped):
    """Shader programs Metal cannot run, grouped into plain sentences ([{shader, stage, reason}])."""
    groups = {"vr": set(), "debug2d": set(), "geometry": set(), "other": set()}
    for d in dropped:
        name = d["shader"]
        if "/VR/" in name or name.startswith(("XR/", "Hidden/XR")):
            groups["vr"].add(name)
        elif name.startswith("Hidden/Physics2D/"):
            groups["debug2d"].add(name)
        elif d["reason"] == "unsupported-stage":
            groups["geometry"].add(name)
        else:
            groups["other"].add(name)
    n = {k: len(v) for k, v in groups.items()}
    be = {k: "is" if v == 1 else "are" for k, v in n.items()}
    notes = []
    if n["vr"]:
        notes.append(f"{_n(n['vr'], 'VR-only effect')} can't run on Macs and {be['vr']} left out; the game only "
                     "needs " + ("it" if n["vr"] == 1 else "them") + " in VR.")
    if n["debug2d"]:
        notes.append(f"{_n(n['debug2d'], 'effect')} that Unity uses to draw 2D-physics shapes for debugging can't be "
                     f"translated yet and {be['debug2d']} left out; players normally never see "
                     + ("it." if n["debug2d"] == 1 else "them."))
    if n["geometry"]:
        notes.append(f"{_n(n['geometry'], 'graphics effect')} that need{'s' if n['geometry'] == 1 else ''} geometry "
                     "shaders, which Macs don't have, "
                     f"{be['geometry']} left out, as in Unity's own Mac builds; some visuals may be simpler or "
                     "missing.")
    if n["other"]:
        notes.append(f"{_n(n['other'], 'graphics effect')} couldn't be translated and {be['other']} left out; if the "
                     "game uses " + ("it" if n["other"] == 1 else "them") + ", some visuals may be missing.")
    return notes


def summarize(report):
    """{status, headline, what_we_did, whats_missing, next_steps} in plain words."""
    status = report["result"]
    p = report.get("profile") or {}
    game = p.get("product") or "The game"
    if status == "built":
        return _built(report, p, game)
    if status == "unsupported":
        can_override = (report.get("preflight") or {}).get("can_override")
        return {"status": status, "headline": f"{game} can't be converted yet.", "evidence": None, "attention": False,
                "what_we_did": [f"Looked at the game folder ({_describe(p)}). Nothing was changed and no app was "
                                "made."],
                "whats_missing": list(report.get("blockers", [])),
                "next_steps": [CONVERT_ANYWAY if can_override else
                               "This converter has no way around the reason above yet.",
                               "If the game is also sold for Mac, that version is the simplest way to play it here."]}
    err = report.get("error") or {}
    did = [f"Looked at the game folder ({_describe(p)})."] if p else []
    did.append(f"Stopped while {STAGES.get(err.get('stage'), 'converting')}. The game folder was not changed and no "
               "app was made.")
    kind = err.get("kind")
    if kind == "conversion":
        steps = ["The converter doesn't handle something in this game yet; the technical details below show where "
                 "it stopped."]
    elif kind == "unexpected":
        steps = ["Try again. If it fails the same way, the technical details below show where it stopped."]
    elif kind == "packages":
        steps = ["Get the packages named above, then convert again.", CONVERT_ANYWAY]
    elif kind == "cancelled":
        steps = ["Convert again when you're ready."]
    else:
        steps = ["Fix the problem above, then convert again."]
    return {"status": "failed", "headline": err.get("headline", "Conversion failed."), "evidence": None,
            "attention": False, "what_we_did": did,
            "whats_missing": [err["message"]] if err.get("message") else [], "next_steps": steps}


def _built(report, p, game):
    steps = {s["name"]: s for s in report["steps"]}
    files = file_counts(report.get("manifest", {}))
    did = [f"Copied {files['unchanged']:,} of the game's {files['game']:,} files exactly as they are.",
           f"Used Unity's own Mac player (Unity {p['unity']}) from your Unity install in place of the Windows one, "
           f"including the Mac versions of {_n(files['mac'], 'engine and runtime file')}."]
    code = steps.get("code")
    if code:
        did.append(f"Translated the game's code (GameAssembly.dll: {code['functions']:,} functions of Windows PC "
                   "machine code) into code for Apple Silicon. Unity's Mac player runs the translation; none of the "
                   "Windows machine code runs.")
    s = steps.get("shaders")
    if s and s["shaders_converted"]:
        did.append(f"Translated {_n(s['shaders_converted'], 'graphics effect')} (shaders) in {_n(s['files'], 'file')} "
                   "for the Mac's graphics system (Metal).")
    g = steps.get("graphics_api")
    if g:
        before = GRAPHICS_APIS.get(g["before"][0], f"graphics API {g['before'][0]}")
        did.append(f"Switched the game's graphics setting from {before} to Metal.")
    gj = steps.get("graphics_jobs")
    if gj and gj.get("turned_off"):
        did.append("Turned off Unity's graphics jobs in the game's start-up settings (boot.config): with them, this "
                   "Unity version's Mac player can hang. Multithreaded rendering stays on.")
    videos = p.get("video_clips", 0)
    mv = steps.get("mac_video_shader")
    if mv and mv.get("file"):
        made = f", made by your Unity {p['unity']}" if mv.get("source", "").startswith("made") else ""
        did.append(f"Added the Mac video-playback effect{made}, which Windows builds don't include, for the game's "
                   f"{_n(videos, 'video')}.")
    a = steps.get("adapter_teamcherry_cinematics")
    if a and a["videos"]:
        did.append(f"Added {_n(a['videos'], 'cutscene video')} so {'it plays' if a['videos'] == 1 else 'they play'} "
                   "wherever the app is kept.")
    st = steps.get("steam")
    if st and st.get("status") == "installed":
        bundles = st.get("bundles") or []
        parts = ["Added Mac Steam support" + (f" ({', '.join(bundles)})" if bundles else "")]
        if st.get("patched_structs"):
            parts.append(f"patched {_n(st['patched_structs'], 'Steam data structure')} for macOS 4-byte alignment")
        if st.get("translated_functions"):
            parts.append(f"set up its calls to {_n(st['translated_functions'], 'Steam function')} to work with the "
                         "Mac Steam library")
        if st.get("app_id"):
            parts.append(f"set Steam App ID {st['app_id']} in Info.plist")
        did.append(_join(parts) + ".")
    fm = steps.get("fmod") or {}
    if fm.get("status") == "installed":
        what = ", ".join(fm.get("bundles") or [])
        if fm.get("mac_version"):
            what += f"; FMOD {fm['mac_version']}"
            if fm.get("game_version") not in (None, fm["mac_version"]):
                what += f" in place of the game's {fm['game_version']}"
        did.append("Added Mac FMOD audio support" + (f" ({what})" if what else "") + ".")
    if steps.get("launcher"):
        did.append("Added a small starter so the game's built-in videos play wherever the app is kept: when the "
                   "app's path has a space or another special character, it starts the game through a link with a "
                   "plain path (Unity 6000.0's Mac player can't open built-in videos from such paths).")
    if files["modules"]:
        what = ", ".join(MODULES.get(m, m[:-4] if m.endswith(".dll") else m) for m in sorted(files["modules"]))
        did.append(f"Left out {_n(len(files['modules']), 'Windows-only engine part')} that Unity's Mac player doesn't "
                   f"have either ({what}).")
    did.append("Signed the app so macOS will run it (an ad hoc signature made on this Mac).")

    native_plugins = list(p.get("native_plugins", []))
    steam_missing_notes = []
    if st and st.get("status") == "installed":
        replaced = set(st.get("replaced_plugins") or ())
        if replaced:
            native_plugins = [np for np in native_plugins if np not in replaced]
        else:
            native_plugins = [np for np in native_plugins if Path(np).name.lower() not in ("steam_api.dll", "steam_api64.dll")]
        if not st.get("app_id"):
            steam_missing_notes.append(
                "No Steam App ID was found in the game folder or Steam manifest. Place a steam_appid.txt file next to "
                "the app (or set SteamAppId) so Steam knows which game it is."
            )
        left = len(st.get("undeclared_functions") or ()) + len(st.get("refused_functions") or ())
        if left:
            steam_missing_notes.append(
                f"{_n(left, 'Steam function')} the game's code names can't be called from this Mac (the technical "
                "details list them); if the game uses one, that Steam feature fails and the game decides what "
                "happens next.")
    elif st and st.get("status") in ("version_mismatch", "incompatible_arch", "unreadable_bindings",
                                     "no_interop_source"):
        steam_files = sorted({Path(np).name for np in native_plugins
                              if Path(np).name.lower() in ("steam_api.dll", "steam_api64.dll")}, key=str.lower)
        native_plugins = [np for np in native_plugins if Path(np).name.lower() not in ("steam_api.dll", "steam_api64.dll")]
        suffix = ""
        if steam_files:
            label = "Windows-only file" if len(steam_files) == 1 else "Windows-only files"
            suffix = f" ({label}: {', '.join(steam_files)})"
        if st["status"] == "version_mismatch":
            steam_missing_notes.append(
                f"Steam library version mismatch: game needs {_n(st.get('missing_symbols', 0), 'symbol')} not in the "
                f"local Mac Steam library; Steam features such as achievements are unavailable{suffix}."
            )
        elif st["status"] == "no_interop_source":
            steam_missing_notes.append(
                f"Steam was left out: {st.get('reason') or 'the Steamworks.NET package of the Mac Steam library is missing'}"
                f". Put the Steamworks.NET .unitypackage the library comes from in {shown(package_dir('steam'))} and "
                f"convert again; until then Steam features such as achievements are unavailable{suffix}."
            )
        elif st["status"] == "unreadable_bindings":
            files = ", ".join(st.get("unreadable") or ()) or "a Managed file"
            steam_missing_notes.append(
                f"Steam was left out: the game's Steam code ({files}) couldn't be read, so it couldn't be prepared "
                f"for this Mac; Steam features such as achievements are unavailable{suffix}."
            )
        else:
            steam_missing_notes.append(
                "The local Mac Steam library does not include Apple Silicon (arm64) support; Steam features such as "
                f"achievements are unavailable{suffix}."
            )
    fmod_missing_notes = []
    if fm.get("status") == "installed":
        replaced = set(fm.get("replaced_plugins") or ())
        native_plugins = [np for np in native_plugins if np not in replaced]
    elif fm.get("status") in FMOD_LEFT_OUT:  # an IL2CPP game's FMOD keeps the general note in PLUGINS
        is_core = {np: Path(np).name.lower() in FMOD_CORE_PLUGIN_FILES for np in native_plugins}
        fmod_missing_notes.append(_fmod_note(fm, [np for np in native_plugins if is_core[np]]))
        native_plugins = [np for np in native_plugins if not is_core[np]]
    missing = fmod_missing_notes + plugin_notes(native_plugins) + steam_missing_notes
    missing += code_patcher_note(p.get("code_patchers", []))
    if code:
        missing.append("Converting IL2CPP games is new: so far one game has been played through after conversion. "
                       + (f"{_n(code['unsupported_instructions'], 'rarely used instruction')} in its code "
                          "can't be translated yet; if the game reaches one, it stops with an error. "
                          if code.get("unsupported_instructions") else "")
                       + "Windows features its code uses that the translation doesn't provide yet also stop it "
                         "with an error.")
    missing += dropped_notes(s.get("dropped_detail", []) if s else [])
    uncovered = videos - (a["videos"] if a else 0)  # embedded videos the game still opens from inside the app
    if videos and "mac_video_shader" not in steps:
        reason = (steps.get("mac_video_shader_missing") or {}).get("reason", "")
        missing.append(f"The game's {_n(videos, 'video')} may not play: the Mac video-playback effect, which Windows "
                       f"builds don't include, couldn't be added. {reason}".rstrip())
    app = Path(report["app"])
    space_bug = p.get("unity", "").startswith(SPACE_PATH_VIDEO_BUG) and "launcher" not in steps
    space_warned = uncovered > 0 and " " in str(app) and "launcher" not in steps
    if space_warned:
        missing.append(f"The app is in a folder whose path contains a space, and Unity {p['unity']}'s Mac player can't "
                       "open the game's built-in videos from there. Move the app to a folder whose path has no "
                       "spaces." if space_bug else
                       "The app is in a folder whose path contains a space. One Unity version (6000.0) can't open "
                       "built-in videos from such a path; others played them in tests. If the game's videos don't "
                       "play, move the app to a folder whose path has no spaces.")
    v = report.get("validation") or {}
    shader, boot = v.get("shader_check") or {}, v.get("boot_test") or {}
    missing += check_problems(v)
    if boot.get("video_errors_total") and not space_warned:
        errors = _n(boot["video_errors_total"], "video error")
        missing.append(f"In its test start the game couldn't open a video ({errors} in its log), so some of its "
                       "videos may not play. The technical details below list them.")
    saves_info = v.get("saves") or {}
    saves = saves_info.get("at_risk", saves_info.get("existing") or [])
    command = (v.get("test_mode") or {}).get("command")
    launcher = Path(command).name if command else None
    nxt = []
    if saves:
        if saves_info.get("separate") is False:
            risk = (f"In its test start, {app.name} saved where your existing saves are ({_join(saves)}), so opening "
                    "it directly would load and change them")
        else:
            risk = (f"Saves for this game already exist at {_join(saves)}, and it isn't known whether {app.name} uses "
                    "them (" + ("it saved nothing during its test start" if "wrote_own_folder" in boot else
                                "it wasn't test-started") + ")")
        nxt.append(f"{risk}. To keep them untouched, play with {launcher} (in {Path(command).parent.name}, next to "
                   "the app)." if launcher else f"{risk}. Back them up first if you want to keep them as they are.")
    nxt += [f"Open {app.name} (in {app.parent}) and try the game.",
            "If macOS won't open it the first time, go to System Settings > Privacy & Security and click Open Anyway "
            "(on macOS 14 or earlier: Control-click the app and choose Open). The app is signed ad hoc on this Mac, "
            "not notarized by Apple."]
    if st and st.get("status") == "installed":
        nxt.append("Make sure Steam is open before launching the game.")
    if launcher and not saves:
        nxt.append(f"To try the game without it touching anything else on this Mac, open {launcher} (in "
                   f"{Path(command).parent.name}, next to the app).")
    if boot.get("state") == "failed":
        nxt.append("The technical details below show why the test start failed" +
                   (f"; the game's own log is {boot['log']}." if boot.get("log") else "."))
    if uncovered > 0 and space_bug:
        nxt.append("Keep the app in a folder whose path has no spaces, or the game's videos won't play.")
    pending = [what for key, _label, what in CHECKS if (v.get(key) or {}).get("state") in ("unavailable", "skipped")]
    nxt.append("Not checked yet: " + (" and ".join(pending) + " (see Checks on this Mac), and " if pending else "")
               + PLAYTHROUGH + ".")
    headline = {"passed": f"{game} is converted and started correctly in a test run on this Mac.",
                "failed": f"{game} is converted, but it did not start correctly in a test run."}.get(
        boot.get("state"), f"{game} is converted and ready to try on this Mac.")
    return {"status": "built", "headline": headline,
            "evidence": "boot-tested" if boot.get("state") == "passed" else "built",
            "attention": "failed" in (shader.get("state"), boot.get("state")),
            "what_we_did": did, "checks": check_lines(v), "whats_missing": missing, "next_steps": nxt}


def _fmod_note(fm, plugins):
    """Why the game's FMOD sound was left out (the "fmod" step `fm`), what that means and what helps."""
    files = sorted({Path(p).name for p in plugins}, key=str.lower)
    label = "Windows-only file" if len(files) == 1 else "Windows-only files"
    effect = "the game will probably have no sound, and it may not start" + (
        f" ({label}: {', '.join(files)})" if files else "")
    version = fm.get("game_version")
    minor = version.rpartition(".")[0] if version else ""
    same = minor and (fm.get("mac_version") or "").startswith(minor + ".")  # then only a newer patch can help
    package = f"{'a newer' if same else 'the'} FMOD for Unity" + (f" {minor}" if minor else "")
    put = f"Put {package} package (.unitypackage, from fmod.com) in {shown(package_dir('fmod'))} and convert again."
    if fm["status"] == "no_mac_library":
        engine = f"FMOD {version}" if version else "FMOD"
        return (f"The game's sound engine ({engine}) is Windows-only, and no Mac FMOD for Unity package was found in "
                f"{shown(package_dir('fmod'))}, so {effect}. {put}")
    if fm["status"] == "unreadable_bindings":
        unread = ", ".join(fm.get("unreadable") or ()) or "a Managed file"
        return (f"The game's sound engine (FMOD) was left out: the game's FMOD code ({unread}) couldn't be read, so "
                f"it couldn't be checked against the Mac library; {effect}.")
    if fm["status"] == "version_mismatch":
        reason = fm.get("reason") or (f"the game needs {_n(fm.get('missing_symbols', 0), 'FMOD function')} the Mac "
                                      "library doesn't have")
        return f"The game's sound engine was left out because of an FMOD version mismatch: {reason}. So {effect}. {put}"
    return ("The game's sound engine (FMOD) was left out: the local Mac FMOD library does not include Apple Silicon "
            f"(arm64) support, so {effect}. {put}")


def _join(items):
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def check_lines(v):
    """The "Checks on this Mac" section in plain words (empty when no checks were recorded)."""
    if not v:
        return []
    lines = []
    for key, label, _what in CHECKS:
        rec = v.get(key) or {}
        if rec.get("state"):
            lines.append(f"{label}: {STATE_WORDS.get(rec['state'], rec['state'])}. {rec.get('message', '')}".strip())
    boot = v.get("boot_test") or {}
    if boot.get("state") in ("passed", "failed"):
        if boot.get("rejected_total"):
            lines.append(f"During the test start the game reported {_n(boot['rejected_total'], 'graphics message')} "
                         "about effects it could not use; some visuals may be missing.")
        if boot.get("exceptions_total"):
            lines.append(f"During the test start the game's own code logged {_n(boot['exceptions_total'], 'error')}; "
                         "this is common and often harmless, but it can point to a problem.")
        if boot.get("home_files_total") is not None:
            lines.append(f"The game wrote {_n(boot['home_files_total'], 'file')} into its test home folder.")
    if boot.get("state") in ("passed", "failed"):
        lines.append(f"In test mode and in the test start {PROTECTION}.")
    elif (v.get("test_mode") or {}).get("command"):
        lines.append(f"In test mode {PROTECTION}.")
    saves = v.get("saves") or {}
    if saves.get("existing") and saves.get("separate"):
        lines.append(f"Existing saves for this game were found on this Mac ({_join(saves['existing'])}). They stay "
                     f"separate: in the test start, this copy saved in {saves.get('own')} instead.")
    elif saves.get("existing"):
        lines.append(f"Existing saves for this game were found on this Mac: {_join(saves['existing'])}.")
    elif "existing" in saves:
        lines.append("No existing saves for this game were found on this Mac.")
    env = next(((v.get(k) or {}).get("environment") for k, _l, _w in CHECKS if (v.get(k) or {}).get("environment")),
               None)
    if env and env.get("macos"):
        lines.append(f"This Mac: macOS {env['macos']}" + (f", {env['gpu']}." if env.get("gpu") else "."))
    lines.append(f"Not tested by these checks: {PLAYTHROUGH[len('a playthrough ('):-1]}.")
    return lines


def check_problems(v):
    """What's missing because a check failed (plain words)."""
    out = []
    shader, boot = v.get("shader_check") or {}, v.get("boot_test") or {}
    if shader.get("state") == "failed":
        out.append(f"Graphics check: {shader.get('message', '')}".strip())
    if boot.get("state") == "failed":
        out.append(f"Test start: {boot.get('message', '')}".strip())
    if boot.get("real_saves_changed"):
        out.append(f"Your existing saves at {_join(boot['real_saves_changed'])} changed while the test start ran. The "
                   "protection may not cover everything this game does; back them up before playing.")
    return out


def write_reports(report, report_json, report_md):
    """Add report["summary"] and write both report files (the summary comes first in each). Returns the summary."""
    summary = report["summary"] = summarize(report)
    doc = dict(summary=summary, **{k: v for k, v in report.items() if k != "summary"})
    Path(report_json).write_text(json.dumps(doc, indent=1, default=str))
    Path(report_md).write_text("\n".join(markdown(report)) + "\n")
    return summary


def markdown(report):
    s = report["summary"]
    lines = [f"# {s['headline']}", ""]
    if s["status"] == "built":
        lines += [f"The app: `{report['app']}`", ""]
    else:
        for m in s["whats_missing"]:  # unsupported or failed: the plain reason comes first
            lines += [m, ""]
    lines += ["## What we did", ""] + [f"- {x}" for x in s["what_we_did"]] + [""]
    if s.get("checks"):
        lines += ["## Checks on this Mac", ""] + [f"- {x}" for x in s["checks"]] + [""]
    if s["status"] == "built":
        lines += ["## What's missing", ""] + ([f"- {x}" for x in s["whats_missing"]] or ["- Nothing we know of."])
        lines += [""]
    lines += ["## Next steps", ""] + [f"- {x}" for x in s["next_steps"]] + [""]
    return lines + ["## Technical details", ""] + technical(report)


def technical(report):
    p = report.get("profile") or {}
    lines = [f"- Result: {report['result']}" + (f" in {report['seconds']} s" if "seconds" in report else "")]
    if p:
        lines.append(f"- Game: {p.get('product')} by {p.get('company')}, Unity {p.get('unity')}, {p.get('backend')}")
    if report.get("app"):
        lines.append(f"- App: `{report['app']}`")
    lines.append("")
    for s in report["steps"]:
        info = ", ".join(f"{k}: {v}" for k, v in s.items()
                         if k not in ("name", "dropped_detail", "detail") and short(v))
        lines.append(f"- **{s['name']}**: {info}")
        for item in (s.get("dropped") or [])[:20]:
            lines.append(f"  - {item}")
        for item in (s.get("sample_missing") or [])[:10]:
            lines.append(f"  - missing symbol: {item}")
        if s["name"] in ("steam", "fmod"):
            for name, why in (s.get("errors") or {}).items():
                lines.append(f"  - unreadable: {name}: {why}")
            refused = s.get("refused_functions") or []
            undeclared = s.get("undeclared_functions") or []
            for item in refused[:10]:
                lines.append(f"  - not called (the Mac library would call the game's own code): {item}")
            for item in undeclared[:10]:
                lines.append(f"  - not called ({s.get('source') or 'the package'} doesn't describe it): {item}")
            more = max(0, len(refused) - 10) + max(0, len(undeclared) - 10)
            if more:
                lines.append(f"  - and {_n(more, 'more function')}")
        if s.get("detail"):  # e.g. why Unity couldn't make the Mac video effect, with its log lines
            lines += ["", "  ```"] + [f"  {line}" for line in s["detail"].splitlines()] + ["  ```", ""]
    if report["result"] == "built":
        v = report.get("validation") or {}
        if (v.get("boot_test") or {}).get("state") == "passed":
            lines += ["", "Evidence: **Boot-tested** (built, then started in a protected test run until its first "
                      "scene loaded). Not yet: playthrough."]
        else:
            lines += ["", "Evidence: **Built** (structure checked, every converted file re-read). Not yet: boot test, "
                      "playthrough."]
        lines += technical_checks(v)
    err = report.get("error")
    if err:
        lines += ["", f"Stopped at **{err['stage']}**: {err['type']}: {err['detail']}"]
        if err.get("traceback"):
            lines += ["", "```", err["traceback"].rstrip(), "```"]
    if report["warnings"]:
        lines += ["", "### Warnings", ""] + [f"- {w}" for w in report["warnings"]]
    return lines


def technical_checks(v):
    """Details of the checks on this Mac for the technical section."""
    if not v:
        return []
    lines = ["", "### Checks on this Mac", ""]
    shader, boot = v.get("shader_check") or {}, v.get("boot_test") or {}
    env = shader.get("environment") or boot.get("environment") or {}
    lines.append(f"- Mac: macOS {env.get('macos') or 'unknown'}, GPU {env.get('gpu') or 'unknown'}")
    if shader:
        info = ", ".join(f"{k}: {shader[k]}" for k in ("sources", "programs", "effects", "checked", "failed_total",
                                                       "seconds") if k in shader)
        lines.append(f"- **shader_check**: {shader.get('state')}" + (f", {info}" if info else ""))
        for f in shader.get("failed", [])[:10]:
            used = ", ".join(sorted({f"{w['shader']} ({w['stage']}, pass {w['pass']})" for w in f["programs"]}))
            first = (f.get("error") or "").strip().splitlines()[:1]
            lines.append(f"  - {f['file']} used by {f['uses']} program(s): {used}: {first[0] if first else ''}")
    if boot:
        m = boot.get("milestones") or {}
        info = ", ".join(f"{k}: {boot[k]}" for k in ("seconds", "still_running", "exit_code", "gpu_in_log",
                                                     "home_files_total", "sandbox") if boot.get(k) is not None)
        lines.append(f"- **boot_test**: {boot.get('state')}" + (f", {info}" if info else ""))
        if m:
            lines.append("  - log milestones: " + ", ".join(f"{k} {'yes' if ok else 'no'}" for k, ok in m.items()))
        for key, label in (("rejected_shaders", "shaders the player rejected"), ("metal_errors", "Metal errors"),
                           ("exceptions", "exceptions"), ("video_errors", "video errors"),
                           ("blocked_hints", "possibly blocked by the protection")):
            for item in boot.get(key) or []:
                lines.append(f"  - {label}: {item['count']}x {item['line']}")
        for line in boot.get("crash") or []:
            lines.append(f"  - crash: {line}")
        for f in boot.get("home_files") or []:
            lines.append(f"  - wrote: {f}")
        if boot.get("real_saves_changed"):
            lines.append(f"  - real save locations changed during the run: {', '.join(boot['real_saves_changed'])}")
        if boot.get("log"):
            lines.append(f"  - log: `{boot['log']}`")
        if boot.get("traceback"):
            lines += ["", "```", boot["traceback"].rstrip(), "```"]
    if shader.get("traceback"):
        lines += ["", "```", shader["traceback"].rstrip(), "```"]
    t = v.get("test_mode") or {}
    lines.append(f"- test mode: `{t['command']}`" if t.get("command") else
                 f"- test mode: not written ({t.get('error', 'unknown reason')})")
    saves = v.get("saves") or {}
    lines.append("- existing saves (existence checked only): " + (", ".join(saves.get("existing") or []) or "none")
                 + f"; looked at {', '.join(saves.get('checked') or [])}")
    boot = v.get("boot_test") or {}
    if "saved_in" in boot:
        lines.append(f"- the test start saved in: {', '.join(boot['saved_in']) or 'nothing'}; own folder "
                     f"{boot.get('own_save_folder')}; separate from existing saves: {saves.get('separate')}")
    return lines
