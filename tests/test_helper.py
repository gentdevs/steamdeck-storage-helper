"""Tests run against a fake home folder and a fake SD card in a temp folder.

    python3 -m unittest discover -s tests -v
"""
import filecmp
import importlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="dsh-test-"))
HOME = TMP / "home"
SD = TMP / "sd"
os.environ.update(DSH_HOME=str(HOME), DSH_SD=str(SD), DSH_DATA_DIR=str(TMP / "data"),
                  DSH_FLATPAK=str(TMP / "flatpak"))
sys.path.insert(0, str(ROOT))
dsh = importlib.import_module("deck_storage_helper")

SHORTCUT_ID = 3000000001  # non-Steam shortcut ids have the high bit set


def bvdf_shortcuts(entries):
    out = b"\x00shortcuts\x00"
    for i, (appid, name) in enumerate(entries):
        out += b"\x00" + str(i).encode() + b"\x00"
        out += b"\x02appid\x00" + struct.pack("<i", appid - 2 ** 32 if appid >= 2 ** 31 else appid)
        out += b"\x01AppName\x00" + name.encode() + b"\x00"
        out += b"\x01Exe\x00\"/bin/true\"\x00"
        out += b"\x08"
    return out + b"\x08\x08"


def write(path, data=b"x", mode=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mode is not None:
        os.chmod(path, mode)


def force_rmtree(path):
    for root, dirs, files in os.walk(path):
        for d in dirs:
            try:
                os.chmod(os.path.join(root, d), 0o700, follow_symlinks=False)
            except (OSError, NotImplementedError):
                pass
    shutil.rmtree(path, ignore_errors=True)


def build_fake_deck():
    if TMP.exists():
        for p in (HOME, SD, TMP / "data", TMP / "flatpak"):
            force_rmtree(p)
    SD.mkdir(parents=True)
    steam = HOME / ".local/share/Steam"
    sa = steam / "steamapps"
    write(sa / "libraryfolders.vdf", ('"libraryfolders"\n{\n "0"\n {\n  "path" "%s"\n }\n}\n' % steam).encode())
    write(sa / "appmanifest_123.acf", b'"AppState"\n{\n "appid" "123"\n "name" "Fake Game"\n "installdir" "FakeGame"\n}\n')
    write(sa / "common/FakeGame/game.bin", os.urandom(4096))
    write(sa / "common/OldGame/save.dat", os.urandom(2 * 1024 * 1024))  # orphan folder
    write(sa / "compatdata/123/pfx/drive_c/save.sav", os.urandom(200_000))
    write(sa / "compatdata/0/pfx/junk.bin", os.urandom(300_000))
    pfx = sa / ("compatdata/%d" % SHORTCUT_ID)
    write(pfx / "pfx/drive_c/Program Files/Launcher/launcher.exe", os.urandom(3 * 1024 * 1024))
    write(pfx / "pfx/drive_c/users/steamuser/AppData/data.db", os.urandom(500_000))
    write(pfx / "pfx/readonly/locked.txt", b"locked", mode=0o444)
    os.chmod(pfx / "pfx/readonly", 0o555)
    (pfx / "pfx/dosdevices").mkdir(parents=True)
    os.symlink("../drive_c", pfx / "pfx/dosdevices/c:")
    os.symlink("/", pfx / "pfx/dosdevices/z:")
    write(pfx / "version", b"9.0-1\n")
    write(sa / "shadercache/123/fozpipelinesv6/cache.foz", os.urandom(1_500_000))
    write(steam / "userdata/111/config/shortcuts.vdf", bvdf_shortcuts([(SHORTCUT_ID, "Fake Launcher")]))
    write(steam / "config/config.vdf", b'"InstallConfigStore"\n{\n "Software"\n {\n  "Valve"\n  {\n   "Steam"\n   {\n'
          b'    "CompatToolMapping"\n    {\n     "123"\n     {\n      "name" "GE-InUse"\n     }\n    }\n   }\n  }\n }\n}\n')
    for tool in ("GE-InUse", "GE-Unused"):
        write(steam / "compatibilitytools.d" / tool / "compatibilitytool.vdf",
              ('"compatibilitytools"\n{\n "compat_tools"\n {\n  "%s"\n  {\n   "display_name" "%s"\n  }\n }\n}\n'
               % (tool, tool)).encode())
        write(steam / "compatibilitytools.d" / tool / "files/lib.so", os.urandom(1_200_000))
    write(HOME / "Downloads/big-video.mkv", os.urandom(52 * 1024 * 1024))
    write(HOME / "Applications/Tool.AppImage", os.urandom(21 * 1024 * 1024), mode=0o755)
    write(HOME / ".cache/appA/blob", os.urandom(4 * 1024 * 1024))
    write(HOME / ".cache/appB/blob", os.urandom(4 * 1024 * 1024))
    write(HOME / ".cache/busy/blob", os.urandom(2 * 1024 * 1024))
    write(HOME / ".var/app/org.gone.App/config/settings.ini", os.urandom(2 * 1024 * 1024))
    write(HOME / ".var/app/org.kept.App/config/settings.ini", os.urandom(2 * 1024 * 1024))
    fp = TMP / "flatpak"
    app = fp / "app/org.kept.App/x86_64/stable/active"
    write(app / "metadata", b"[Application]\nname=org.kept.App\nruntime=org.base.Platform/x86_64/1.0\n")
    write(app / "export/share/applications/org.kept.App.desktop", b"[Desktop Entry]\nName=Kept App\n")
    write(app / "files/bin/app", os.urandom(1_100_000))
    os.symlink("x86_64/stable", fp / "app/org.kept.App/current")
    for rid, br in (("org.base.Platform", "1.0"), ("org.base.Platform.GL.default", "1.0"), ("org.old.Platform", "0.9")):
        rt = fp / "runtime" / rid / "x86_64" / br / "active"
        meta = "[Runtime]\nname=%s\n" % rid
        if rid == "org.base.Platform":
            meta += "\n[Extension org.base.Platform.GL]\nversions=1.0\nsubdirectories=true\n"
        write(rt / "metadata", meta.encode())
        write(rt / "files/lib.so", os.urandom(1_200_000))


def snapshot(path):
    """Copy a tree aside so we can compare after a round trip."""
    dst = TMP / ("snap-" + os.path.basename(path))
    force_rmtree(dst)
    if os.path.isdir(path):
        shutil.copytree(path, dst, symlinks=True)
    else:
        shutil.copy2(path, dst)
    return dst


def trees_equal(a, b):
    """Compare two trees without following links: same names, types, link targets, bytes and modes."""
    def listing(root):
        out = {}
        for r, dirs, files in os.walk(root, followlinks=False):
            for n in dirs + files:
                p = os.path.join(r, n)
                st = os.lstat(p)
                rel = os.path.relpath(p, root)
                if os.path.islink(p):
                    out[rel] = ("link", os.readlink(p))
                elif os.path.isdir(p):
                    out[rel] = ("dir", st.st_mode)
                else:
                    with open(p, "rb") as f:
                        out[rel] = ("file", st.st_mode, f.read())
        return out
    return listing(a) == listing(b)


def new_job():
    return {"running": True, "done": 0, "total": 0, "detail": "", "phase": ""}


class HelperTests(unittest.TestCase):
    def setUp(self):
        build_fake_deck()

    @classmethod
    def tearDownClass(cls):
        force_rmtree(TMP)

    def scan(self):
        sc = dsh.Scanner()
        res = sc.run()
        return sc, {it["label"]: it for it in res["items"]}, res

    def entry_for(self, sc, label_part):
        for iid, e in sc.actions.items():
            if label_part in e["label"]:
                return e
        self.fail("no actionable item matching %r" % label_part)

    def test_scan_labels_and_safety(self):
        sc, items, res = self.scan()
        self.assertEqual(items["Proton prefix: Fake Game"]["safety"], "keep")
        self.assertEqual(items["Proton prefix: Fake Launcher (non-Steam shortcut)"]["actions"], ["move"])
        self.assertEqual(items["Broken leftover Proton prefix (ID 0)"]["safety"], "safe")
        self.assertEqual(items["Shader cache: Fake Game"]["actions"], ["delete"])
        self.assertEqual(items["Custom Proton: GE-InUse (in use)"]["safety"], "keep")
        self.assertEqual(items["Custom Proton: GE-Unused (not used)"]["actions"], ["delete"])
        self.assertEqual(items["Leftover game folder: OldGame"]["safety"], "review")
        self.assertEqual(items["Game: Fake Game"]["safety"], "steam")
        self.assertEqual(items["big-video.mkv"]["actions"], ["move"])
        self.assertEqual(items["App: Tool"]["actions"], ["move"])
        self.assertIn("Leftover data from an uninstalled app (org.gone.App)", items)
        self.assertEqual(items["Kept App - settings and data"]["safety"], "keep")
        self.assertIn("Kept App", items)
        self.assertEqual(items["Runtime: org.base.Platform 1.0"]["safety"], "keep")
        self.assertEqual(items["Runtime: org.base.Platform.GL.default 1.0"]["safety"], "keep")
        self.assertEqual(items["Runtime: org.old.Platform 0.9 (looks unused)"]["safety"], "review")
        self.assertEqual(res["flatpak"]["unused"], ["org.old.Platform 0.9"])
        self.assertEqual(res["targets"][0]["path"], str(SD))
        # Nothing outside the fake home is ever offered an action.
        for e in sc.actions.values():
            self.assertTrue(dsh.is_within(e["path"], HOME), e["path"])

    def test_move_prefix_and_back(self):
        sc, _, res = self.scan()
        e = self.entry_for(sc, "Fake Launcher")
        src = e["path"]
        snap = snapshot(src)
        msg = dsh.do_move(e, res["targets"][0], new_job())
        self.assertIn("Moved", msg)
        self.assertTrue(os.path.islink(src))
        dst = os.readlink(src)
        self.assertTrue(dsh.is_within(dst, SD))
        self.assertTrue(trees_equal(snap, dst))
        self.assertEqual(os.readlink(os.path.join(dst, "pfx/dosdevices/c:")), "../drive_c")
        self.assertEqual(oct(os.stat(os.path.join(dst, "pfx/readonly")).st_mode & 0o777), "0o555")
        self.assertFalse(os.path.lexists(src + ".dsh-old"))
        hist = dsh.load_history()
        self.assertEqual(len(hist), 1)
        # Rescan shows it as kept on the SD card, not movable again.
        sc2, items2, _ = self.scan()
        self.assertFalse(any("Fake Launcher" in a["label"] for a in sc2.actions.values()))
        # And back again.
        msg = dsh.do_move_back(hist[0]["id"], new_job())
        self.assertIn("back", msg)
        self.assertFalse(os.path.islink(src))
        self.assertTrue(os.path.isdir(src))
        self.assertTrue(trees_equal(snap, src))
        self.assertFalse(os.path.exists(dst))
        self.assertEqual(dsh.load_history(), [])

    def test_move_file_and_back(self):
        sc, _, res = self.scan()
        e = self.entry_for(sc, "big-video.mkv")
        src = e["path"]
        snap = snapshot(src)
        dsh.do_move(e, res["targets"][0], new_job())
        self.assertTrue(os.path.islink(src))
        self.assertTrue(filecmp.cmp(snap, src, shallow=False))  # still readable through the link
        hid = dsh.load_history()[0]["id"]
        dsh.do_move_back(hid, new_job())
        self.assertFalse(os.path.islink(src))
        self.assertTrue(filecmp.cmp(snap, src, shallow=False))

    def test_move_refused_when_in_use(self):
        sc, _, res = self.scan()
        e = self.entry_for(sc, "Fake Launcher")
        proc = subprocess.Popen(["sleep", "30"], cwd=os.path.join(e["path"], "pfx/drive_c"))
        try:
            with self.assertRaises(dsh.JobError) as ctx:
                dsh.do_move(e, res["targets"][0], new_job())
            self.assertIn("in use", str(ctx.exception))
            self.assertFalse(os.path.islink(e["path"]))
            self.assertFalse(os.path.exists(os.path.join(str(SD), dsh.MOVED_FOLDER, "Proton prefixes")) and
                             os.listdir(os.path.join(str(SD), dsh.MOVED_FOLDER, "Proton prefixes")))
        finally:
            proc.kill()
            proc.wait()

    def test_move_refused_when_no_space(self):
        sc, _, res = self.scan()
        e = self.entry_for(sc, "Fake Launcher")
        target = dict(res["targets"][0])
        target["links"] = False
        target["fstype"] = "exfat"
        with self.assertRaises(dsh.JobError):
            dsh.do_move(e, target, new_job())
        self.assertFalse(os.path.islink(e["path"]))

    def test_failed_copy_rolls_back(self):
        sc, _, res = self.scan()
        e = self.entry_for(sc, "Fake Launcher")
        snap = snapshot(e["path"])
        real_verify = dsh.verify_copy

        def broken(*a, **k):
            raise dsh.JobError("simulated mismatch")
        dsh.verify_copy = broken
        try:
            with self.assertRaises(dsh.JobError):
                dsh.do_move(e, res["targets"][0], new_job())
        finally:
            dsh.verify_copy = real_verify
        self.assertFalse(os.path.islink(e["path"]))
        self.assertTrue(trees_equal(snap, e["path"]))
        moved_dir = os.path.join(str(SD), dsh.MOVED_FOLDER, "Proton prefixes")
        self.assertEqual(os.listdir(moved_dir) if os.path.isdir(moved_dir) else [], [])

    def test_delete_and_clear(self):
        sc, _, _ = self.scan()
        e = self.entry_for(sc, "Broken leftover Proton prefix")
        dsh.do_delete(e, "delete", new_job())
        self.assertFalse(os.path.exists(e["path"]))
        e = self.entry_for(sc, "App cache")
        proc = subprocess.Popen(["sleep", "30"], cwd=str(HOME / ".cache/busy"))
        try:
            msg = dsh.do_delete(e, "clear", new_job())
        finally:
            proc.kill()
            proc.wait()
        self.assertIn("Skipped 1", msg)
        self.assertEqual(sorted(os.listdir(HOME / ".cache")), ["busy"])

    def test_actions_only_for_scanned_ids(self):
        sc, _, _ = self.scan()
        dsh.SCANNER[0] = sc
        code, res = dsh.handle_action({"id": "nope", "action": "delete"})
        self.assertEqual(code, 400)
        keep_id = next(i["id"] for i in sc.items if i["label"] == "Proton prefix: Fake Game")
        code, res = dsh.handle_action({"id": keep_id, "action": "delete"})
        self.assertEqual(code, 400)
        e_id = next(iid for iid, e in sc.actions.items() if "Shader cache" in e["label"])
        code, res = dsh.handle_action({"id": e_id, "action": "move"})
        self.assertEqual(code, 400)

    def test_move_back_refuses_changed_link(self):
        sc, _, res = self.scan()
        e = self.entry_for(sc, "Fake Launcher")
        dsh.do_move(e, res["targets"][0], new_job())
        hid = dsh.load_history()[0]["id"]
        os.unlink(e["path"])
        os.symlink("/tmp", e["path"])
        with self.assertRaises(dsh.JobError):
            dsh.do_move_back(hid, new_job())
        self.assertEqual(os.readlink(e["path"]), "/tmp")
        os.unlink(e["path"])

    def test_guard_blocks_core_folders(self):
        steam = HOME / ".local/share/Steam"
        blocked = [
            ("delete", HOME), ("clear", HOME), ("move", HOME),
            ("clear", HOME / ".config"), ("delete", HOME / ".local"), ("clear", HOME / ".local/share"),
            ("delete", steam), ("clear", steam), ("delete", steam / "steamapps"),
            ("clear", steam / "steamapps/compatdata"), ("delete", steam / "steamapps/shadercache"),
            ("delete", steam / "steamapps/common"), ("delete", steam / "steamapps/common/FakeGame"),
            ("delete", steam / "steamapps/compatdata/123"), ("move", steam / "steamapps/compatdata/123"),
            ("delete", steam / ("steamapps/compatdata/%d" % SHORTCUT_ID)),
            ("delete", steam / "compatibilitytools.d/GE-InUse"), ("delete", steam / "userdata"),
            ("delete", steam / "config/config.vdf"), ("clear", steam / "config"),
            ("clear", HOME / "Downloads"), ("delete", HOME / "Downloads"), ("move", HOME / "Downloads"),
            ("delete", HOME / "Downloads/big-video.mkv"), ("delete", HOME / ".var/app/org.kept.App"),
            ("clear", HOME / ".var/app/org.kept.App"), ("delete", HOME / ".var"), ("clear", HOME / ".var/app"),
            ("move", HOME / ".var/app/org.kept.App/config/settings.ini"), ("delete", "/etc"), ("clear", "/tmp"),
            ("move", "/usr/bin/python3"), ("delete", TMP / "flatpak/app/org.kept.App"),
        ]
        for action, path in blocked:
            with self.assertRaises(dsh.Refused, msg="%s %s should be blocked" % (action, path)):
                dsh.check_allowed(action, path)

    def test_guard_blocks_paths_through_links(self):
        link = HOME / "sneaky"
        os.symlink(HOME / ".local/share/Steam/steamapps", link)
        with self.assertRaises(dsh.Refused):
            dsh.check_allowed("delete", link / "shadercache/123")
        with self.assertRaises(dsh.Refused):
            dsh.check_allowed("delete", link)

    def test_guard_and_scanner_agree(self):
        """Every action the scanner offers passes the guard; every other action on every listed item is blocked."""
        sc, _, _ = self.scan()
        for it in sc.items:
            path = sc.actions[it["id"]]["path"] if it["id"] in sc.actions else None
            for action in ("move", "delete", "clear"):
                if path and action in it["actions"]:
                    dsh.check_allowed(action, path)  # must not raise
                elif path:
                    with self.assertRaises(dsh.Refused, msg="%s on %s" % (action, it["label"])):
                        dsh.check_allowed(action, path)
        # Items without actions (Steam client, installed game prefixes, runtimes...) are blocked for everything.
        steam = HOME / ".local/share/Steam"
        for path in (steam, steam / "steamapps/compatdata/123", steam / "steamapps/common/FakeGame"):
            for action in ("move", "delete", "clear"):
                with self.assertRaises(dsh.Refused):
                    dsh.check_allowed(action, path)

    def test_actions_need_accepted_notice(self):
        sc, _, _ = self.scan()
        dsh.SCANNER[0] = sc
        e_id = next(iid for iid, e in sc.actions.items() if "Shader cache" in e["label"])
        code, res = dsh.handle_action({"id": e_id, "action": "delete"})
        self.assertEqual(code, 403)
        dsh.accept_terms()
        self.assertTrue(dsh.terms_accepted())

    def test_move_back_refuses_tampered_log(self):
        victim = HOME / "Documents/important"
        write(victim / "keep.txt", b"precious")
        link = HOME / "Downloads/fake-link"
        os.symlink(str(victim), link)
        dsh.save_history([{"id": "bad", "original": str(link), "moved_to": str(victim), "label": "x",
                           "size": 1, "kind": "dir", "time": 0}])
        with self.assertRaises(dsh.JobError):
            dsh.do_move_back("bad", new_job())
        self.assertEqual((victim / "keep.txt").read_bytes(), b"precious")

    def test_window_falls_back_to_browser(self):
        opened = []
        real_start, real_open = dsh.start_window, dsh.webbrowser.open
        dsh.start_window = lambda url: None
        dsh.webbrowser.open = lambda url: opened.append(url)
        try:
            dsh.open_ui("http://127.0.0.1:1/?t=x", True)
        finally:
            dsh.start_window, dsh.webbrowser.open = real_start, real_open
        self.assertEqual(opened, ["http://127.0.0.1:1/?t=x"])

    def test_closing_window_waits_for_running_task(self):
        import time as _t

        class FakeWindow:
            def wait(self):
                return 0

            def poll(self):
                return 0
        stopped = []
        real_start, real_shutdown = dsh.start_window, dsh.shutdown
        dsh.start_window = lambda url: FakeWindow()
        dsh.shutdown = lambda: stopped.append(True)
        dsh.STATE["job"] = {"running": True}
        try:
            dsh.open_ui("http://127.0.0.1:1/?t=x", True)
            _t.sleep(0.6)
            self.assertEqual(stopped, [], "must not stop while a move or delete is running")
            dsh.STATE["job"]["running"] = False
            _t.sleep(1.6)
            self.assertEqual(stopped, [True])
        finally:
            dsh.start_window, dsh.shutdown = real_start, real_shutdown
            dsh.STATE["job"] = None

    def test_binary_vdf(self):
        data = bvdf_shortcuts([(SHORTCUT_ID, "A"), (42, "B")])
        parsed, _ = dsh.parse_binary_vdf(data)
        apps = {dsh.ci_get(v, "appid") & 0xFFFFFFFF: v["AppName"] for v in parsed["shortcuts"].values()}
        self.assertEqual(apps, {SHORTCUT_ID: "A", 42: "B"})

    # ---- 0.4.1 safety: other launchers and saved games

    def heroic_game(self, name, data):
        write(HOME / ".var/app/com.heroicgameslauncher.hgl/config/heroic/GamesConfig" / (name + ".json"),
              json.dumps(data).encode())

    def test_proton_used_by_heroic_is_kept(self):
        steam = HOME / ".local/share/Steam"
        tool = steam / "compatibilitytools.d/GE-Unused"
        # Heroic writes the path through Steam's ~/.steam link; still the same folder.
        self.heroic_game("abc", {"abc": {"wineVersion": {"bin": str(HOME / ".steam/steam/compatibilitytools.d/GE-Unused/proton"),
                                                         "name": "Proton - GE-Unused", "type": "proton"}}})
        os.makedirs(HOME / ".steam", exist_ok=True)
        if not os.path.lexists(HOME / ".steam/steam"):
            os.symlink(steam, HOME / ".steam/steam")
        _, items, _ = self.scan()
        it = items["Custom Proton: GE-Unused (used by Heroic)"]
        self.assertEqual((it["safety"], it["actions"]), ("keep", []))
        with self.assertRaises(dsh.Refused) as ctx:
            dsh.check_allowed("delete", tool)
        self.assertIn("Heroic", str(ctx.exception))

    def test_proton_used_by_heroic_default_or_lutris_is_kept(self):
        tool = HOME / ".local/share/Steam/compatibilitytools.d/GE-Unused"
        write(HOME / ".var/app/com.heroicgameslauncher.hgl/config/heroic/config.json",
              json.dumps({"defaultSettings": {"wineVersion": {"bin": str(tool / "proton")}}}).encode())
        with self.assertRaises(dsh.Refused):
            dsh.check_allowed("delete", tool)
        force_rmtree(HOME / ".var/app/com.heroicgameslauncher.hgl")
        dsh.check_allowed("delete", tool)  # nothing uses it any more
        write(HOME / ".config/lutris/games/some-game-123.yml", b"game:\n  exe: game.exe\nwine:\n  version: GE-Unused\n")
        with self.assertRaises(dsh.Refused) as ctx:
            dsh.check_allowed("delete", tool)
        self.assertIn("Lutris", str(ctx.exception))
        # A similar but different name doesn't count.
        write(HOME / ".config/lutris/games/some-game-123.yml", b"wine:\n  version: GE-Unused-2\n")
        dsh.check_allowed("delete", tool)
        write(HOME / ".local/share/bottles/bottles/MyBottle/bottle.yml", b"Name: MyBottle\nRunner: GE-Unused\n")
        with self.assertRaises(dsh.Refused) as ctx:
            dsh.check_allowed("delete", tool)
        self.assertIn("Bottles", str(ctx.exception))

    def test_leftover_game_folder_used_by_launcher_is_kept(self):
        old = HOME / ".local/share/Steam/steamapps/common/OldGame"
        write(HOME / ".var/app/com.heroicgameslauncher.hgl/config/legendary/installed.json",
              json.dumps({"Fake": {"install_path": str(old)}}).encode())
        _, items, _ = self.scan()
        self.assertEqual(items["Leftover game folder: OldGame"]["actions"], [])
        with self.assertRaises(dsh.Refused):
            dsh.check_allowed("delete", old)

    def save_check(self, label_part, act="delete"):
        """The item is flagged, the helper refuses without the second confirmation, and do_delete agrees."""
        sc, _, _ = self.scan()
        dsh.SCANNER[0] = sc
        dsh.accept_terms()
        iid, e = next((i, x) for i, x in sc.actions.items() if label_part in x["label"])
        it = next(i for i in sc.items if i["id"] == iid)
        self.assertTrue(it.get("saves"), "no save warning for " + it["label"])
        self.assertIn("May hold saved games", it["sub"])
        code, res = dsh.handle_action({"id": iid, "action": act})
        self.assertEqual(code, 409)
        self.assertTrue(res["needs_save_ok"])
        self.assertTrue(res["saves"]["examples"])
        self.assertTrue(os.path.exists(e["path"]))
        with self.assertRaises(dsh.JobError):
            dsh.do_delete(e, act, new_job())
        self.assertTrue(os.path.exists(e["path"]))
        dsh.do_delete(e, act, new_job(), saves_ok=True)
        return e, res

    def test_leftover_prefix_with_saves_needs_second_ok(self):
        pfx = HOME / ".local/share/Steam/steamapps/compatdata/999"
        write(pfx / "pfx/drive_c/users/steamuser/Documents/My Games/Old Game/slot1.dat", os.urandom(30000))
        write(pfx / "pfx/drive_c/users/steamuser/AppData/Local/Microsoft/junk.bin", os.urandom(30000))
        e, res = self.save_check("App ID 999")
        self.assertTrue(res["can_move"])
        self.assertEqual(res["saves"]["examples"], ["Documents/My Games"])  # listed and counted once
        self.assertLess(res["saves"]["size"], 64 * 1024)
        self.assertFalse(any("Microsoft" in x for x in res["saves"]["examples"]))
        self.assertFalse(pfx.exists())

    def test_leftover_prefix_can_move_instead(self):
        pfx = HOME / ".local/share/Steam/steamapps/compatdata/999"
        write(pfx / "pfx/drive_c/users/steamuser/Saved Games/Old/a.sav", os.urandom(100000))
        sc, items, res = self.scan()
        it = items["Leftover Proton prefix (App ID 999)"]
        self.assertIn("move", it["actions"])
        dsh.check_allowed("move", pfx)
        msg = dsh.do_move(sc.actions[it["id"]], res["targets"][0], new_job())
        self.assertIn("Moved", msg)
        self.assertTrue(os.path.islink(pfx))

    def test_prefix_without_saves_needs_no_second_ok(self):
        pfx = HOME / ".local/share/Steam/steamapps/compatdata/998"
        write(pfx / "pfx/drive_c/users/steamuser/AppData/Roaming/Microsoft/x.bin", os.urandom(30000))
        write(pfx / "pfx/drive_c/windows/system32/save.sav", os.urandom(3000))  # Windows' own files don't count
        self.assertIsNone(dsh.save_hints(pfx))

    def test_leftover_game_folder_with_saves_needs_second_ok(self):
        write(HOME / ".local/share/Steam/steamapps/common/OldGame/SaveGames/slot1.bin", os.urandom(20000))
        self.save_check("Leftover game folder: OldGame")

    def test_leftover_app_data_with_saves_needs_second_ok(self):
        write(HOME / ".var/app/org.gone.App/config/retroarch/saves/Game.srm", os.urandom(8192))
        e, res = self.save_check("org.gone.App")
        self.assertFalse(res["can_move"])

    def test_emulator_saves_are_found_but_controller_profiles_are_not(self):
        app = HOME / ".var/app/org.gone.App"
        write(app / "config/dolphin-emu/Profiles/Wiimote/pad.ini", os.urandom(8192))
        self.assertIsNone(dsh.save_hints(app))
        write(app / "data/dolphin-emu/GC/USA/Card A/01-GAME.gci", os.urandom(8192))
        self.assertIn("data/dolphin-emu/GC", dsh.save_hints(app)["examples"])

    def test_cache_with_saves_needs_second_ok(self):
        write(HOME / ".cache/appA/states/quick.state1", os.urandom(8192))
        self.save_check("App cache", "clear")

    def test_shader_cache_never_asks_about_saves(self):
        write(HOME / ".local/share/Steam/steamapps/shadercache/123/saves/x.sav", os.urandom(8192))
        self.assertFalse(dsh.needs_save_check("delete", HOME / ".local/share/Steam/steamapps/shadercache/123"))

    def test_storage_map(self):
        """The map's levels add up, use plain labels, and only offer the scan's own guarded actions."""
        sc, _, res = self.scan()
        dsh.SCANNER[0] = sc
        root = dsh.tree_view("root")
        self.assertEqual(root["size"], root["used"])  # "reserved" fills the gap, so the map adds up to used space
        ids = {k["id"]: k for k in root["children"]}
        games = dsh.tree_view("steam-games")
        self.assertIn("Game: Fake Game", [k["label"] for k in games["children"]])
        other = dsh.tree_view("non-steam")
        labels = {k["label"]: k for k in other["children"]}
        for name in ("Discover apps and runtimes", "Discover apps' data", "Steam app and its runtimes",
                     "Proton prefixes", "Shader caches", "Other things in your home folder"):
            self.assertIn(name, labels)
        self.assertEqual(ids["non-steam"]["size"], other["size"])
        # The Steam client view leaves out what is shown elsewhere (prefixes, caches, installed games).
        steam = dsh.tree_view(labels["Steam app and its runtimes"]["id"])
        sa = [k for k in steam["children"] if k["label"] == "Steam games and game data"][0]
        sa_kids = dsh.tree_view(sa["id"])["children"]
        self.assertNotIn("Proton prefixes", [k["label"] for k in sa_kids])
        # Prefixes are named by game; only the scanner's guarded actions appear.
        pre = dsh.tree_view(labels["Proton prefixes"]["id"])["children"]
        by = {k["label"]: k for k in pre}
        self.assertNotIn("actions", by["Proton prefix: Fake Game"])
        launcher = by["Proton prefix: Fake Launcher (non-Steam shortcut)"]
        self.assertEqual(launcher["actions"], ["move"])
        self.assertIn(launcher["item"], sc.actions)
        def walk(nid, depth=0):
            for k in dsh.tree_view(nid)["children"]:
                if "item" in k:
                    e = sc.actions[k["item"]]
                    for a in k["actions"]:
                        dsh.check_allowed(a, e["path"])  # anything offered passes the guard
                if k["expandable"] and depth < 6:
                    walk(k["id"], depth + 1)
        walk("root")
        # A folder holding a single folder is skipped through.
        var = dsh.tree_view(labels["Discover apps' data"]["id"])
        self.assertIn("Kept App - settings and data", [k["label"] for k in var["children"]])
        # Files show up with their size; unknown ids are refused.
        dl = dsh.tree_view("f:" + str(HOME))
        dlk = [k for k in dl["children"] if k["label"] == "Your Downloads folder"][0]
        self.assertIn("big-video.mkv", [k["label"] for k in dsh.tree_view(dlk["id"])["children"]])
        with self.assertRaises(KeyError):
            dsh.tree_view("d:/etc")
        with self.assertRaises(KeyError):
            dsh.tree_view("nonsense")

    def test_storage_map_endpoint(self):
        sc, _, _ = self.scan()
        dsh.SCANNER[0] = sc
        dsh.STATE["scan"] = {"time": 1}
        srv = dsh.ThreadingHTTPServer(("127.0.0.1", 0), dsh.Handler)
        dsh.PORT[0] = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % dsh.PORT[0]
        try:
            def get(path, headers):
                try:
                    with urllib.request.urlopen(urllib.request.Request(base + path, headers=headers), timeout=10) as r:
                        return r.status, json.loads(r.read())
                except urllib.error.HTTPError as e:
                    return e.code, None
            self.assertEqual(get("/api/tree?id=root", {})[0], 403)
            code, body = get("/api/tree?id=root", {"X-DSH-Token": dsh.TOKEN})
            self.assertEqual(code, 200)
            self.assertTrue(body["children"])
            self.assertEqual(get("/api/tree?id=d%3A%2Fetc", {"X-DSH-Token": dsh.TOKEN})[0], 404)
        finally:
            srv.shutdown()

    def test_server_requires_token_and_host(self):
        srv = dsh.ThreadingHTTPServer(("127.0.0.1", 0), dsh.Handler)
        dsh.PORT[0] = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        base = "http://127.0.0.1:%d" % dsh.PORT[0]
        try:
            def get(path, headers):
                req = urllib.request.Request(base + path, headers=headers)
                try:
                    with urllib.request.urlopen(req, timeout=5) as r:
                        return r.status
                except urllib.error.HTTPError as e:
                    return e.code
            self.assertEqual(get("/api/state", {}), 403)
            self.assertEqual(get("/api/state", {"X-DSH-Token": "wrong"}), 403)
            self.assertEqual(get("/api/state", {"X-DSH-Token": dsh.TOKEN, "Host": "evil.example:80"}), 403)
            self.assertEqual(get("/api/state", {"X-DSH-Token": dsh.TOKEN}), 200)
            req = urllib.request.Request(base + "/api/scan", data=b"{}", method="POST",
                                         headers={"X-DSH-Token": dsh.TOKEN, "Origin": "http://evil.example"})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 403)
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
