"""Assemble a Mac .app from the Unity install's arm64 player template (Mono or IL2CPP) plus the Windows game data.

Every player/runtime file comes from the user's Unity install; every game file comes from the Windows *_Data
folder unchanged, except files passed in `replacements` (converted shaders, graphics-API patch) and
ScriptingAssemblies.json (entries for dropped Windows-only engine modules removed). Native Windows plug-ins
are not copied. Game files are copied with APFS clones where possible (`cp -c`), so big games cost little disk.
An IL2CPP game also gets `frameworks`: the translated GameAssembly.dylib and the Windows GameAssembly.dll it runs.
"""
import hashlib
import json
import os
import plistlib
import shutil
import subprocess
from pathlib import Path


LAUNCHER_NAME = "gameport-launcher"
PLAYER_KEY = "GamePorterPlayerExecutable"  # Info.plist: the Unity player the launcher starts


class TemplateError(Exception):
    pass


class Template:
    """Paths inside one Unity install (layouts differ between 6000.3, 6000.0 and 2020.3), for the game's scripting
    backend: "mono", or "il2cpp" (Unity's Mac IL2CPP player; the game's code comes as GameAssembly.dylib)."""

    def __init__(self, unity_contents, backend="mono"):
        self.unity = Path(unity_contents)
        self.backend = backend
        self.mac_support = self.unity / "PlaybackEngines/MacStandaloneSupport"
        variations = self.mac_support / "Variations"
        if backend == "il2cpp":
            self.player = self._first("arm64 IL2CPP player template",
                                      variations / "macos_arm64_player_nondevelopment_il2cpp/UnityPlayer.app",
                                      variations / "macos_arm64_nondevelopment_il2cpp/UnityPlayer.app")
            self.engine_managed = variations / "il2cpp/Managed"
            self.bcl = None  # the class library is compiled into GameAssembly
        else:
            self.player = self._first("arm64 Mono player template",
                                      variations / "macos_arm64_player_nondevelopment_mono/UnityPlayer.app",
                                      variations / "macos_arm64_nondevelopment_mono/UnityPlayer.app")
            self.engine_managed = variations / "mono/Managed"
            self.bcl = self._first("Mono class libraries",
                                   self.unity / "Resources/Scripting/MonoBleedingEdge/lib/mono/unityjit-macos",
                                   self.unity / "MonoBleedingEdge/lib/mono/unityjit-macos",
                                   self.unity / "MonoBleedingEdge/lib/mono/unityjit")
        self.entry = self.mac_support / "Source/Player/MacPlayer/MacPlayerEntryPoint"
        info = plistlib.loads((self.unity / "Info.plist").read_bytes())
        self.version, self.build = info["CFBundleVersion"], info["UnityBuildNumber"]

    @staticmethod
    def _first(what, *candidates):
        for c in candidates:
            if c.is_dir():
                return c
        raise TemplateError(f"{what} not found in this Unity install")

    def player_source(self, name):
        """Mac runtime replacement for a Windows Managed DLL, or None if it is game code."""
        for folder in (self.engine_managed, self.bcl, self.bcl and self.bcl / "Facades"):
            if folder and (folder / name).is_file():
                return folder / name
        return None


def is_engine_module(name):
    """UnityEngine.dll and UnityEngine.<X>Module.dll ship with the player; UnityEngine.UI.dll and other
    package assemblies are compiled with the game and must be kept."""
    return name == "UnityEngine.dll" or (name.startswith("UnityEngine.") and name.endswith("Module.dll"))


def il2cpp_scripting_assemblies(doc, template):
    """An IL2CPP game's ScriptingAssemblies.json, as {"names", "types"}, minus the engine modules the Mac player
    lacks (e.g. UnityEngine.AMDModule.dll). The player looks classes up in these assemblies; the Mono rule (keep the
    ones with a Managed DLL) would drop them all, since an IL2CPP game's code is in GameAssembly.dll."""
    mac = {p.name for p in template.engine_managed.glob("*.dll")}
    keep = [i for i, n in enumerate(doc["names"]) if n in mac or not is_engine_module(n)]
    return [doc["names"][i] for i in keep], [doc["types"][i] for i in keep]


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def clone_copy(src, dst):
    """APFS clone when possible (instant, shares blocks), plain copy otherwise."""
    if subprocess.run(["/bin/cp", "-c", str(src), str(dst)], capture_output=True).returncode != 0:
        shutil.copy2(src, dst)


