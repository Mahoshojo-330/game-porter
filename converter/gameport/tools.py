"""Find the tools a conversion needs: the exact Unity version's Mac player, the object layouts (read from that same
Unity install), HLSLcc, and an optional override for the Mac video shader. Nothing is installed or downloaded here.

Settings come from converter/local.json (not tracked; see local.example.json), or $GAMEPORT_DATA_DIR/local.json when
that folder is set (paths.py):
  {"unity_roots": ["/path/to/Unity.app/Contents", ...],          extra Unity installs besides Unity Hub's
   "video_shaders": {"6000.0.61f1": "/path/to/Mac/unity_builtin_extra"},  optional: overrides the Mac video
                                                                  shader that the user's Unity makes (video_shader.py)
   "steam_mac_dylib": "/path/to/libsteam_api.dylib",              optional: see find_steam_mac_libraries
   "fmod_mac_dir": "/path/to/fmodstudio20235.unitypackage",       optional: see find_fmod_mac_libraries
   "graphics_jobs": "auto"}                                       optional: "auto", "off" or "keep"; whether the
                                                                  game's graphics jobs are turned off (bootconfig.py)
"""
import glob
import hashlib
import json
import os
import plistlib
import struct
from pathlib import Path

from .fmod import CORE_BUNDLES, bundle_binary, bundles_in, extract_bundles_from_unitypackage
from .layouts import LayoutError, Layouts
from .paths import REPO, data_dir, data_path, tool_path
from .steam import extract_bundle_from_unitypackage

LOCAL_CONFIG = REPO / "converter" / "local.json"
HUB = "/Applications/Unity/Hub/Editor/*/Unity.app/Contents"
STEAMWORKS_DIR = REPO / "tools" / "steamworks-net"
FMOD_DIR = REPO / "tools" / "fmod"


# Where they are now: in $GAMEPORT_DATA_DIR when it is set, else the folders above.
def local_config():
    return data_path("local.json", LOCAL_CONFIG)


def package_dir(kind):
    """The folder for the user's Mac packages: "steam" or "fmod"."""
    return data_path("steamworks-net", STEAMWORKS_DIR) if kind == "steam" else data_path("fmod", FMOD_DIR)


class ToolError(Exception):
    """A required tool is missing (message is meant for the user)."""


def load_config(path=None):
    p = Path(path) if path else local_config()
    return json.loads(p.read_text()) if p.is_file() else {}


def unity_installs(config):
    found = {}
    for contents in sorted(glob.glob(HUB)) + list(config.get("unity_roots", [])):
        contents = Path(contents)
        try:
            version = plistlib.loads((contents / "Info.plist").read_bytes())["CFBundleVersion"]
        except (OSError, KeyError, plistlib.InvalidFileException):
            continue
        found.setdefault(version, contents)
    return found


def find_unity(version, config, module="Mono"):
    """The Unity install of exactly `version`; module names the Mac Build Support it needs (Mono or IL2CPP)."""
    installs = unity_installs(config)
    if version in installs:
        return installs[version]
    have = ", ".join(sorted(installs)) or "none"
    raise ToolError(f"This game needs Unity {version} with Mac Build Support ({module}). Installed: {have}. "
                    f"Install exactly {version} from Unity Hub, including 'Mac Build Support ({module})'.")


def find_layouts(unity_contents):
    """The player layouts of the objects the converter reads, from the game's own Unity install."""
    try:
        return Layouts(unity_contents)
    except (LayoutError, OSError) as exc:
        raise ToolError(f"The Unity install at {unity_contents} is missing a file the converter reads object "
                        f"layouts from ({exc}). Reinstall this Unity version from Unity Hub.")
    except (ValueError, struct.error) as exc:
        raise ToolError(f"The Unity install at {unity_contents} stores its files in a format this converter "
                        f"can't read yet ({exc}).")


def find_launcher():
    """The launcher for apps with built-in videos (helpers/launcher.c): $GAMEPORT_LAUNCHER, else
    the standalone app's bin/, else tools/launcher/. None when it isn't built (helpers/build_launcher.sh)."""
    path = tool_path("GAMEPORT_LAUNCHER", "gameport-launcher", "launcher/gameport-launcher")
    return path if os.path.isfile(path) and os.access(path, os.X_OK) else None


def find_hlslcc():
    """The shader translator: $GAMEPORT_HLSLCC, else the standalone app's bin/, else tools/hlslcc/build/."""
    path = tool_path("GAMEPORT_HLSLCC", "hlslcc_cli", "hlslcc/build/hlslcc_cli")
    if not (os.path.isfile(path) and os.access(path, os.X_OK)):
        raise ToolError("The shader translator is not built. Run zsh setup.sh (or converter/helpers/build_hlslcc.sh) "
                        "once.")
    return path


def find_video_shader_override(version, config):
    p = config.get("video_shaders", {}).get(version)
    return Path(p) if p and Path(p).is_file() else None


def _steam_candidate(path, source=None):
    """Turn a Mac steam_api.bundle directory or libsteam_api.dylib file into a candidate dict, or None."""
    p = Path(path)
    if p.is_dir():
        dylib = p / "Contents/MacOS/libsteam_api.dylib"
        if dylib.is_file():
            return {"bundle": p, "dylib": dylib, "source": source or str(p)}
    elif p.is_file():
        return {"bundle": None, "dylib": p, "source": source or str(p)}
    return None


