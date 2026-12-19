"""Convert a Windows Unity game folder (Mono, or IL2CPP) into a native Apple Silicon Mac app (runtime-swap route).

    python3 -m gameport.convert <Windows game folder> <output folder> [--config local.json] [--progress-json]
                                [--no-shader-check] [--no-boot-test] [--no-unity] [--allow-missing-packages]

Writes <output>/<Name>.app, <Name>-test-mode/, <Name>-report.json and <Name>-report.md. The input is never
modified and nothing existing is overwritten (except the reports of an earlier run that made no app). Steps:
inspect -> tools -> the packages the game needs (preflight.py) -> (IL2CPP: translate GameAssembly.dll into an arm64 GameAssembly.dylib, il2cpp.py) -> convert shaders -> graphics API -> Mac-only engine shaders (for a game with videos: made once
per Unity version by the user's Unity, video_shader.py; --no-unity skips that) -> game adapters -> assemble + sign ->
checks on this Mac (validate.py: shader check, boot test, test mode) -> report.
A game whose Mac Steam or FMOD package is missing, or that needs something with no Mac version (Wwise, anti-cheat, ...),
stops at the package check, before the slow steps: "failed" when there is something to add, else "unsupported".
--allow-missing-packages converts it without those parts.
Evidence state on success is "Boot-tested" when the boot test passed, else "Built".

--progress-json: stdout carries only JSON events, one per line (everything else goes to stderr):
  {"event": "stage", "stage": "inspect|tools|code|shaders|graphics_api|video|adapters|assemble|shader_check|
   boot_test|report", "message": "...", "progress": 0..1}       ("code": IL2CPP games only)
  {"event": "check", "name": "shaders|boot", "state": "passed|failed|unavailable|skipped", "message": "..."}
  {"event": "warning", "message": "..."}
  {"event": "done", "result": "built|unsupported|failed", "headline": "...", "message": "...",
   "app": path|null, "report_md": path|null, "report_json": path|null, "evidence": "boot-tested|built"|null,
   "attention": bool, "existing_saves": ["~/..."], "test_mode": path|null}      exactly one, always last
existing_saves lists the real game's saves this copy may load and change: empty when its test start showed that it
saves in its own folder.
Exit codes: 0 built (also when a check failed), 1 unsupported, 2 failed (also cancelled by SIGINT/SIGTERM).
"""
import argparse
import json
import os
import re
import shutil
import signal
import sys
import tempfile
import time
import traceback
from pathlib import Path

from . import bootconfig, bundle, cinematics, fmod, il2cpp, preflight, steam, validate
from .video_shader import MAC_VIDEO_SHADER, VideoShaderError, build_video_shader, cached_video_shader
from .assemble import Template, TemplateError, app_identity, assemble
from .gfxapi import GraphicsApiError, patch_graphics_api
from .inspect_game import InputError, blockers, inspect
from .report import CONVERT_ANYWAY, _join, short, write_reports
from .shader_model import Shader
from .shaders import convert_file
from .tools import (ToolError, find_fmod_mac_libraries, find_hlslcc, find_launcher, find_layouts,
                    find_steam_mac_libraries, find_unity, find_video_shader_override, load_config, local_config)
from .typetree import SerializedFile, rewrite_file, write_object

class ConversionError(Exception):
    pass