def app_identity(company, product):
    """Space-free .app name (embedded videos fail to open from a path with spaces) and a bundle identifier
    distinct from the real game, so preferences and saves never mix with it."""
    name = "".join(c for c in product if c.isalnum() or c in "-_.") or "Game"
    ident = "local.gameporting." + ".".join(_ident_part(part) for part in (company, product))
    return name, ident


def _ident_part(part):
    """One bundle-identifier component: ASCII letters and digits only, as Apple requires. str.isalnum() is also true
    for e.g. Japanese, and a non-ASCII identifier breaks Metal's shader compiler at run time (its module cache path
    under /var/folders comes out garbled: "could not build module 'monolithic_metal'", then a crash). A name with
    other characters keeps its ASCII letters and gets a short stable hash of the whole name, so it stays distinct."""
    ascii_part = "".join(c for c in part.lower() if c.isascii() and c.isalnum())
    if ascii_part and ascii_part == "".join(c for c in part.lower() if c.isalnum()):
        return ascii_part
    if not part.strip():
        return "x"
    return (ascii_part or "x") + hashlib.sha1(part.encode("utf-8")).hexdigest()[:8]


def install_launcher(app, launcher):
    """Make `launcher` (helpers/launcher.c) the app's main executable. It starts the Unity player, the old main
    executable, itself: through a link with a plain path when the app's path has a space or another special
    character, where Unity 6000.0's Mac player can't open built-in videos. Sign the app afterwards."""
    contents = Path(app) / "Contents"
    info = plistlib.loads((contents / "Info.plist").read_bytes())
    if info["CFBundleExecutable"] == LAUNCHER_NAME:
        raise ValueError(f"{app} already starts with the launcher")
    shutil.copy2(launcher, contents / "MacOS" / LAUNCHER_NAME)
    info[PLAYER_KEY], info["CFBundleExecutable"] = info["CFBundleExecutable"], LAUNCHER_NAME
    (contents / "Info.plist").write_bytes(plistlib.dumps(info))


def sign(app):
    """Ad hoc signature. `cp -c` also copies the game files' extended attributes: a download's quarantine flag, and
    Finder info (e.g. a color tag) that codesign rejects ("resource fork, Finder information, or similar detritus
    not allowed")."""
    subprocess.run(["xattr", "-cr", str(app)], check=True, capture_output=True)
    subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(app)], check=True, capture_output=True)