def find_steam_mac_libraries(config=None, steam_dir=None, cache_dir=None):
    """Find local universal/arm64 Mac libsteam_api.dylib candidates in priority order.

    1. $GAMEPORT_STEAM_MAC_DYLIB (if set in the environment, overrides all other locations; empty disables).
    2. `steam_mac_dylib` in local.json (optional override).
    3. package_dir("steam") (or `steam_dir`): extracted `steam_api.bundle` / `libsteam_api.dylib`, or
       cached extraction from its `.unitypackage` files (e.g. `Steamworks.NET_20.2.0.unitypackage`).
    """
    if "GAMEPORT_STEAM_MAC_DYLIB" in os.environ:
        env_val = os.environ["GAMEPORT_STEAM_MAC_DYLIB"].strip()
        if not env_val:
            return []
        cand = _steam_candidate(env_val, source=f"GAMEPORT_STEAM_MAC_DYLIB ({Path(env_val).name})")
        return [cand] if cand else []

    candidates = []
    seen = set()

    def add(cand):
        if cand is None:
            return
        key = str(cand["dylib"].resolve())
        if key not in seen:
            seen.add(key)
            candidates.append(cand)

    if config and config.get("steam_mac_dylib"):
        p = config["steam_mac_dylib"]
        add(_steam_candidate(p, source=f"local.json ({Path(p).name})"))

    base = Path(steam_dir) if steam_dir is not None else package_dir("steam")
    if base.is_dir():
        name = "steamworks-net" if data_dir() else "tools/steamworks-net"
        add(_steam_candidate(base / "steam_api.bundle", source=f"{name}/steam_api.bundle"))
        add(_steam_candidate(base / "libsteam_api.dylib", source=f"{name}/libsteam_api.dylib"))
        for sub in sorted(base.glob("*/steam_api.bundle"), reverse=True):
            if sub.parent.name.startswith("."):
                continue
            add(_steam_candidate(sub, source=f"{sub.parent.name}/steam_api.bundle"))
        extract_root = Path(cache_dir) if cache_dir is not None else base / ".extracted"
        for pkg in sorted(base.glob("*.unitypackage"), reverse=True):
            bundle, dylib = extract_bundle_from_unitypackage(pkg, extract_root / pkg.stem)
            if dylib:
                add({"bundle": bundle, "dylib": dylib, "source": pkg.name, "package": pkg})
    return candidates


def find_fmod_mac_libraries(config=None, fmod_dir=None, cache_dir=None):
    """Find local Mac FMOD for Unity libraries in priority order.

    1. $GAMEPORT_FMOD_MAC_DIR (if set in the environment, overrides all other locations; empty disables).
    2. `fmod_mac_dir` in local.json (optional override).
    3. package_dir("fmod") (or `fmod_dir`).

    Each names an FMOD for Unity .unitypackage, a Mac .bundle (the FMOD bundles next to it are used too), or a folder
    with fmodstudio.bundle, version folders that have one, and .unitypackage files (newest name first). Packages are
    extracted into `cache_dir`, else `.extracted/` in the folder of 3, and reused.

    Returns [{"bundles": {"fmodstudio.bundle": Path, ...}, "version": (2, 2, 35) or None, "source": str}]; only
    packages tell their version.
    """
    base = Path(fmod_dir) if fmod_dir is not None else package_dir("fmod")
    extract_root = Path(cache_dir) if cache_dir is not None else base / ".extracted"
    candidates, seen = [], set()

    def add(bundles, version, source):
        core = next((bundles[name] for name in CORE_BUNDLES if name in bundles), None)
        key = core and bundle_binary(core).resolve()
        if key and key not in seen:
            seen.add(key)
            candidates.append({"bundles": bundles, "version": version, "source": source})

    def add_package(pkg, source):
        cache = pkg.stem
        if pkg.parent.resolve() != base.resolve():  # elsewhere: another package can have the same name
            cache += "-" + hashlib.sha256(str(pkg.resolve()).encode()).hexdigest()[:8]
        add(*extract_bundles_from_unitypackage(pkg, extract_root / cache), source)

    def add_path(path, label):
        p = Path(path).expanduser()
        if p.suffix == ".unitypackage":
            add_package(p, label(p.name))
        elif p.suffix == ".bundle":
            if p.name in (found := bundles_in(p.parent)):
                # the bundle named here comes first, whichever FMOD bundles are next to it
                add({p.name: p} | {n: b for n, b in found.items() if n not in CORE_BUNDLES}, None, label(p.name))
        else:
            add(bundles_in(p), None, label("fmodstudio.bundle"))
            for sub in sorted(p.glob("*/fmodstudio.bundle"), reverse=True):
                if not sub.parent.name.startswith("."):
                    add(bundles_in(sub.parent), None, label(f"{sub.parent.name}/fmodstudio.bundle"))
            for pkg in sorted(p.glob("*.unitypackage"), reverse=True):
                add_package(pkg, label(pkg.name))

    if "GAMEPORT_FMOD_MAC_DIR" in os.environ:
        env_val = os.environ["GAMEPORT_FMOD_MAC_DIR"].strip()
        if env_val:
            add_path(env_val, lambda name: f"GAMEPORT_FMOD_MAC_DIR ({name})")
        return candidates
    if config and config.get("fmod_mac_dir"):
        add_path(config["fmod_mac_dir"], lambda name: f"local.json ({name})")
    add_path(base, lambda name: name)
    return candidates