def verify_layouts(layouts, data_dir, shader_files):
    """The layouts must round-trip this game's objects byte for byte (BuildSettings + one Shader per file; of the
    AssetBundles only the first, whose serialized file is read from a temporary copy). Packed data (data.unity3d):
    globalgamemanagers, when not loose, and its smallest serialized file with shaders, both from temporary copies."""
    data = Path(data_dir)
    packed = data / bundle.PACKED_DATA
    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as tmp:
        ggm = data / "globalgamemanagers"
        if not ggm.is_file():
            ggm = bundle.extract_node(packed, "globalgamemanagers", Path(tmp) / "globalgamemanagers")
        sf = SerializedFile(ggm)
        checks = [(sf, pid, 141, "globalgamemanagers") for pid, o in sf.objects.items() if o["class_id"] == 141]
        opened = [sf]
        try:
            bundles = [rel for rel in shader_files if rel != bundle.PACKED_DATA and bundle.is_unityfs(data / rel)]
            files = [(data / rel, rel) for rel in shader_files if rel not in bundles and rel != bundle.PACKED_DATA]
            if bundles:
                files += [(p, bundles[0]) for p in bundle.extract_serialized(data / bundles[0], tmp)[:1]]
            if bundle.PACKED_DATA in shader_files:
                with bundle.Bundle(packed) as b:
                    nodes = [n for n in b.nodes if n["flags"] & bundle.NODE_SERIALIZED
                             and bundle.SHADER in bundle.object_classes(b.serialized_metadata(n))]
                    node = min(nodes, key=lambda n: n["size"])
                    files.append((b.extract_node(node["path"], Path(tmp) / "packed-node"),
                                  f"{os.path.basename(node['path'])} (in {bundle.PACKED_DATA})"))
            for path, rel in files:
                f = SerializedFile(path)
                opened.append(f)
                pid = next(p for p, o in f.objects.items() if o["class_id"] == 48)
                checks.append((f, pid, 48, rel))
            for f, pid, cid, rel in checks:
                tree = layouts.release_tree(cid)
                if write_object(f.read_object(pid, tree), tree, f.e) != bytes(f.object_bytes(pid)):
                    raise ConversionError(f"The object layouts from the Unity install don't match this game's "
                                          f"{os.path.basename(rel)}.")
        finally:
            for f in opened:
                f.data.close()  # before the temporary copies are removed
    return len(checks)


def has_mac_video_shader(path, tree):
    """True when a serialized file has the Mac video-playback shader (a byte search, confirmed by reading it)."""
    sf = SerializedFile(str(path))
    name = MAC_VIDEO_SHADER.encode()
    return any(o["class_id"] == 48 and name in sf.object_bytes(pid)
               and Shader(sf.read_object(pid, tree)).name == MAC_VIDEO_SHADER for pid, o in sf.objects.items())


def find_video_shader(version, unity, config, tree, unity_run, stage, log):
    """(file, how it was found, technical detail) for the Mac video-playback shader: a "video_shaders" entry in
    local.json, else the one this Unity version made earlier, else (unity_run) one made now by the user's Unity.
    The file is None when there is none; "how" is then the plain reason."""
    found = find_video_shader_override(version, config)
    if found:
        return found, "a video_shaders entry in converter/local.json", ""
    found = cached_video_shader(version)
    if found:
        return found, f"made earlier by Unity {version}", ""
    if not unity_run:
        return None, "Unity wasn't run to make it (--no-unity).", ""
    what = f"Making the Mac video effect with Unity {version} (once per Unity version, usually a few minutes)"
    stage("video", what, 0.64)
    try:
        found = build_video_shader(version, unity, lambda p: has_mac_video_shader(p, tree), log=log,
                            progress=lambda seconds: stage("video", f"{what}: {_so_far(seconds)}", 0.64))
    except VideoShaderError as exc:
        return None, str(exc), exc.detail
    return found, f"made now by Unity {version}", ""


def _so_far(seconds):
    minutes = int(seconds) // 60
    return "less than a minute so far" if minutes == 0 else f"{minutes} min so far"


def add_mac_video_shader(builtin_extra, source, dst, tree):
    """Copy Hidden/VideoDecodeOSX from the helper build's unity_builtin_extra into the converted one (same path ID)."""
    d = SerializedFile(source)
    target = SerializedFile(builtin_extra)
    for pid, o in d.objects.items():
        if o["class_id"] == 48 and Shader(d.read_object(pid, tree)).name == MAC_VIDEO_SHADER:
            if pid in target.objects:
                return False
            rewrite_file(target, {}, dst, additions={pid: (0, bytes(d.object_bytes(pid)))})
            return True
    raise ConversionError(f"The video shader file has no {MAC_VIDEO_SHADER}.")