def assemble(win_data, template, app, replacements=None, added=None, progress=None, launcher=None,
             plugins=None, info_env=None, frameworks=None):
    """Build `app` (must not exist). replacements/added map Data-relative paths to files. launcher: the launcher
    binary to start the app with (install_launcher), or None. plugins: optional dict mapping PlugIns-relative
    names (e.g. "steam_api64.bundle") to source files or bundle directories to install in Contents/PlugIns/; a
    symlink to the name of another entry is installed as that link, so both names load one library (fmod.py).
    info_env: optional dict of environment variables to merge into Info.plist's LSEnvironment.
    frameworks: optional dict of file names to files for Contents/Frameworks/ (an IL2CPP game's GameAssembly.dylib
    and GameAssembly.dll).
    Returns the manifest.
    progress(what, done, total) is called before each file ("copy", files done so far) and before signing ("sign")."""
    progress = progress or (lambda what, done, total: None)
    win_data, app = Path(win_data), Path(app)
    replacements = {k: Path(v) for k, v in (replacements or {}).items()}
    added = {k: Path(v) for k, v in (added or {}).items()}
    plugins = {k: Path(v) for k, v in (plugins or {}).items()}
    if app.exists():
        raise FileExistsError(app)
    company, product = (win_data / "app.info").read_text().splitlines()[:2]
    _name, identifier = app_identity(company, product)
    shutil.copytree(template.player, app, symlinks=True)
    contents = app / "Contents"
    (contents / "MacOS/UnityPlayer").rename(contents / "MacOS" / product)
    if template.backend == "mono":  # Mono's configuration; a Mac IL2CPP build has none
        shutil.copytree(template.mac_support / "MonoBleedingEdge/etc", contents / "MonoBleedingEdge/etc")
    shutil.copytree(template.entry / "Resources/MainMenu.nib", contents / "Resources/MainMenu.nib")
    shutil.copy2(template.entry / "Resources/PlayerIcon.icns", contents / "Resources/PlayerIcon.icns")
    info = plistlib.loads((template.entry / "Info.plist").read_bytes())
    info.update({
        "CFBundleExecutable": product,
        "CFBundleGetInfoString": f"Unity Player version {template.version} ({template.build}).",
        "CFBundleIdentifier": identifier,
        "LSApplicationCategoryType": "public.app-category.games",
        "CFBundleName": product,
        "CFBundleShortVersionString": "0.1.0",
        "CFBundleVersion": "0",
        "UnityBuildNumber": template.build,
    })
    if info_env:
        env = dict(info.get("LSEnvironment") or {})
        env.update({str(k): str(v) for k, v in info_env.items()})
        info["LSEnvironment"] = env
    (contents / "Info.plist").write_bytes(plistlib.dumps(info))
    if launcher:
        install_launcher(app, launcher)

    data = contents / "Resources/Data"
    files = {}
    sources = [p for p in sorted(win_data.rglob("*")) if p.is_file()]
    total = len(sources) + len(added)
    for done, src in enumerate(sources):
        progress("copy", done, total)
        rel = src.relative_to(win_data)
        key = rel.as_posix()
        if rel.parts[0] == "Plugins" and rel.suffix.lower() == ".dll":
            files[key] = "dropped: native Windows plug-in"
            continue
        target = data / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        origin = "windows"
        if rel.parts[0] == "Managed":
            replacement = template.player_source(rel.name)
            if replacement is not None:
                src, origin = replacement, "unity-install " + str(replacement.relative_to(template.unity))
            elif is_engine_module(rel.name):
                files[key] = "dropped: Windows-only engine module, absent from the Mac player"
                continue
            elif key in replacements:
                src, origin = replacements[key], "converted"
        elif key == "Resources/unity default resources":
            src = template.player / "Contents/Resources/Data/Resources/unity default resources"
            if not src.is_file() and (template.player / "Contents/Resources/unity default resources").is_file():
                files[key] = "dropped: Windows copy; the template's Contents/Resources copy is used (2020.3 layout)"
                continue
            origin = "unity-install player template"
        elif key in replacements:
            src, origin = replacements[key], "converted"
        if target.exists():  # the template already ships 'unity default resources'
            target.unlink()
        clone_copy(src, target)
        if rel.name == "ScriptingAssemblies.json":
            doc = json.loads(target.read_text())
            if template.backend == "il2cpp":
                names, types = il2cpp_scripting_assemblies(doc, template)
            else:
                present = {p.name for p in win_data.joinpath("Managed").glob("*.dll")
                           if template.player_source(p.name) or not is_engine_module(p.name)}
                keep = [i for i, n in enumerate(doc["names"]) if n in present]
                names, types = [doc["names"][i] for i in keep], [doc["types"][i] for i in keep]
            dropped = [n for n in doc["names"] if n not in names]
            if dropped:
                target.unlink()
                target.write_text(json.dumps({"names": names, "types": types}, separators=(",", ":")))
                origin += f" (removed entries: {', '.join(dropped)})"
        files[key] = {"origin": origin, "sha256": sha(target)}
    for done, (key, src) in enumerate(sorted(added.items()), len(sources)):
        progress("copy", done, total)
        target = data / key
        if target.exists():
            raise FileExistsError(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        clone_copy(src, target)
        files[key] = {"origin": "added", "sha256": sha(target)}
    if plugins:
        plugins_dir = contents / "PlugIns"
        plugins_dir.mkdir(exist_ok=True)
        for name, src in sorted(plugins.items()):
            dst = plugins_dir / name
            if dst.exists():
                raise FileExistsError(dst)
            if src.is_symlink() and os.readlink(src) in plugins:
                dst.symlink_to(os.readlink(src))
            elif src.is_dir():
                shutil.copytree(src, dst, symlinks=True)
            else:
                clone_copy(src, dst)
    for name, src in sorted((frameworks or {}).items()):
        dst = contents / "Frameworks" / name
        if dst.exists():
            raise FileExistsError(dst)
        dst.parent.mkdir(exist_ok=True)
        clone_copy(src, dst)
    progress("sign", total, total)
    sign(app)
    manifest = {"app": str(app), "bundle_identifier": identifier, "template": str(template.player),
                "unity": template.version, "launcher": bool(launcher), "files": files}
    if frameworks:
        manifest["frameworks"] = {name: sha(contents / "Frameworks" / name) for name in sorted(frameworks)}
    if plugins:
        manifest["plugins"] = sorted(plugins)
    return manifest
