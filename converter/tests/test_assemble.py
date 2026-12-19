"""assemble(): the .app built from a Unity player template plus the Windows game data.

    python3 -m unittest tests.test_assemble

Uses a fake Unity install; /usr/bin/true stands in for the player executable, so codesign has a real binary.
"""
import plistlib
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from gameport.assemble import LAUNCHER_NAME, PLAYER_KEY, Template, app_identity, assemble

# 32 bytes of Finder info, as Finder writes for a file with a color tag
FINDER_INFO = "00000000000000000C00000000000000" "00000000000000000000000000000000"


def fake_unity(root):
    """The parts of a Unity install (6000.3 layout) that Template and assemble() read."""
    unity = root / "Unity.app/Contents"
    mss = unity / "PlaybackEngines/MacStandaloneSupport"
    player = mss / "Variations/macos_arm64_player_nondevelopment_mono/UnityPlayer.app/Contents"
    (player / "MacOS").mkdir(parents=True)
    shutil.copy("/usr/bin/true", player / "MacOS/UnityPlayer")
    (player / "Resources/Data/Resources").mkdir(parents=True)
    (player / "Resources/Data/Resources/unity default resources").write_bytes(b"mac copy")
    (mss / "Variations/mono/Managed").mkdir(parents=True)
    (mss / "MonoBleedingEdge/etc/mono").mkdir(parents=True)
    (mss / "MonoBleedingEdge/etc/mono/config").write_text("<configuration/>")
    (unity / "Resources/Scripting/MonoBleedingEdge/lib/mono/unityjit-macos").mkdir(parents=True)
    entry = mss / "Source/Player/MacPlayer/MacPlayerEntryPoint"
    (entry / "Resources/MainMenu.nib").mkdir(parents=True)
    (entry / "Resources/PlayerIcon.icns").write_bytes(b"icns")
    (entry / "Info.plist").write_bytes(plistlib.dumps({"CFBundlePackageType": "APPL"}))
    (unity / "Info.plist").write_bytes(plistlib.dumps({"CFBundleVersion": "6000.3.24f1",
                                                        "UnityBuildNumber": "4e7b9b5b6244"}))
    return unity


def downloaded_game(root, color_tag):
    """A Windows *_Data folder whose files came out of a browser download; color_tag: level0 has a Finder color tag."""
    data = root / "Game_Data"
    data.mkdir()
    (data / "app.info").write_text("Company\nGame")
    (data / "level0").write_bytes(b"scene")
    for f in (data / "app.info", data / "level0"):
        subprocess.run(["xattr", "-w", "com.apple.quarantine", "0081;00000000;Safari;", str(f)], check=True)
    if color_tag:
        subprocess.run(["xattr", "-wx", "com.apple.FinderInfo", FINDER_INFO, str(data / "level0")], check=True)
    return data


def xattrs(path):
    return set(subprocess.run(["xattr", str(path)], capture_output=True, text=True, check=True).stdout.split())


class AssembleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.template = Template(fake_unity(self.root))
        self.app = self.root / "out/Game.app"
        self.app.parent.mkdir()

    def test_a_game_file_with_finder_info_still_gets_signed(self):
        assemble(downloaded_game(self.root, color_tag=True), self.template, self.app)
        verify = subprocess.run(["codesign", "--verify", "--deep", "--strict", str(self.app)],
                                capture_output=True, text=True)
        self.assertEqual(verify.returncode, 0, verify.stderr)

    def test_the_app_keeps_no_download_quarantine(self):
        assemble(downloaded_game(self.root, color_tag=False), self.template, self.app)
        flagged = [p for p in self.app.rglob("*") if "com.apple.quarantine" in xattrs(p)]
        self.assertEqual(flagged, [])


    def test_launcher_becomes_the_main_executable(self):
        launcher = self.root / "fake-launcher"
        shutil.copy("/usr/bin/true", launcher)
        manifest = assemble(downloaded_game(self.root, color_tag=False), self.template, self.app, launcher=launcher)
        info = plistlib.loads((self.app / "Contents/Info.plist").read_bytes())
        self.assertEqual((info["CFBundleExecutable"], info[PLAYER_KEY]), (LAUNCHER_NAME, "Game"))
        self.assertTrue((self.app / "Contents/MacOS" / LAUNCHER_NAME).is_file())
        self.assertTrue((self.app / "Contents/MacOS/Game").is_file())
        self.assertTrue(manifest["launcher"])
        verify = subprocess.run(["codesign", "--verify", "--deep", "--strict", str(self.app)],
                                capture_output=True, text=True)
        self.assertEqual(verify.returncode, 0, verify.stderr)


class IdentityTests(unittest.TestCase):
    def test_bundle_identifiers_are_ascii(self):
        import re
        for company, product in [("Bielograf", "クロネのとなり"), ("Studio", "Ünïcødé Game"), ("株式会社", "Game 2")]:
            with self.subTest(product=product):
                ident = app_identity(company, product)[1]
                self.assertRegex(ident, r"^[A-Za-z0-9.-]+$")  # what Apple allows; Metal breaks otherwise
                self.assertEqual(ident, app_identity(company, product)[1])  # stable: saves stay where they are

    def test_ascii_names_keep_their_old_identifier(self):
        self.assertEqual(app_identity("Team Cherry", "Hollow Knight")[1], "local.gameporting.teamcherry.hollowknight")

    def test_different_non_ascii_names_stay_distinct(self):
        self.assertNotEqual(app_identity("A", "クロネのとなり")[1], app_identity("A", "シロネのとなり")[1])


if __name__ == "__main__":
    unittest.main()