def convert(input_path, output_dir, config=None, log=print, progress=None, shader_check=True, boot_test=True,
            unity_run=True, allow_missing_packages=False):
    """Convert one game, check it on this Mac and write the reports. Returns the report; errors are raised after
    being reported. progress(event) receives the --progress-json events: "stage", "check" and "warning", then
    exactly one "done". A check that cannot run or breaks never fails a built conversion. unity_run=False never
    starts the user's Unity (a game with videos then may lack the Mac video shader). A game that needs a package this
    Mac doesn't have, or one with no Mac version, is only converted with allow_missing_packages=True."""
    started = time.time()
    emit = progress or (lambda event: None)
    report = {"result": "failed", "warnings": [], "steps": []}
    run = {"stage": "inspect", "reports": None, "created": []}

    def stage(name, message, fraction):
        run["stage"] = name
        emit({"event": "stage", "stage": name, "message": message, "progress": round(fraction, 3)})

    def step(name, **info):
        report["steps"].append(dict(name=name, **info))
        log(f"[{name}] " + ", ".join(f"{k}={v}" for k, v in info.items() if short(v)))

    try:
        stage("inspect", "Looking at the game folder", 0.05)
        output_dir = Path(output_dir).resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        profile = inspect(input_path)
        report["profile"] = profile
        name, _ = app_identity(profile["company"], profile["product"])
        app, test_dir = output_dir / f"{name}.app", output_dir / f"{name}-test-mode"
        report_json, report_md = output_dir / f"{name}-report.json", output_dir / f"{name}-report.md"
        replaceable = not app.exists() and _unbuilt_report(report_json)
        for p in (app, test_dir, report_json, report_md):
            if p.exists() and not (replaceable and p not in (app, test_dir)):
                raise FileExistsError(f"{p} already exists; choose another output folder or move it away.")
        run["reports"] = (report_json, report_md)
        counted = profile["shader_files"] is not None
        step("inspect", unity=profile["unity"], backend=profile["backend"],
             shader_files=len(profile["shader_files"]) if counted else "not checked",
             videos=profile["video_clips"] if counted else "not checked", plugins=len(profile["native_plugins"]),
             **({"unreadable_bundles": profile["unreadable_bundles"]} if profile.get("unreadable_bundles") else {}))
        problems = blockers(profile)
        if problems:
            report["result"], report["blockers"] = "unsupported", problems
            return _finish(report, run, stage, emit)

        stage("tools", f"Finding Unity {profile['unity']}'s Mac player and the conversion tools", 0.10)
        config = config if config is not None else load_config()
        is_il2cpp = profile["backend"] == "il2cpp"
        module = "IL2CPP" if is_il2cpp else "Mono"
        unity = find_unity(profile["unity"], config, module)
        try:
            template = Template(unity, profile["backend"])
        except TemplateError as exc:
            raise ToolError(f"Unity {profile['unity']} is installed but its Mac Build Support ({module}) is missing "
                            f"({exc}). Add 'Mac Build Support ({module})' to Unity {profile['unity']} in Unity Hub.")
        toolchain = il2cpp.find_toolchain(unity, profile["unity"]) if is_il2cpp else None
        layouts = find_layouts(unity)
        hlslcc = find_hlslcc()
        checked = verify_layouts(layouts, profile["data_dir"], profile["shader_files"])
        gpu = validate.probe_gpu() if shader_check or boot_test else validate.not_probed()
        step("tools", unity_install=str(unity), layouts=f"from {unity}",
             layouts_checked_objects=checked, gpu=gpu["device"] or gpu["state"])

        work = output_dir / f".{name}-work"
        if work.exists():
            raise FileExistsError(f"{work} exists from an earlier failed run; remove it first.")
        work.mkdir()
        run["created"].append(work)
        stage("tools", "Checking the packages this game needs", 0.11)
        packages, steam_result, fmod_result = preflight.check_packages(
            profile, work, lambda: find_steam_mac_libraries(config), lambda: find_fmod_mac_libraries(config), template)
        needs = report["preflight"] = preflight.result(profile, packages)
        step("preflight", **{status: ", ".join(names) for status in ("ready", "missing", "unsupported")
                             if (names := [r["name"] for r in packages if r["status"] == status])},
             allow_missing_packages=allow_missing_packages)
        if not needs["ok"] and not allow_missing_packages:
            if needs["missing_packages"]:
                raise preflight.MissingPackagesError(preflight.explain_missing(needs))
            shutil.rmtree(work)
            run["created"].remove(work)
            report["result"], report["blockers"] = "unsupported", needs["unsupported_packages"]
            return _finish(report, run, stage, emit)

        frameworks = None
        if is_il2cpp:
            what = "Translating the game's code for Apple Silicon"
            stage("code", f"{what} (about a minute)", 0.12)
            built = il2cpp.build(profile["game_assembly"], toolchain, work / "il2cpp",
                                 progress=lambda done, total: stage("code", f"{what} ({done} of {total} parts)",
                                                                    0.14 + 0.26 * done / total))
            frameworks = {"GameAssembly.dylib": built["dylib"], "GameAssembly.dll": Path(profile["game_assembly"])}
            step("code", functions=built["functions"], instructions=built["instructions"],
                 unsupported_instructions=built["unsupported"], parts=built["files"],
                 lift_seconds=built["lift_seconds"], compile_seconds=built["compile_seconds"])
        data = Path(profile["data_dir"])
        replacements, added = {}, {}
        shader_tree = layouts.release_tree(48)
        totals = {"files": 0, "shaders": 0, "dropped": [], "detail": []}
        # the shader check compiles every translated Metal program; collected only when it can run
        sources = validate.MetalSources(work / "metal-sources") if shader_check and gpu["state"] == "ok" else None
        # packed data (data.unity3d): its changed serialized files are taken out one by one (work/packed), converted
        # (work/packed-converted) and put back in one pass, after the video stage
        packed = data / bundle.PACKED_DATA if profile.get("packed_data") else None
        packed_out = {}  # data.unity3d node -> its converted file
        # 'unity default resources' is replaced by the Mac player's own copy
        todo = [(rel, None) for rel in profile["shader_files"] if rel != "Resources/unity default resources"
                and not (packed and rel == bundle.PACKED_DATA)]
        todo += [(bundle.PACKED_DATA, node) for node in (profile.get("packed_shader_nodes") or {}) if packed]
        first = 0.40 if is_il2cpp else 0.15  # progress: the shaders run up to 0.60
        for i, (rel, node) in enumerate(todo):
            stage("shaders", f"Translating graphics effects ({i + 1} of {len(todo)} files)",
                  first + (0.60 - first) * i / len(todo))
            if node is None:
                src, out = data / rel, work / rel
                convert_one = bundle.convert_bundle if bundle.is_unityfs(src) else convert_file
            else:
                src, out = _take_out(packed, node, work), work / "packed-converted" / node
                convert_one = convert_file
            out.parent.mkdir(parents=True, exist_ok=True)
            result = convert_one(str(src), str(out), shader_tree, hlslcc, sink=sources)
            if node is None:
                replacements[rel] = out
            else:
                packed_out[node] = out
                src.unlink()
            totals["files"] += 1
            totals["shaders"] += sum(1 for r in result if r["result"] == "converted")
            for r in result:
                for d in r.get("dropped", []):
                    totals["dropped"].append(f"{r['shader']}: {d['stage']} {' '.join(d['keywords'])} ({d['reason']})")
                    totals["detail"].append({"shader": r["shader"], "stage": d["stage"], "reason": d["reason"]})
        step("shaders", files=totals["files"], shaders_converted=totals["shaders"],
             dropped_programs=len(totals["dropped"]), dropped=totals["dropped"])
        report["steps"][-1]["dropped_detail"] = totals["detail"]  # for the plain-language summary

        stage("graphics_api", "Switching the game's graphics to Metal", 0.62)
        if (data / "globalgamemanagers").is_file():
            old, new = patch_graphics_api(str(data / "globalgamemanagers"), str(work / "globalgamemanagers"),
                                          layouts.release_tree(141))
            replacements["globalgamemanagers"] = work / "globalgamemanagers"
        else:  # in data.unity3d
            out = work / "packed-converted" / "globalgamemanagers"
            old, new = patch_graphics_api(str(_take_out(packed, "globalgamemanagers", work)), str(out),
                                          layouts.release_tree(141))
            packed_out["globalgamemanagers"] = out
        step("graphics_api", before=old, after=new)

        boot = data / bootconfig.FILE
        if boot.is_file():
            text = boot.read_bytes().decode("utf-8", "surrogateescape")
            settings = bootconfig.graphics_jobs(text)
            turn_off, reason = bootconfig.decide(profile["unity"], settings, config.get("graphics_jobs", "auto"))
            if turn_off:
                (work / bootconfig.FILE).write_bytes(
                    bootconfig.without_graphics_jobs(text).encode("utf-8", "surrogateescape"))
                replacements[bootconfig.FILE] = work / bootconfig.FILE
            if settings:
                step("graphics_jobs", before=settings, turned_off=turn_off, reason=reason)

        stage("video", _n_videos(profile["video_clips"]), 0.64)
        if profile["video_clips"]:
            extra = "Resources/unity_builtin_extra"
            files = replacements  # where the converted engine file is: loose, or a data.unity3d node
            if packed and extra not in replacements and bundle.has_node(packed, extra):
                files = packed_out
                if extra not in packed_out:  # no shaders were converted in it: the video shader is added to a copy
                    packed_out[extra] = _take_out(packed, extra, work)
            if extra not in files:
                step("mac_video_shader_missing", reason="The game has no built-in engine file to add it to.")
            elif has_mac_video_shader(files[extra], shader_tree):
                step("mac_video_shader", source="already in the game")
            else:
                found, source, detail = find_video_shader(profile["unity"], unity, config, shader_tree, unity_run,
                                                          stage, log)
                if found:
                    with_video = work / "builtin-extra-with-video"
                    if add_mac_video_shader(str(files[extra]), str(found), str(with_video), shader_tree):
                        files[extra] = with_video
                    step("mac_video_shader", file=str(found), source=source)
                else:
                    step("mac_video_shader_missing", reason=source, detail=detail)
        launcher = find_launcher() if profile["video_clips"] else None
        if launcher:
            step("launcher", file=launcher)
        elif profile["video_clips"]:
            step("launcher_missing", reason="The launcher isn't built (run converter/helpers/build_launcher.sh once).")
        # Steam: a Mono game's Steamworks.NET DLL is patched; an IL2CPP game's Steam calls are converted by pehost
        has_steam = steam.has_steam_plugin(profile["native_plugins"])
        has_fmod = fmod.has_fmod_plugin(profile["native_plugins"])  # prepared for Mono games only
        preparing = [what for what, wanted in (("FMOD sound", has_fmod and not is_il2cpp),
                                               ("Steam support", has_steam),
                                               ("cutscene videos", profile["adapters"])) if wanted]
        if preparing == ["cutscene videos"]:
            adapter_msg = "Copying the cutscene videos so they play from anywhere"
        elif preparing:
            adapter_msg = f"Preparing {_join(preparing)}"
        else:
            adapter_msg = "No game-specific fixes needed"
        stage("adapters", adapter_msg, 0.66)
        if "teamcherry-cinematics" in profile["adapters"]:
            written = cinematics.copy_embedded_cinematics(str(data), str(work / "StreamingAssets"), layouts)
            for w in written:
                added["StreamingAssets/" + os.path.basename(w["file"])] = Path(w["file"])
            step("adapter_teamcherry_cinematics", videos=len(written))

        plugins, info_env, replaced_plugins = {}, None, set()
        if steam_result["status"] == "installed":
            replacements.update(steam_result["replacements"])
            added.update(steam_result.get("added", {}))
            plugins.update(steam_result["plugins"])
            info_env = steam_result["info_env"] or None
            replaced_plugins.update(steam_result["replaced_plugins"])
            interop = steam_result.get("interop")
            calls = {} if not interop else dict(  # IL2CPP: what pehost's call table covers
                symbols_from=steam_result["symbols_from"], translated_functions=interop["functions"],
                callbacks=interop["callbacks"], repacked_callbacks=interop["repacked_callbacks"],
                refused_functions=interop["refused"], undeclared_functions=interop["undeclared"])
            step("steam", status="installed", bundles=sorted(steam_result["plugins"]),
                 patched_structs=steam_result["patched_structs"], patched_dlls=steam_result["patched_dlls"],
                 checked_symbols=steam_result["checked_symbols"], app_id=steam_result["app_id"],
                 app_id_source=steam_result["app_id_source"], source=steam_result["source"],
                 replaced_plugins=steam_result["replaced_plugins"], **calls)
        elif steam_result["status"] in ("version_mismatch", "incompatible_arch", "no_mac_library"):
            step("steam", status=steam_result["status"],
                 required_symbols=steam_result.get("required_symbols", 0),
                 missing_symbols=steam_result.get("missing_symbols", 0),
                 sample_missing=steam_result.get("sample_missing", []),
                 source=steam_result.get("source"))
        elif steam_result["status"] == "no_interop_source":
            step("steam", status="no_interop_source", reason=steam_result["reason"],
                 required_symbols=steam_result["required_symbols"], source=steam_result["source"])
        elif steam_result["status"] == "unreadable_bindings":
            step("steam", status="unreadable_bindings", unreadable=steam_result["unreadable"],
                 errors=steam_result["errors"])

        if fmod_result["status"] == "installed":
            plugins.update(fmod_result["plugins"])
            replaced_plugins.update(fmod_result["replaced_plugins"])
        if has_fmod:
            bundles = {"bundles": sorted(fmod_result["plugins"])} if "plugins" in fmod_result else {}
            step("fmod", **bundles, **{k: v for k, v in fmod_result.items() if k != "plugins"})

        def assembling(what, done, total):
            if what == "sign":
                stage("assemble", "Signing the app", 0.76)
            elif done and done % max(1, total // 40) == 0:
                stage("assemble", f"Building the Mac app ({done:,} of {total:,} files)", 0.68 + 0.07 * done / total)

        if packed_out:
            stage("assemble", f"Repacking the game's data ({bundle.PACKED_DATA})", 0.67)
            repacked = bundle.patch_unityfs(packed, work / bundle.PACKED_DATA, packed_out)
            replacements[bundle.PACKED_DATA] = work / bundle.PACKED_DATA
            step("packed_data", replaced_nodes=sorted(packed_out), size=repacked["size"], blocks=repacked["blocks"],
                 copied_compressed_blocks=repacked["copied_blocks"])
        stage("assemble", "Building the Mac app", 0.68)
        for p in (app, test_dir):
            if p.exists():
                raise FileExistsError(f"{p} already exists; choose another output folder or move it away.")
        run["created"].append(app)
        manifest = assemble(data, template, app, replacements, added, progress=assembling, launcher=launcher,
                            plugins=plugins or None, info_env=info_env, frameworks=frameworks)
        dropped = sorted(k for k, v in manifest["files"].items() if isinstance(v, str))
        step("assemble", app=str(app), files=len(manifest["files"]), dropped=dropped)
        for p in profile["native_plugins"]:
            if p in replaced_plugins:
                continue
            if (fmod_result["status"] == "version_mismatch"
                    and Path(p).name.lower() in fmod.FMOD_CORE_PLUGIN_FILES):
                report["warnings"].append(f"FMOD version mismatch: {fmod_result['reason']} ({p} skipped).")
                continue
            if (steam_result["status"] == "version_mismatch"
                    and Path(p).name.lower() in steam.STEAM_PLUGIN_FILES):
                n_miss = steam_result["missing_symbols"]
                report["warnings"].append(
                    f"Steam library version mismatch: game needs {n_miss} symbol{'s' if n_miss != 1 else ''} "
                    f"not in the local Mac Steam library ({p} skipped)."
                )
                continue
            report["warnings"].append(f"Windows-only plug-in not included: {p}. "
                                      "Features that need it are unavailable.")
        if " " in str(app) and profile["video_clips"] and not launcher:
            report["warnings"].append("The app's location contains a space. Unity 6000.0's Mac player can't open "
                                      "built-in videos from such a path (2020.3 and 6000.3 played them in tests).")
        report.update(result="built", app=str(app), bundle_identifier=manifest["bundle_identifier"],
                      manifest=manifest["files"], build_seconds=round(time.time() - started, 1))

        # Checks on this Mac. A cancel still removes the app, the test-mode folder and the work folder.
        test_dir.mkdir()
        run["created"].append(test_dir)
        checks = report["validation"] = validate.validate(app, test_dir, name, profile["company"], profile["product"],
                                                          gpu, sources, stage, shader_check, boot_test,
                                                          profile["backend"])
        for check, key in (("shaders", "shader_check"), ("boot", "boot_test")):
            emit({"event": "check", "name": check, "state": checks[key]["state"], "message": checks[key]["message"]})
            step(key, state=checks[key]["state"], message=checks[key]["message"])
        run["created"] = []
        shutil.rmtree(work, ignore_errors=True)
        report["seconds"] = round(time.time() - started, 1)
        return _finish(report, run, stage, emit)
    except (Exception, KeyboardInterrupt) as exc:
        _fail(exc, report, run, emit)
        raise


def _take_out(packed, node, work):
    """Copy one serialized file out of data.unity3d into work/packed (only its blocks are decompressed)."""
    dst = work / "packed" / node
    dst.parent.mkdir(parents=True, exist_ok=True)
    return Path(bundle.extract_node(packed, node, dst))


def _n_videos(n):
    return f"Preparing the game's {n} video{'s' if n != 1 else ''} for the Mac" if n else "No videos to prepare"


def _unbuilt_report(report_json):
    """True when report_json is from an earlier run that made no app (unsupported or failed); it may be replaced."""
    try:
        return json.loads(Path(report_json).read_text()).get("result") in ("unsupported", "failed")
    except (OSError, ValueError, AttributeError):
        return False


def _finish(report, run, stage, emit):
    stage("report", "Writing the report", 1.0)
    report_json, report_md = run["reports"]
    summary = write_reports(report, report_json, report_md)
    built = report["result"] == "built"
    if built:
        for w in summary["whats_missing"]:
            emit({"event": "warning", "message": w})
    run["done"] = True
    checks = report.get("validation") or {}
    emit(dict(_done(report["result"], summary["headline"], "" if built else " ".join(summary["whats_missing"]),
                    report["app"] if built else None, str(report_md), str(report_json)),
              evidence=summary.get("evidence"), attention=summary.get("attention", False),
              existing_saves=_at_risk(checks.get("saves") or {}) if built else [],
              test_mode=checks.get("test_mode", {}).get("command") if built else None))
    return report


def _at_risk(saves):
    """The existing saves this copy may load and change (none when its test start showed it saves elsewhere)."""
    return saves.get("at_risk", saves.get("existing", []))


def _done(result, headline, message, app=None, report_md=None, report_json=None):
    """The done event; evidence, attention, existing_saves and test_mode are filled in for a built app."""
    return {"event": "done", "result": result, "headline": headline, "message": message, "app": app,
            "report_md": report_md, "report_json": report_json, "evidence": None, "attention": False,
            "existing_saves": [], "test_mode": None}


def explain(exc):
    """(kind, headline, message) in plain words for an error that stopped a conversion."""
    if isinstance(exc, KeyboardInterrupt):
        return "cancelled", "Conversion cancelled.", "The conversion was stopped before it finished."
    if isinstance(exc, FileExistsError):
        msg = str(exc) if "exist" in str(exc) else f"{exc} already exists; choose another output folder or move it."
        return "exists", "Conversion failed: the output folder already has files with this game's name.", msg
    for classes, kind in (((InputError,), "input"), ((preflight.MissingPackagesError,), "packages"),
                          ((ToolError,), "tool"),
                          ((ConversionError, GraphicsApiError, il2cpp.BuildError), "conversion")):
        if isinstance(exc, classes):
            return kind, "Conversion failed: " + _first_sentence(str(exc)), str(exc)
    if isinstance(exc, OSError):
        return "files", f"Conversion failed: {_first_sentence(exc.strerror or str(exc))}", str(exc)
    detail = f"{type(exc).__name__}: {exc}"
    detail = detail if len(detail) <= 200 else detail[:197] + "..."
    return ("unexpected", "Conversion failed: something unexpected went wrong.",
            f"Something unexpected went wrong: {detail}")


def _first_sentence(text):
    s = re.split(r"\.\s", text)[0].strip()
    return s if s.endswith((".", "!", "?")) else s + "."


def _fail(exc, report, run, emit):
    """Remove what this run created, write a failed report when there is a place for one, send the done event."""
    if run.get("done"):
        return
    for p in reversed(run["created"]):
        shutil.rmtree(p, ignore_errors=True)
    kind, headline, message = explain(exc)
    report["result"] = "failed"
    report["error"] = {"kind": kind, "type": type(exc).__name__, "stage": run["stage"], "headline": headline,
                       "message": message, "detail": str(exc)}
    if getattr(exc, "detail", ""):  # e.g. the compiler's output when translating an IL2CPP game's code failed
        report["error"]["tool_output"] = exc.detail
    if kind in ("conversion", "unexpected"):
        report["error"]["traceback"] = "".join(traceback.format_exception(exc))
    paths = (None, None)
    if run["reports"] and kind not in ("exists", "cancelled"):
        try:
            write_reports(report, *run["reports"])
            paths = tuple(str(p) for p in run["reports"])
        except Exception:
            pass
    run["done"] = True
    emit(_done("failed", headline, message, None, paths[1], paths[0]))


def _cancel(signum, frame):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a second SIGTERM must not interrupt the clean-up
    raise KeyboardInterrupt


def main():
    ap = argparse.ArgumentParser(description="Convert a Windows Unity game to a native Apple Silicon Mac app.")
    ap.add_argument("input")
    ap.add_argument("output")
    ap.add_argument("--config")
    ap.add_argument("--progress-json", action="store_true",
                    help="print only JSON events on stdout, one per line; everything else goes to stderr")
    ap.add_argument("--no-shader-check", action="store_true",
                    help="don't compile the translated graphics effects on this Mac")
    ap.add_argument("--no-boot-test", action="store_true", help="don't test-start the converted game")
    ap.add_argument("--no-unity", action="store_true",
                    help="never start Unity (for a game with videos it otherwise makes the Mac video effect once)")
    ap.add_argument("--allow-missing-packages", action="store_true",
                    help="convert even when a package the game needs is missing or has no Mac version, without it")
    as_json = "--progress-json" in sys.argv[1:]
    emit, log = None, print
    if as_json:
        sys.stdout.flush()
        events = os.fdopen(os.dup(1), "w", buffering=1)
        os.dup2(2, 1)  # stray prints and child processes write to stderr; stdout carries events only

        def emit(event):
            events.write(json.dumps(event) + "\n")
            events.flush()

        def log(line):
            print(line, file=sys.stderr)

    def failed_early(headline, message):
        if emit:
            emit(_done("failed", headline, message))
        return 2

    try:
        args = ap.parse_args()
    except SystemExit as exc:
        if exc.code:
            return failed_early("Conversion failed: the converter was started with wrong arguments.",
                                "Usage: python3 -m gameport.convert <Windows game folder> <output folder> "
                                "[--config FILE] [--progress-json] [--no-shader-check] [--no-boot-test] [--no-unity] "
                                "[--allow-missing-packages]")
        raise
    signal.signal(signal.SIGTERM, _cancel)
    try:
        config = load_config(args.config)
    except (OSError, ValueError) as exc:
        message = f"The settings file {args.config or local_config()} could not be read: {exc}"
        print(f"Cannot convert: {message}", file=sys.stderr)
        return failed_early("Conversion failed: the settings file could not be read.", message)
    try:
        report = convert(args.input, args.output, config, log=log, progress=emit,
                         shader_check=not args.no_shader_check, boot_test=not args.no_boot_test,
                         unity_run=not args.no_unity, allow_missing_packages=args.allow_missing_packages)
    except (Exception, KeyboardInterrupt) as exc:  # already reported by convert()
        kind, _headline, message = explain(exc)
        print(f"Cannot convert: {message}", file=sys.stderr)
        if kind == "unexpected":
            traceback.print_exc(file=sys.stderr)
        return 2
    if report.get("app"):
        print(f"{report['result']}: {report['app']}")
    for w in report["warnings"]:
        print(f"warning: {w}")
    for b in report.get("blockers", []):
        print(f"unsupported: {b}")
    if report["result"] == "unsupported" and (report.get("preflight") or {}).get("can_override"):
        print(CONVERT_ANYWAY)
    return 0 if report["result"] == "built" else 1


if __name__ == "__main__":
    sys.exit(main())
