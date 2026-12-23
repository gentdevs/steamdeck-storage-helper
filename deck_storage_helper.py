#!/usr/bin/env python3
"""Deck Storage Helper - understand and tidy a Steam Deck's internal storage.

Runs a small web page on 127.0.0.1 (this device only) and shows it in its own
window (Qt's web view, which ships with SteamOS), or in the browser if that isn't
available. Uses only the Python standard library that ships with SteamOS.

Nothing is sent over the network. The only file it writes outside the folders
you ask it to change is its own move log in ~/.local/share/deck-storage-helper.
"""

import configparser
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import struct
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

APP_NAME = "Deck Storage Helper"
VERSION = "0.4.1"

# Overrides exist for the test suite; normal use never sets them.
HOME = Path(os.environ.get("DSH_HOME") or Path.home())
DATA_DIR = Path(os.environ["DSH_DATA_DIR"]) if os.environ.get("DSH_DATA_DIR") else HOME / ".local/share/deck-storage-helper"
HISTORY_FILE = DATA_DIR / "history.json"
INSTANCE_FILE = DATA_DIR / "instance.json"
IDLE_SECONDS = int(os.environ.get("DSH_IDLE_SECONDS", "900"))

# File systems that can hold Linux links and permissions (needed for "move with a link").
LINK_FS = {"ext4", "ext3", "ext2", "btrfs", "xfs", "f2fs"}
MOVED_FOLDER = "DeckStorageHelper"
MiB = 1024 * 1024

# ----------------------------------------------------------------- utilities


def read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def item_id(path):
    return hashlib.sha1(str(path).encode("utf-8", "surrogateescape")).hexdigest()[:14]


def human(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return ("%.0f %s" if unit in ("B", "KB") else "%.1f %s") % (n, unit)
        n /= 1024
    return "%.1f TB" % n


def is_within(path, parent):
    try:
        p = os.path.abspath(str(path))
        q = os.path.abspath(str(parent))
        return p != q and os.path.commonpath([p, q]) == q
    except ValueError:
        return False


def display_path(path):
    s = str(path)
    h = str(HOME)
    if s == h:
        return "~"
    if s.startswith(h + "/"):
        return "~/" + s[len(h) + 1:]
    return s


def fs_usage(path):
    st = os.statvfs(str(path))
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    used = total - st.f_bfree * st.f_frsize
    return {"total": total, "used": used, "free": free}


def safe_name(s):
    s = re.sub(r"[\x00-\x1f/\\:*?\"<>|]+", " ", s).strip(" .")
    return s[:80] or "item"


def atomic_write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


# ----------------------------------------------------------------- VDF files

_VDF_TOKEN = re.compile(r'"((?:\\.|[^"\\])*)"|(\{)|(\})|(//[^\n]*)|([^\s{}"]+)')


def parse_vdf(text):
    """Parse Valve's text KeyValues format into nested dicts."""
    root = {}
    stack = [root]
    key = None
    for m in _VDF_TOKEN.finditer(text or ""):
        quoted, opened, closed, comment, bare = m.groups()
        if comment is not None:
            continue
        if opened:
            d = {}
            if key is not None:
                stack[-1][key] = d
            stack.append(d)
            key = None
        elif closed:
            if len(stack) > 1:
                stack.pop()
            key = None
        else:
            tok = quoted if quoted is not None else bare
            if quoted is not None:
                tok = tok.replace('\\"', '"').replace("\\\\", "\\")
            if key is None:
                key = tok
            else:
                stack[-1][key] = tok
                key = None
    return root


def ci_get(d, *keys):
    for k in keys:
        if not isinstance(d, dict):
            return None
        lk = k.lower()
        found = None
        for kk, v in d.items():
            if kk.lower() == lk:
                found = v
                break
        if found is None:
            return None
        d = found
    return d


def parse_binary_vdf(data, i=0):
    """Parse Steam's binary KeyValues (shortcuts.vdf)."""
    obj = {}
    n = len(data)
    while i < n:
        t = data[i]
        i += 1
        if t == 0x08:
            return obj, i
        end = data.index(b"\x00", i)
        name = data[i:end].decode("utf-8", "replace")
        i = end + 1
        if t == 0x00:
            val, i = parse_binary_vdf(data, i)
        elif t == 0x01:
            end = data.index(b"\x00", i)
            val = data[i:end].decode("utf-8", "replace")
            i = end + 1
        elif t == 0x02:
            val = struct.unpack_from("<i", data, i)[0]
            i += 4
        elif t == 0x03:
            val = struct.unpack_from("<f", data, i)[0]
            i += 4
        elif t == 0x07:
            val = struct.unpack_from("<Q", data, i)[0]
            i += 8
        else:
            raise ValueError("unknown binary VDF type %d" % t)
        obj[name] = val
    return obj, i


# ----------------------------------------------------------------- size index


class SizeIndex:
    """Disk usage per folder, counting hard-linked files once."""

    def __init__(self, dev, progress=None):
        self.own = {}
        self.parent = {}
        self.total = {}
        self.seen = set()
        self.dev = dev
        self.files = 0
        self.progress = progress
        self.skip = set()  # (dev, inode) of folders already walked under another name (bind mounts)

    def walk(self, root):
        root = str(root)
        try:
            st = os.lstat(root)
        except OSError:
            return
        if not stat.S_ISDIR(st.st_mode) or st.st_dev != self.dev:
            return
        if root not in self.own:
            self.own[root] = st.st_blocks * 512
            self.parent.setdefault(root, None)
        stack = [root]
        while stack:
            d = stack.pop()
            own = 0
            try:
                it = os.scandir(d)
            except OSError:
                continue
            with it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        if st.st_dev != self.dev:
                            continue
                        p = e.path
                        self.parent[p] = d
                        if p in self.own:
                            continue  # already walked on its own
                        self.own[p] = st.st_blocks * 512
                        if (st.st_dev, st.st_ino) in self.skip:
                            continue  # the same folder seen through another path: count it once
                        stack.append(p)
                    else:
                        if st.st_nlink > 1:
                            k = (st.st_dev, st.st_ino)
                            if k in self.seen:
                                continue
                            self.seen.add(k)
                        own += st.st_blocks * 512
                        self.files += 1
            self.own[d] += own
            if self.progress and self.files % 5000 < 200:
                self.progress(self.files)

    def finalize(self):
        total = {}
        for p in sorted(self.own, key=lambda s: s.count("/"), reverse=True):
            t = total.get(p, 0) + self.own[p]
            total[p] = t
            par = self.parent.get(p)
            if par is not None and par in self.own:
                total[par] = total.get(par, 0) + t
        self.total = total

    def size(self, path):
        p = str(path)
        if p in self.total:
            return self.total[p]
        try:
            st = os.lstat(p)
        except OSError:
            return 0
        if stat.S_ISDIR(st.st_mode):
            return 0
        return st.st_blocks * 512


# ----------------------------------------------------------------- discovery


def list_mounts():
    out = []
    data = read_text("/proc/mounts") or ""
    for line in data.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        dev, mnt, fstype = parts[0], parts[1], parts[2]
        mnt = mnt.replace("\\040", " ").replace("\\011", "\t").replace("\\134", "\\")
        out.append((dev, mnt, fstype))
    return out


def find_targets():
    """Places things can be moved to: removable drives such as the microSD card."""
    targets = []
    override = os.environ.get("DSH_SD")
    if override:
        for p in override.split(":"):
            if os.path.isdir(p):
                u = fs_usage(p)
                targets.append({"path": p, "label": "Test target " + os.path.basename(p), "fstype": "ext4",
                                "links": True, "free": u["free"], "total": u["total"]})
        return targets
    try:
        home_dev = os.stat(HOME).st_dev
    except OSError:
        home_dev = None
    seen = set()
    for dev, mnt, fstype in list_mounts():
        if not (mnt.startswith("/run/media/") or mnt.startswith("/media/")):
            continue
        try:
            st = os.stat(mnt)
        except OSError:
            continue
        if st.st_dev == home_dev or st.st_dev in seen:
            continue
        seen.add(st.st_dev)
        try:
            u = fs_usage(mnt)
        except OSError:
            continue
        label = "microSD card" if "mmcblk" in dev else "External drive"
        name = os.path.basename(mnt)
        if not re.fullmatch(r"[0-9a-fA-F-]{8,}", name):
            label += " (" + name + ")"
        targets.append({"path": mnt, "label": label, "fstype": fstype, "links": fstype in LINK_FS,
                        "free": u["free"], "total": u["total"]})
    return targets


def find_steam_root():
    for c in (HOME / ".local/share/Steam", HOME / ".steam/steam", HOME / ".steam/root"):
        try:
            r = c.resolve()
        except OSError:
            continue
        if (r / "steamapps").is_dir():
            return r
    return None


TOOL_NAME = re.compile(r"^(Proton|Steam Linux Runtime|Steamworks Common|SteamVR)", re.I)


def steam_info(steam_root):
    info = {"games": {}, "shortcuts": {}, "libraries": [], "tools_used": None}
    if not steam_root:
        return info
    libs = [str(steam_root)]
    lf = parse_vdf(read_text(steam_root / "steamapps/libraryfolders.vdf"))
    folders = ci_get(lf, "libraryfolders") or {}
    for v in folders.values():
        if isinstance(v, dict):
            p = ci_get(v, "path")
            if p and p not in libs:
                libs.append(p)
    try:
        home_dev = os.stat(HOME).st_dev
    except OSError:
        home_dev = None
    for lib in libs:
        sa = Path(lib) / "steamapps"
        try:
            internal = os.stat(sa).st_dev == home_dev
        except OSError:
            continue
        info["libraries"].append({"path": lib, "internal": internal})
        try:
            manifests = [p for p in sa.iterdir() if p.name.startswith("appmanifest_") and p.suffix == ".acf"]
        except OSError:
            continue
        for m in manifests:
            st = ci_get(parse_vdf(read_text(m)), "AppState") or {}
            appid = str(ci_get(st, "appid") or "")
            if not appid.isdigit():
                continue
            name = ci_get(st, "name") or ("App " + appid)
            try:
                sod = int(ci_get(st, "SizeOnDisk") or 0)
            except ValueError:
                sod = 0
            info["games"][appid] = {"name": name, "installdir": ci_get(st, "installdir") or "",
                                    "library": lib, "internal": internal, "tool": bool(TOOL_NAME.match(name)),
                                    "size_on_disk": sod}
    # Non-Steam shortcuts (names only; they are shown locally, never stored).
    try:
        users = list((steam_root / "userdata").iterdir())
    except OSError:
        users = []
    for u in users:
        f = u / "config/shortcuts.vdf"
        try:
            data = f.read_bytes()
            parsed, _ = parse_binary_vdf(data)
        except (OSError, ValueError, IndexError, struct.error):
            continue
        sc = ci_get(parsed, "shortcuts") or {}
        for entry in sc.values():
            if not isinstance(entry, dict):
                continue
            aid = ci_get(entry, "appid")
            name = ci_get(entry, "AppName") or "Non-Steam shortcut"
            if isinstance(aid, int):
                info["shortcuts"][str(aid & 0xFFFFFFFF)] = name
    # Which custom compatibility tools are selected for any game (or as the default).
    cfg = read_text(steam_root / "config/config.vdf")
    if cfg is not None:
        mapping = ci_get(parse_vdf(cfg), "InstallConfigStore", "Software", "Valve", "Steam", "CompatToolMapping") or {}
        used = set()
        for v in mapping.values():
            if isinstance(v, dict):
                n = ci_get(v, "name")
                if n:
                    used.add(n)
        info["tools_used"] = used
    return info


def find_flatpak_store(home_dev):
    """The system Flatpak store; on SteamOS it lives on the home partition."""
    cands = []
    if os.environ.get("DSH_FLATPAK"):
        cands.append(os.environ["DSH_FLATPAK"])
    else:
        cands += ["/var/lib/flatpak", str(HOME.parent / ".steamos/offload/var/lib/flatpak"),
                  "/run/host/home/.steamos/offload/var/lib/flatpak"]
    for c in cands:
        try:
            if os.path.isdir(os.path.join(c, "app")) and os.stat(c).st_dev == home_dev:
                return c
        except OSError:
            continue
    return None


def read_keyfile(path):
    cp = configparser.ConfigParser(interpolation=None, strict=False)
    cp.optionxform = str
    try:
        cp.read(path, encoding="utf-8")
    except (configparser.Error, OSError, UnicodeDecodeError):
        return None
    return cp


def flatpak_install(store):
    """Installed apps and runtimes in one Flatpak installation, and which runtimes are in use."""
    apps, runtimes = {}, {}
    for kind, dest in (("app", apps), ("runtime", runtimes)):
        base = os.path.join(store, kind)
        try:
            ids = os.listdir(base)
        except OSError:
            continue
        for fid in ids:
            for arch in _ls(os.path.join(base, fid)):
                if arch == "current":
                    continue
                for branch in _ls(os.path.join(base, fid, arch)):
                    root = os.path.join(base, fid, arch, branch)
                    meta = read_keyfile(os.path.join(root, "active/metadata"))
                    if meta is None:
                        continue
                    dest[(fid, arch, branch)] = {"root": root, "meta": meta}
    used = set()
    queue = []

    def add_ref(ref_str):
        parts = (ref_str or "").split("/")
        if len(parts) == 3:
            key = tuple(parts)
            if key in runtimes and key not in used:
                used.add(key)
                queue.append((key, runtimes[key]["meta"], parts[2]))

    for key, a in apps.items():
        meta = a["meta"]
        if meta.has_section("Application"):
            add_ref(meta.get("Application", "runtime", fallback=""))
        queue.append((key, meta, key[2]))
    while queue:
        key, meta, branch = queue.pop()
        for sec in meta.sections():
            if not sec.startswith("Extension "):
                continue
            point = sec[len("Extension "):].split("@")[0]
            versions = meta.get(sec, "versions", fallback="") or meta.get(sec, "version", fallback="") or branch
            vset = {v.strip() for v in versions.split(";") if v.strip()}
            for rkey in runtimes:
                rid, _arch, rbranch = rkey
                if (rid == point or rid.startswith(point + ".")) and rbranch in vset and rkey not in used:
                    used.add(rkey)
                    queue.append((rkey, runtimes[rkey]["meta"], rbranch))
    names = {}
    for key, a in apps.items():
        names[key[0]] = app_display_name(a["root"], key[0])
    users = {}
    for key, a in apps.items():
        meta = a["meta"]
        r = meta.get("Application", "runtime", fallback="") if meta.has_section("Application") else ""
        parts = tuple(r.split("/"))
        users.setdefault(parts, []).append(names[key[0]])
    return {"apps": apps, "runtimes": runtimes, "used": used, "names": names, "users": users}


def _ls(path):
    try:
        return sorted(os.listdir(path))
    except OSError:
        return []


def app_display_name(root, fid):
    d = os.path.join(root, "active/export/share/applications")
    for f in _ls(d):
        if f.endswith(".desktop"):
            txt = read_text(os.path.join(d, f)) or ""
            m = re.search(r"^Name=(.+)$", txt, re.M)
            if m:
                return m.group(1).strip()
    return fid.split(".")[-1]


# ----------------------------------------------------------------- other launchers and save data
#
# Heroic, Lutris and Bottles can use Proton versions from Steam's compatibilitytools.d and can
# install games anywhere. Before anything is deleted, their settings are read to make sure none of
# them points at it. Folders that may hold saved games need a second, separate confirmation.

# (launcher, folder under home, folders inside it to skip)
LAUNCHER_CONFIG_DIRS = [
    ("Heroic", ".var/app/com.heroicgameslauncher.hgl/config", ("tools", "images-cache", "icons", "Cache", "logs",
                                                               "GPUCache", "Code Cache", "metadata", "fontconfig")),
    ("Heroic", ".config/heroic", ("tools", "images-cache", "icons", "Cache", "logs", "GPUCache", "Code Cache")),
    ("Heroic", ".config/legendary", ("metadata",)),
    ("Lutris", ".config/lutris", ()),
    ("Lutris", ".local/share/lutris", ("runners", "runtime", "covers", "banners", "coverart", "icons", "cache")),
    ("Lutris", ".var/app/net.lutris.Lutris/config/lutris", ()),
    ("Lutris", ".var/app/net.lutris.Lutris/data/lutris", ("runners", "runtime", "covers", "banners", "coverart",
                                                          "icons", "cache")),
    ("Bottles", ".local/share/bottles", ("runners", "dxvk", "vkd3d", "nvapi", "latencyflex", "components", "temp",
                                         "templates")),
    ("Bottles", ".var/app/com.usebottles.bottles/data/bottles", ("runners", "dxvk", "vkd3d", "nvapi", "latencyflex",
                                                                 "components", "temp", "templates")),
]
LAUNCHER_FILE_EXT = (".json", ".yml", ".yaml", ".cfg", ".ini", ".conf", ".toml")


def launcher_config_texts():
    """(launcher, file, text) for every settings file of Heroic, Lutris and Bottles (read-only)."""
    out = []
    budget = [20000]
    for launcher, rel, skip in LAUNCHER_CONFIG_DIRS:
        base = HOME / rel
        if not base.is_dir():
            continue
        stack = [(str(base), 0)]
        while stack and budget[0] > 0:
            d, depth = stack.pop()
            try:
                entries = list(os.scandir(d))
            except OSError:
                continue
            for e in entries:
                budget[0] -= 1
                try:
                    if e.is_dir(follow_symlinks=False):
                        if e.name in skip or depth >= 5:
                            continue
                        if launcher == "Bottles" and os.path.basename(d) == "bottles" and depth >= 1:
                            # inside one bottle: read bottle.yml only, not the Windows files
                            f = os.path.join(e.path, "bottle.yml")
                            t = read_text(f)
                            if t is not None:
                                out.append((launcher, f, t))
                            continue
                        stack.append((e.path, depth + 1))
                    elif e.is_file(follow_symlinks=False) and e.name.lower().endswith(LAUNCHER_FILE_EXT):
                        if e.stat(follow_symlinks=False).st_size <= 4 * MiB:
                            t = read_text(e.path)
                            if t is not None:
                                out.append((launcher, e.path, t))
                except OSError:
                    continue
    return out


def _path_forms(path):
    """Ways a launcher might write this path: as is, resolved, through Steam's links, or with ~."""
    p = os.path.abspath(str(path))
    forms = {p, os.path.realpath(p)}
    steam = find_steam_root()
    if steam:
        roots = {str(steam), os.path.realpath(str(steam)), str(HOME / ".local/share/Steam"), str(HOME / ".steam/steam"),
                 str(HOME / ".steam/root")}
        for r in list(roots):
            for f in list(forms):
                if f == r or f.startswith(r + "/"):
                    rest = f[len(r):]
                    forms |= {x + rest for x in roots}
    home = str(HOME)
    forms |= {"~" + f[len(home):] for f in list(forms) if f.startswith(home + "/")}
    return {f.rstrip("/") for f in forms}


def launcher_refs(path, names=(), texts=None):
    """Launchers whose settings point at path (or anything inside it), or name it (for Proton versions).

    Returns a sorted list like ["Heroic (game settings)"]."""
    if texts is None:
        texts = launcher_config_texts()
    forms = _path_forms(path)
    pats = [re.compile(re.escape(f) + r"(?=[/\"'\s,}\]]|$)") for f in sorted(forms, key=len, reverse=True)]
    namepats = [re.compile(r"(?<![\w.+-])" + re.escape(n) + r"(?![\w.+-])") for n in names if n and len(n) >= 3]
    found = set()
    for launcher, f, t in texts:
        hit = any(p.search(t) for p in pats)
        if not hit and namepats and not f.endswith(".json"):
            # Lutris and Bottles name a Proton version by its folder name; Heroic always stores the full path.
            hit = any(p.search(t) for p in namepats)
        if hit:
            found.add(launcher)
    return sorted(found)


SAVE_DIR_RE = re.compile(r"^(saves?|save ?games?|saved ?games|savedata|save_data|savegame|game ?saves?|states|"
                         r"save ?states|statesaves|memcards?|memory ?cards?|my games|userdata|sram|battery|"
                         # emulators: Dolphin (GC, Wii), Citra/3DS (sdmc, nand), PCSX2 (memcards), Yuzu/Ryujinx (nand)
                         r"gc|wii|sdmc|nand|bis)$", re.I)
SAVE_FILE_RE = re.compile(r"\.(sav|save|savegame|sl2|ess|fos|srm|sram|state\d*|mcr|mcd|gci|dsv|sv)$", re.I)
PREFIX_SAVE_SPOTS = ["Documents", "My Documents", "Saved Games", "AppData/Local", "AppData/LocalLow",
                     "AppData/Roaming", "Application Data", "Local Settings/Application Data"]
# What Proton/Wine put in every new prefix; not saves.
PREFIX_BOILERPLATE = {"microsoft", "temp", "temporary internet files", "openwith", "history", "cookies",
                      "d3dscache", "crashdumps", "nvidia", "nvidia corporation", "packages", "programs", "fontcache",
                      "cef", "connecteddevicesplatform", "vulkan", "mesa_shader_cache", "dxvk", "wine", "steam"}


def save_hints(path, limit=60000):
    """Look for things that may be saved games inside path.

    Returns None, or {"examples": [...], "size": bytes} with up to 5 short examples."""
    p = str(path)
    try:
        if not os.path.isdir(p) or os.path.islink(p):
            return None
    except OSError:
        return None
    hits = {}  # display name -> size

    def du(d):
        total = 0
        for root, dirs, files in os.walk(d, followlinks=False):
            for f in files:
                try:
                    total += os.lstat(os.path.join(root, f)).st_blocks * 512
                except OSError:
                    pass
        return total

    # Windows user folders inside a Proton prefix
    for users in (os.path.join(p, "pfx/drive_c/users"), os.path.join(p, "drive_c/users")):
        for user in _ls(users):
            if user.lower() == "public":
                continue
            for spot in PREFIX_SAVE_SPOTS:
                sd = os.path.join(users, user, spot)
                if os.path.islink(sd) or not os.path.isdir(sd):
                    continue
                for name in _ls(sd):
                    full = os.path.join(sd, name)
                    if name.lower() in PREFIX_BOILERPLATE or name.lower().startswith("desktop.ini") or os.path.islink(full):
                        continue
                    size = du(full) if os.path.isdir(full) else os.lstat(full).st_blocks * 512
                    if size >= 4096:
                        hits[os.path.relpath(full, p)] = size
    # Save-like folders and files anywhere (not following links)
    seen = 0
    for root, dirs, files in os.walk(p, followlinks=False):
        rel = os.path.relpath(root, p)
        if "/drive_c/windows" in "/" + rel or rel.startswith("drive_c/windows") or "/system32" in rel.lower():
            dirs[:] = []
            continue
        for d in list(dirs):
            if SAVE_DIR_RE.match(d):
                full = os.path.join(root, d)
                if not os.path.islink(full):
                    size = du(full)
                    if size >= 1024:
                        hits[os.path.relpath(full, p)] = size
                dirs.remove(d)  # counted as a whole
        for f in files:
            if SAVE_FILE_RE.search(f):
                full = os.path.join(root, f)
                try:
                    hits[os.path.relpath(full, p)] = os.lstat(full).st_blocks * 512
                except OSError:
                    pass
        seen += len(files) + len(dirs)
        if seen > limit:
            break
    if not hits:
        return None
    # Drop entries inside another one so sizes aren't counted twice.
    keys = sorted(hits, key=len)
    top = [k for k in keys if not any(k != o and k.startswith(o + "/") for o in keys)]
    # In a prefix, show the Windows-folder entry rather than its full path.
    top.sort(key=lambda k: -hits[k])
    short = lambda k: re.sub(r"^(pfx/)?drive_c/users/[^/]+/", "", k)  # "Documents/My Games/..." reads better
    return {"examples": [short(k) for k in top[:5]], "more": max(0, len(top) - 5),
            "size": sum(hits[k] for k in top)}


def proton_names(path):
    """The folder name plus the names a custom Proton version registers with Steam."""
    names = {os.path.basename(str(path))}
    vdf = ci_get(parse_vdf(read_text(os.path.join(str(path), "compatibilitytool.vdf"))), "compatibilitytools", "compat_tools")
    if isinstance(vdf, dict):
        names |= set(vdf.keys())
        for v in vdf.values():
            dn = ci_get(v, "display_name")
            if isinstance(dn, str):
                names.add(dn)
    return names


def saves_text(h):
    ex = ", ".join(h["examples"]) + (" and %d more" % h["more"] if h.get("more") else "")
    return "May hold saved games (%s): %s" % (human(h["size"]), ex)


# Deleting or clearing these never needs the save check (rebuilt automatically, or program files).
def needs_save_check(action, path):
    p = os.path.abspath(str(path))
    steam = find_steam_root()
    if steam and is_within(p, steam):
        parts = os.path.relpath(p, str(steam)).split("/")
        if parts[0] in ("logs", "compatibilitytools.d") or parts[:2] == ["steamapps", "shadercache"]:
            return False
    return action in ("delete", "clear")


# ----------------------------------------------------------------- scanning

SAFETY_ORDER = {"safe": 0, "review": 1, "move": 2, "steam": 3, "moved": 4, "keep": 5, "info": 6}

KNOWN_PATHS = [
    # (path under home, section, label, explanation, safety, actions, summary bucket)
    (".cache", "caches", "App cache",
     "Temporary files that desktop apps keep so they start faster. Safe to clear: apps rebuild what they need. "
     "Anything an open app is using right now is skipped.", "safe", ["clear"], "other"),
    (".local/share/Trash", "caches", "Trash",
     "Files you deleted in the file manager. They keep using space until the Trash is emptied.", "safe", ["clear"], "other"),
    (".xlcore", "tools", "XIVLauncher (Final Fantasy XIV)",
     "The FFXIV launcher's own files: its Wine setup, Dalamud plugins and settings. The game itself can live elsewhere.",
     "keep", [], "tools"),
    (".xlcore/patch", "tools", "FFXIV patch downloads",
     "Patch files XIVLauncher downloaded while updating the game. It only needs them during an update and downloads "
     "them again if it ever does. Safe to clear while the launcher is closed.", "safe", ["clear"], None),
    (".local/share/umu", "tools", "UMU runtime",
     "A shared runtime that Heroic, Lutris and similar launchers use to run Windows games with Proton. "
     "They download it again if it's missing, but it's needed to play.", "keep", [], "tools"),
    (".local/share/lutris", "tools", "Lutris data",
     "Lutris's Wine versions and runners. Remove old ones from inside Lutris.", "keep", [], "tools"),
    ("Games", "tools", "Games folder (Heroic / Lutris)",
     "Heroic and Lutris install games here by default. Move a game from inside its launcher (Heroic: game page, "
     "Manage, Move) so the launcher keeps track of it.", "info", [], "tools"),
    ("Emulation", "tools", "EmuDeck folder on internal storage",
     "ROMs, BIOS files and saves for emulators. EmuDeck's own Migrate tool moves this to the SD card safely.",
     "info", [], "tools"),
    ("Applications", "tools", "AppImage apps folder",
     "Programs downloaded as single AppImage files. Large ones are listed under Your files and apps and can move to the SD card.",
     "info", [], "tools"),
    (".local/share/distrobox-homes", "tools", "Distrobox container homes",
     "Home folders for Linux containers made with Distrobox. Remove a container with 'distrobox rm' rather than deleting this.",
     "keep", [], "tools"),
    (".local/share/containers", "tools", "Container images (Podman / Distrobox)",
     "The system images Distrobox containers run on. Remove containers with 'distrobox rm' to free this.",
     "keep", [], "tools"),
    (".var/app/com.heroicgameslauncher.hgl/config/heroic/tools", "tools", "Heroic's Wine and Proton versions",
     "Compatibility layers Heroic downloaded. Remove versions you don't use in Heroic's Wine Manager.", "keep", [], None),
    (".config", "other", "Desktop app settings",
     "Settings for desktop apps. Small and important: keep.", "keep", [], "other"),
]

USER_DIRS = ["Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music"]

BUCKETS = [
    ("steam", "Steam client, tools and games"),
    ("prefix", "Proton prefixes"),
    ("shader", "Shader caches"),
    ("flatpak", "Flatpak apps and runtimes"),
    ("appdata", "Flatpak app data"),
    ("files", "Your files"),
    ("tools", "Launchers, emulators and tools"),
    ("other", "Other home folder files"),
    ("system", "System and reserved"),
]


class Scanner:
    def __init__(self, progress=None):
        self.progress = progress
        self.items = []
        self.actions = {}  # id -> {"path", "actions", "kind", "label", "group"}
        self.by_path = {}  # real path -> item, for the storage map's labels and buttons
        self.tree = None
        self.tree_lock = threading.Lock()

    def add(self, path, section, label, detail, safety, actions=(), kind="dir", size=None, sub="", group="Other",
            name_hint=None):
        p = str(path)
        iid = item_id(p)
        size = self.idx.size(p) if size is None else size
        it = {"id": iid, "section": section, "label": label, "detail": detail, "safety": safety,
              "actions": list(actions), "path": display_path(p), "size": size, "sub": sub, "kind": kind}
        self.items.append(it)
        self.by_path.setdefault(p, it)
        if actions:
            self.actions[iid] = {"path": p, "actions": list(actions), "kind": kind, "label": label,
                                 "group": group, "name_hint": name_hint or os.path.basename(p), "safety": safety}
        return it

    def run(self):
        t0 = time.time()
        home = str(HOME)
        home_dev = os.stat(home).st_dev
        self.idx = SizeIndex(home_dev, self.progress)
        store = find_flatpak_store(home_dev)
        if store:
            for sub in ("app", "runtime"):
                self.idx.walk(os.path.join(store, sub))
            self.idx.walk(store)
            try:
                st = os.stat(store)
                self.idx.skip.add((st.st_dev, st.st_ino))  # SteamOS also shows it under /home/.steamos/offload
            except OSError:
                pass
        self.store = store
        self.idx.walk(home)
        parent = str(HOME.parent)
        parent_walked = False
        try:
            if os.stat(parent).st_dev == home_dev and not os.environ.get("DSH_HOME"):
                self.idx.walk(parent)
                parent_walked = True
        except OSError:
            pass
        self.idx.finalize()
        idx = self.idx
        fs = fs_usage(home)
        steam_root = find_steam_root()
        si = steam_info(steam_root)
        self.steam_root, self.si, self.parent_walked, self.fs = steam_root, si, parent_walked, fs
        self.launcher_texts = launcher_config_texts()
        buckets = {k: 0 for k, _ in BUCKETS}

        # --- Steam
        steam_total = idx.size(steam_root) if steam_root and is_within(steam_root, HOME) else 0
        prefix_total = shader_total = 0
        if steam_total:
            prefix_total, shader_total = self.scan_steam(steam_root, si)
        buckets["prefix"] = prefix_total
        buckets["shader"] = shader_total
        buckets["steam"] = max(0, steam_total - prefix_total - shader_total)

        # --- Flatpak
        fp_installs = []
        if store:
            fp_installs.append(("system", store))
        user_store = HOME / ".local/share/flatpak"
        if (user_store / "app").is_dir():
            fp_installs.append(("user", str(user_store)))
        installed_ids = set()
        fp_summary = {"unused_size": 0, "unused": [], "store_found": bool(store)}
        for scope, path in fp_installs:
            info = self.scan_flatpak(scope, path)
            installed_ids |= {k[0] for k in info["apps"]}
            for rkey, r in info["runtimes"].items():
                if rkey not in info["used"]:
                    fp_summary["unused_size"] += idx.size(r["root"])
                    fp_summary["unused"].append("%s %s" % (rkey[0], rkey[2]))
            buckets["flatpak"] += idx.size(path)

        # --- Flatpak app data (~/.var/app)
        var_app = HOME / ".var/app"
        buckets["appdata"] = idx.size(HOME / ".var")
        names = getattr(self, "fp_names", {})
        for d in _ls(var_app):
            p = var_app / d
            if p.is_symlink() or not p.is_dir():
                continue
            size = idx.size(p)
            if size < MiB:
                continue
            nm = names.get(d, d)
            if d in installed_ids or not fp_installs:
                self.add(p, "appdata", nm + " - settings and data",
                         "Settings, saves, logins and downloads for the Flatpak app %s. Uninstalling the app in Discover "
                         "can leave this behind; it's in use while the app is installed." % nm, "keep",
                         sub="Flatpak ID: " + d)
                cache = p / "cache"
                csize = idx.size(cache)
                if csize >= 20 * MiB:
                    self.add(cache, "caches", nm + " - cache",
                             "Temporary cache for %s. Safe to clear; close the app first. Files it is using are skipped." % nm,
                             "safe", ["clear"])
            else:
                self.add(p, "leftovers", "Leftover data from an uninstalled app (%s)" % d,
                         "This Flatpak app is no longer installed, but its settings and data are still here. Delete it if "
                         "you won't reinstall the app. It may hold saves or logins you want to keep.", "review", ["delete"])

        # --- Known launcher and system folders
        counted_tools = 0
        for rel, section, label, detail, safety, actions, bucket in KNOWN_PATHS:
            p = HOME / rel
            if p.is_symlink() or not p.exists():
                continue
            size = idx.size(p)
            if size < 5 * MiB:
                continue
            self.add(p, section, label, detail, safety, actions)
            if bucket == "tools":
                counted_tools += size

        # --- Your files: user folders plus big files and AppImages
        files_total = 0
        for d in USER_DIRS:
            p = HOME / d
            if p.is_symlink() or not p.is_dir():
                continue
            size = idx.size(p)
            files_total += size
            if size >= MiB:
                self.add(p, "files", "Your %s folder" % d,
                         "Files you saved here. Big files inside are listed separately and can move to the SD card.", "info")
        buckets["files"] = files_total
        self.scan_big_files()

        buckets["tools"] = counted_tools
        home_total = idx.size(home)
        buckets["other"] = max(0, home_total - buckets["steam"] - prefix_total - shader_total - buckets["appdata"]
                               - files_total - counted_tools - idx.size(user_store))
        accounted = sum(v for k, v in buckets.items() if k != "system")
        buckets["system"] = max(0, fs["used"] - accounted)

        # Swap file and other system data on the same partition
        swap = HOME.parent / "swapfile"
        if parent_walked and swap.is_file():
            self.add(swap, "system", "System swap file",
                     "Extra memory space SteamOS uses when RAM fills up. Part of the system: don't touch.", "keep",
                     kind="file", size=idx.size(swap))
        sys_rest = buckets["system"] - (idx.size(swap) if parent_walked else 0)
        if sys_rest > 50 * MiB:
            self.add(Path("/"), "system", "SteamOS system data and reserved space",
                     "Space used by SteamOS itself on this partition (logs, the system's Flatpak bookkeeping, file system "
                     "overhead) and files this app isn't allowed to read. Managed by the system.", "keep", size=sys_rest)
            self.items[-1]["path"] = "(system)"

        self.check_removals()
        self.items.sort(key=lambda it: -it["size"])
        return {
            "time": time.time(),
            "seconds": round(time.time() - t0, 1),
            "fs": fs,
            "buckets": [{"key": k, "label": l, "size": buckets[k]} for k, l in BUCKETS],
            "items": self.items,
            "targets": find_targets(),
            "flatpak": fp_summary,
            "steam_found": bool(steam_root),
            "files_scanned": idx.files,
        }

    def check_removals(self):
        """Last checks on everything offered for deleting or clearing: other launchers, and saved games."""
        for it in self.items:
            e = self.actions.get(it["id"])
            if not e or not ({"delete", "clear"} & set(e["actions"])):
                continue
            path = e["path"]
            if not needs_save_check("delete", path):
                continue
            if "delete" in e["actions"]:
                others = launcher_refs(path, (), self.launcher_texts)
                if others:
                    it["actions"] = [a for a in it["actions"] if a != "delete"]
                    e["actions"] = list(it["actions"])
                    it["safety"] = "keep" if not it["actions"] else it["safety"]
                    it["detail"] += " %s's settings point here, so it won't be deleted." % " and ".join(others)
                    if not it["actions"]:
                        del self.actions[it["id"]]
                        continue
            h = save_hints(path)
            if h:
                it["saves"] = h
                it["sub"] = (it["sub"] + "  ·  " if it["sub"] else "") + saves_text(h)
                if it["safety"] == "safe":
                    it["safety"] = "review"
                e["safety"] = it["safety"]

    # -- Steam
    def scan_steam(self, root, si):
        idx = self.idx
        games, shortcuts = si["games"], si["shortcuts"]
        sa = root / "steamapps"
        prefix_total = idx.size(sa / "compatdata")
        shader_total = idx.size(sa / "shadercache")
        accounted = prefix_total + shader_total

        def game_name(aid):
            if aid in games:
                return games[aid]["name"]
            if aid in shortcuts:
                return shortcuts[aid]
            return None

        # Installed content on the internal drive
        by_dir = {g["installdir"]: (aid, g) for aid, g in games.items() if g["internal"] and g["installdir"]}
        common = sa / "common"
        for d in _ls(common):
            p = common / d
            if p.is_symlink():
                continue
            size = idx.size(p)
            accounted += size
            if d in by_dir:
                aid, g = by_dir[d]
                if g["tool"]:
                    self.add(p, "steam", g["name"],
                             "A tool Steam needs to run games (runtime, Proton or shared libraries). Steam downloads it "
                             "again if it goes missing, so leave it alone.", "keep")
                else:
                    self.add(p, "steam", "Game: " + g["name"],
                             "This game is installed on internal storage. Move it with Steam itself: in Steam, open the "
                             "game's Properties, Installed Files, Move install folder, and pick the SD card.", "steam")
            elif size >= MiB:
                self.add(p, "leftovers", "Leftover game folder: " + d,
                         "No installed Steam game uses this folder. It's usually what's left after an uninstall (mods, "
                         "config files, sometimes saves). Delete it if you don't need anything inside.", "review", ["delete"])

        # Proton prefixes
        cd = sa / "compatdata"
        linked = []
        for d in _ls(cd):
            p = cd / d
            if p.is_symlink():
                if not (d in games and games[d]["tool"]):
                    linked.append(game_name(d) or d)
                continue
            if not p.is_dir():
                continue
            size = idx.size(p)
            if size < 64 * 1024:
                continue
            if d in games:
                g = games[d]
                if g["tool"]:
                    continue
                where = "" if g["internal"] else " Steam keeps it on internal storage even though the game is on the SD card."
                self.add(p, "prefix", "Proton prefix: " + g["name"],
                         "A small Windows setup (a 'fake C: drive') that Proton made for this game. It can hold your save "
                         "files and settings, and Steam manages it." + where, "keep")
            elif d in shortcuts:
                self.add(p, "prefix", "Proton prefix: %s (non-Steam shortcut)" % shortcuts[d],
                         "The Windows setup for your non-Steam shortcut %s, including anything installed into it (for "
                         "example a launcher like Battle.net or the EA app). It can move to the SD card; a link is left "
                         "here so Steam still finds it. Afterwards the shortcut needs the SD card inserted." % shortcuts[d],
                         "move", ["move"], group="Proton prefixes", name_hint="%s (%s)" % (d, shortcuts[d]))
            elif d == "0":
                self.add(p, "leftovers", "Broken leftover Proton prefix (ID 0)",
                         "A prefix with ID 0 doesn't belong to any game; Steam sometimes creates one by mistake. Safe to delete.",
                         "safe", ["delete", "move"], group="Proton prefixes")
            elif d.isdigit() and int(d) >= 2 ** 31:
                self.add(p, "leftovers", "Leftover Proton prefix from a removed non-Steam shortcut (ID %s)" % d,
                         "No current non-Steam shortcut uses this prefix, so it's probably from one you removed. It can "
                         "still hold files that program saved. Delete it if you don't need them, or move it to the SD card "
                         "to keep them.", "review", ["delete", "move"], group="Proton prefixes")
            elif d.isdigit():
                self.add(p, "leftovers", "Leftover Proton prefix (App ID %s)" % d,
                         "No installed game or shortcut uses this prefix. It may still hold save files for a game without "
                         "Steam Cloud saves. Delete it if you're done with that game, or move it to the SD card to keep it.",
                         "review", ["delete", "move"], group="Proton prefixes",
                         sub="Look up the ID on steamdb.info to see which game it was.")
            else:
                self.add(p, "prefix", "Proton prefix: " + d,
                         "A Proton prefix with a custom name, probably made by a tool. Left alone.", "keep")

        if linked:
            names = sorted(linked, key=str.lower)
            self.add(cd, "prefix", "%d Proton prefixes kept on the SD card" % len(names),
                     "For these, only a small link is stored on internal storage; the prefix itself is on the SD card "
                     "(Steam does this for games installed there). Nothing to do.", "moved", size=0,
                     sub=", ".join(names[:12]) + (" and %d more" % (len(names) - 12) if len(names) > 12 else ""))
            self.items[-1]["id"] = item_id(str(cd) + "#linked")

        # Shader caches
        sc = sa / "shadercache"
        for d in _ls(sc):
            p = sc / d
            if p.is_symlink() or not p.is_dir():
                continue
            size = idx.size(p)
            if size < MiB:
                continue
            nm = game_name(d)
            if nm and (d in games or d in shortcuts):
                self.add(p, "shader", "Shader cache: " + nm,
                         "Pre-built graphics data that stops stutter. Safe to delete; it rebuilds itself, so the game "
                         "may stutter for a bit the next time you play.", "safe", ["delete"])
            else:
                self.add(p, "shader", "Shader cache for an uninstalled game (ID %s)" % d,
                         "The game this cache belonged to isn't installed. Safe to delete.", "safe", ["delete"])

        # Custom Proton versions (compatibilitytools.d)
        ct = root / "compatibilitytools.d"
        used = si["tools_used"]
        for d in _ls(ct):
            p = ct / d
            if p.is_symlink() or not p.is_dir():
                continue
            size = idx.size(p)
            accounted += size
            names = proton_names(p)
            others = launcher_refs(p, names, self.launcher_texts)
            if others:
                self.add(p, "steam", "Custom Proton: %s (used by %s)" % (d, " and ".join(others)),
                         "A Proton version added by hand or with ProtonUp-Qt. %s is set to use it for at least one game "
                         "(other launchers can use Steam's Proton versions), so it won't be offered for deletion."
                         % " and ".join(others), "keep")
            elif used is None:
                self.add(p, "steam", "Custom Proton: " + d,
                         "A Proton version added by hand or with ProtonUp-Qt. Steam's settings couldn't be read, so this "
                         "app can't tell whether a game uses it, so it won't offer to delete it.", "keep")
            elif set(names) & used:
                self.add(p, "steam", "Custom Proton: %s (in use)" % d,
                         "A Proton version added by hand or with ProtonUp-Qt. At least one game (or your default) is set "
                         "to use it.", "keep")
            else:
                self.add(p, "steam", "Custom Proton: %s (not used)" % d,
                         "A Proton version added by hand or with ProtonUp-Qt. No game is set to use it, so it's safe to "
                         "delete. You can install it again with ProtonUp-Qt.", "safe", ["delete"])

        logs = root / "logs"
        lsize = idx.size(logs)
        accounted += lsize
        if lsize >= 20 * MiB:
            self.add(logs, "steam", "Steam logs", "Steam's log files. Safe to clear; Steam starts new ones.", "safe", ["clear"])
        rest = max(0, idx.size(root) - accounted)
        self.add(root, "steam", "Steam client and its runtimes",
                 "Steam itself: the client, its built-in runtimes, downloads cache and settings. Needed to play: leave it alone.",
                 "keep", size=rest)
        self.items[-1]["id"] = item_id(str(root) + "#client")
        return prefix_total, shader_total

    # -- Flatpak
    def scan_flatpak(self, scope, store):
        idx = self.idx
        info = flatpak_install(store)
        if not hasattr(self, "fp_names"):
            self.fp_names = {}
        self.fp_names.update(info["names"])
        app_bytes = 0
        for key, a in info["apps"].items():
            fid = key[0]
            size = idx.size(os.path.join(store, "app", fid))
            app_bytes += size
            data = idx.size(HOME / ".var/app" / fid)
            self.add(os.path.join(store, "app", fid), "flatpak", info["names"][fid],
                     "A Flatpak app installed from Discover%s. If you don't use it, uninstall it in Discover; Flatpak then "
                     "removes it and its data folder can be cleaned up here." % (" (for this user only)" if scope == "user" else ""),
                     "info", sub="Flatpak ID: %s%s" % (fid, ("  ·  its data: " + human(data)) if data else ""))
        for rkey, r in info["runtimes"].items():
            size = idx.size(r["root"])
            if size < MiB:
                continue
            users = info["users"].get(rkey)
            if rkey in info["used"]:
                sub = ("Used by: " + ", ".join(sorted(users))) if users else "Add-on needed by an installed app or runtime"
                self.add(r["root"], "flatpak", "Runtime: %s %s" % (rkey[0], rkey[2]),
                         "Shared libraries Flatpak apps run on. Flatpak installs and removes these by itself.", "keep", sub=sub)
            else:
                self.add(r["root"], "flatpak", "Runtime: %s %s (looks unused)" % (rkey[0], rkey[2]),
                         "No installed app seems to need this runtime anymore. Remove unused runtimes with the "
                         "'flatpak uninstall --unused' command shown at the top of the Move and clean tab; Flatpak "
                         "double-checks and asks before removing anything.", "review",
                         sub="Usually left behind after an app update or uninstall")
        shared = max(0, idx.size(store) - app_bytes - sum(idx.size(r["root"]) for r in info["runtimes"].values()))
        if shared > 50 * MiB:
            self.add(os.path.join(store, "repo"), "flatpak", "Flatpak shared storage",
                     "Flatpak's internal store of files, shared between apps and runtimes. Managed by Flatpak.", "keep",
                     size=shared)
        return info

    # -- Big files and AppImages
    def scan_big_files(self):
        skip = {str(HOME / p) for p in (".local/share/Steam", ".var", ".cache", ".local/share/flatpak",
                                         ".local/share/distrobox-homes", ".local/share/containers", ".steam",
                                         ".local/share/Trash", "Games", "Emulation", ".xlcore")}
        seen = set()

        def consider(path, st, appimage):
            if path in seen:
                return
            seen.add(path)
            name = os.path.basename(path)
            size = st.st_blocks * 512
            if appimage:
                note = ""
                if os.path.relpath(path, HOME).startswith("Applications/"):
                    note = "Tools like EmuDeck may put an updated version back on internal storage when they update it."
                self.add(path, "files", "App: " + re.sub(r"\.appimage$", "", name, flags=re.I),
                         "An AppImage program file. It can move to the SD card; a link is left in its old place, so "
                         "shortcuts that point to it keep working.", "move", ["move"], kind="file", size=size,
                         group="Apps", sub=note)
            else:
                self.add(path, "files", name,
                         "A large file in your folders. It can move to the SD card; a link is left behind so it still "
                         "opens from the old place.", "move", ["move"], kind="file", size=size, group="Files")

        stack = [(str(HOME), 0)]
        while stack:
            d, depth = stack.pop()
            try:
                it = os.scandir(d)
            except OSError:
                continue
            with it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        if e.path in skip or depth >= 3 or (depth == 0 and e.name.startswith(".") and e.name != ".local"):
                            continue
                        stack.append((e.path, depth + 1))
                    elif stat.S_ISREG(st.st_mode):
                        is_app = e.name.lower().endswith(".appimage")
                        top = os.path.relpath(e.path, HOME).split("/")[0]
                        size = st.st_blocks * 512
                        if is_app and size >= 20 * MiB:
                            consider(e.path, st, True)
                        elif top in USER_DIRS and size >= 50 * MiB:
                            consider(e.path, st, False)


# ----------------------------------------------------------------- storage map (drill-down view)
#
# Read-only. Built from the scan's size index, so opening a level costs a folder listing at most.
# Any delete or move still goes through the scan's items and check_allowed.

STEAM_LABELS = {
    "steamapps": ("Steam games and game data", "Installed games, Proton prefixes, shader caches and downloads."),
    "steamapps/common": ("Installed games and Steam tools", "One folder per game or Steam tool installed on this drive."),
    "steamapps/compatdata": ("Proton prefixes", "A small Windows setup per Windows game ('fake C: drive'). Can hold saves."),
    "steamapps/shadercache": ("Shader caches", "Pre-built graphics data per game. Rebuilds itself if deleted."),
    "steamapps/workshop": ("Workshop mods", "Mods and maps you subscribed to in the Steam Workshop."),
    "steamapps/downloading": ("Unfinished downloads", "Game updates Steam is downloading or has paused."),
    "steamapps/temp": ("Steam temporary files", "Scratch space Steam uses while installing."),
    "steamapps/sourcemods": ("Source engine mods", "Mods for older Valve games."),
    "ubuntu12_32": ("Steam client parts (32-bit)", "Part of the Steam app itself."),
    "ubuntu12_64": ("Steam client parts (64-bit)", "Part of the Steam app itself."),
    "steamrt64": ("Steam runtime", "The libraries the Steam app runs on."),
    "steamrt32": ("Steam runtime (32-bit)", "The libraries the Steam app runs on."),
    "package": ("Steam client update files", "Downloaded Steam updates. Steam manages these itself."),
    "appcache": ("Steam's cached library info", "Store, library and artwork info Steam keeps so it starts faster."),
    "config": ("Steam settings", "Steam's own settings, including which Proton each game uses."),
    "userdata": ("Your Steam account data", "Per-game settings, controller layouts, screenshots and your shortcuts."),
    "depotcache": ("Download bookkeeping", "Small files Steam uses to check downloads."),
    "logs": ("Steam logs", "Steam's log files."),
    "compatibilitytools.d": ("Custom Proton versions", "Proton versions added by hand or with ProtonUp-Qt / ProtonPlus."),
    "steamui": ("Steam's interface", "The look of Steam and Gaming Mode."),
    "clientui": ("Steam's interface (older parts)", "Part of the Steam app itself."),
    "controller_base": ("Controller configurations", "Steam Input layouts."),
    "linux32": ("Steam client libraries (32-bit)", "Part of the Steam app itself."),
    "linux64": ("Steam client libraries (64-bit)", "Part of the Steam app itself."),
    "bootstrap.tar.xz": ("Steam's repair package", "Steam keeps this to reinstall itself if something breaks."),
}

FLATPAK_LABELS = {
    "": ("Discover apps and runtimes", "Apps installed from the Discover store (Flatpak) and the shared runtimes they need. "
         "SteamOS keeps them on this drive, in /var/lib/flatpak."),
    "app": ("Apps", "One folder per app installed from Discover."),
    "runtime": ("Runtimes", "Shared libraries apps run on, plus graphics drivers and translations. Flatpak installs "
                "and removes these by itself."),
    "repo": ("Flatpak's shared file store", "Files Flatpak keeps once and shares between apps and runtimes."),
    "appstream": ("Store catalog", "App descriptions and icons for Discover."),
}

FLATPAK_PARTS = {
    "files": ("Program files", "The app or runtime itself."),
    "export": ("Menu entries and icons", "What the app shows in the app menu."),
    "deploy": ("Install info", "Flatpak's notes about this install."),
    "metadata": ("Install info", ""),
}

RUNTIME_NAMES = [
    (r"\.GL32\.", "32-bit graphics drivers"), (r"\.GL\.", "Graphics drivers"),
    (r"\.Debug$", "Debug files"), (r"\.ffmpeg", "Video and audio codecs"), (r"openh264", "Video codec (H.264)"),
    (r"^org\.freedesktop\.Platform$", "Freedesktop base runtime"), (r"^org\.kde\.Platform$", "KDE runtime"),
    (r"^org\.gnome\.Platform$", "GNOME runtime"), (r"^org\.winehq\.Wine", "Wine runtime"),
    (r"\.Compat\.i386", "32-bit support"), (r"^org\.freedesktop\.Sdk", "Developer tools (SDK)"),
    (r"^com\.valvesoftware\.Steam\.Utility", "Steam add-on"), (r"codecs-extra", "Extra video codecs"),
    (r"\.amd\.amf", "AMD video encoding"), (r"Gtk3theme|\.WaylandDecoration\.|KStyle", "App theme"),
]

HOME_LABELS = {
    ".local": ("Hidden app data (.local)", "Where apps and launchers keep their data and settings."),
    ".local/share": ("Shared app data", "Data that apps and launchers keep: Steam lives here, along with others."),
    ".local/state": ("App history and state", "Recent files, window positions and similar small things."),
    ".local/share/Steam": ("Steam", "The Steam app and everything it keeps on this drive."),
    ".steam": ("Links to Steam", "Shortcuts pointing at the Steam folder. Takes no real space."),
    ".var": ("Discover apps' data", "Each Discover (Flatpak) app's own settings, saves, logins, caches and downloads."),
    ".var/app": ("Discover apps' data", "One folder per Discover (Flatpak) app."),
    ".local/share/flatpak": ("Discover apps for this user only", "Flatpak apps installed just for you."),
    "Games/Heroic/Prefixes": ("Heroic's Windows setups (prefixes)", "One per Windows game in Heroic. Can hold saves."),
    "Games/Heroic": ("Heroic games", "Games and prefixes Heroic installed on this drive."),
}

VARAPP_SUB = {
    "cache": ("Cache", "Temporary files. Safe to clear with the app closed."),
    "config": ("Settings", "This app's settings (and for some launchers, their tools and game settings)."),
    "data": ("Data", "Saves, downloads, logins and other files this app keeps."),
    ".local": ("Data (.local)", "More files this app keeps."),
}

KEEP_APPS = {"org.libretro.RetroArch": "This holds your RetroArch saves, save states and settings. Keep it."}

HEROIC_SUB = {
    "config/heroic": ("Heroic's files", "Heroic's settings, downloaded tools and game settings."),
    "config/heroic/tools": ("Wine and Proton versions", "Compatibility tools Heroic downloaded. Remove unused ones in Heroic's Wine Manager."),
    "config/heroic/tools/proton": ("Proton versions", "Proton builds Heroic downloaded."),
    "config/heroic/tools/wine": ("Wine versions", "Wine builds Heroic downloaded."),
    "config/heroic/tools/runtimes": ("Runtimes", "Shared runtimes Heroic uses to run games."),
    "config/heroic/GamesConfig": ("Per-game settings", "Heroic's settings for each game."),
    "config/heroic/icons": ("Game icons", ""),
    "config/heroic/images-cache": ("Artwork cache", "Game artwork Heroic downloaded. Rebuilds itself."),
    "config/heroic/legendaryConfig": ("Epic Games data", "Heroic's Epic library info."),
    "config/heroic/gogdlConfig": ("GOG data", "Heroic's GOG library info."),
    "config/heroic/nileConfig": ("Amazon Games data", "Heroic's Amazon library info."),
}

SYSTEM_LABELS = {
    ".steamos": ("SteamOS data on this drive", "SteamOS keeps some of its own files here: logs, caches and system app data."),
    ".steamos/offload": ("SteamOS data on this drive", "System folders SteamOS moved here to save space on the system drive."),
    ".steamos/offload/var": ("System data", "Logs, caches and system app data."),
    ".steamos/offload/var/log": ("System logs", "SteamOS's logs. The system trims these itself."),
    ".steamos/offload/var/cache": ("System cache", "Package and other system caches. Managed by SteamOS."),
    ".steamos/offload/var/lib": ("System app data", "Data that system services keep."),
    ".steamos/offload/var/lib/flatpak": ("Discover apps", "The same folder as /var/lib/flatpak, counted under Discover apps."),
    ".steamos/offload/var/tmp": ("System temporary files", ""),
    "lost+found": ("File system repair folder", "Used by disk checks. Normally empty; this app can't look inside."),
    "swapfile": ("Swap file", "Extra memory space SteamOS uses when RAM fills up. Part of the system."),
}

TREE_MAX_CHILDREN = 60
TREE_PREVIEW = 14


class StorageTree:
    """Everything on the internal drive as nested blocks, from the scan's size index."""

    def __init__(self, sc):
        self.sc = sc
        self.idx = sc.idx
        self.cache = {}
        self.kids = {}
        for p, par in self.idx.parent.items():
            if par is not None:
                self.kids.setdefault(par, []).append(p)
        self.home = str(HOME)
        self.parent = str(HOME.parent) if sc.parent_walked else None
        self.store = sc.store
        self.user_store = str(HOME / ".local/share/flatpak")
        root = sc.steam_root
        self.steam = str(root) if root and is_within(root, HOME) else None
        self.names = getattr(sc, "fp_names", {})
        si = sc.si
        self.games = si["games"]
        self.shortcuts = si["shortcuts"]
        # What Steam itself counts on this drive: its installed apps (games and Steam tools).
        self.steam_dirs = []
        steam_counted = 0
        if self.steam:
            sa = os.path.join(self.steam, "steamapps")
            for g in self.games.values():
                if g["internal"] and g["installdir"]:
                    d = os.path.join(sa, "common", g["installdir"])
                    if d in self.idx.own:
                        self.steam_dirs.append(d)
                    steam_counted += g.get("size_on_disk") or self.idx.size(d)
            ws = os.path.join(sa, "workshop")
            if self.idx.size(ws) > 0:
                self.steam_dirs.append(ws)
            self.prefixes = os.path.join(sa, "compatdata")
            self.shaders = os.path.join(sa, "shadercache")
        self.steam_counted = steam_counted
        # Folders shown in their own place at the top, left out of "the rest" views.
        self.excl = set(self.steam_dirs)
        if self.steam:
            self.excl |= {self.steam, self.prefixes, self.shaders}
        self.excl |= {self.home + "/.var", self.user_store}
        self.excl = {e for e in self.excl if e in self.idx.own}

    # ---- helpers
    def size(self, p):
        return self.idx.total.get(p, 0)

    def excl_inside(self, p):
        """Bytes under p that are shown elsewhere (only the outermost of nested exclusions counts)."""
        inside = [e for e in self.excl if is_within(e, p)]
        return sum(self.size(e) for e in inside if not any(is_within(e, o) for o in inside))

    def node(self, nid, label, size, detail="", expandable=True, path=None, cat=None, tone=None):
        n = {"id": nid, "label": label, "size": size, "detail": detail, "expandable": expandable,
             "path": display_path(path) if path else "", "cat": cat, "tone": tone}
        it = self.sc.by_path.get(path) if path else None
        if it:
            n["safety"] = it["safety"]
            if it["actions"]:
                n["item"] = it["id"]
                n["actions"] = it["actions"]
        return n

    def describe(self, p):
        """Plain-English label and explanation for a real folder or file."""
        it = self.sc.by_path.get(p)
        name = os.path.basename(p)
        if self.parent and (p == self.parent or is_within(p, self.parent)) and not (p == self.home or is_within(p, self.home)):
            rel = os.path.relpath(p, self.parent)
            if rel in SYSTEM_LABELS:
                return SYSTEM_LABELS[rel]
            if self.store and rel.startswith(".steamos/offload/var/lib/flatpak/"):
                return name, "Counted under Discover apps."
        if self.store and (p == self.store or is_within(p, self.store)):
            rel = "" if p == self.store else os.path.relpath(p, self.store)
            parts = rel.split("/")
            if rel in FLATPAK_LABELS:
                return FLATPAK_LABELS[rel]
            if it:
                return it["label"], it["detail"] + (("  " + it["sub"]) if it.get("sub") else "")
            if parts[0] == "app" and len(parts) == 2:
                return self.names.get(name, name), "A Discover app. Uninstall it in Discover if you don't use it."
            if parts[0] == "runtime" and len(parts) == 2:
                return runtime_name(name, self.names), "Flatpak ID: " + name
            if parts[0] == "runtime" and len(parts) == 4:
                return "%s %s" % (runtime_name(parts[1], self.names), parts[3]), "Version %s of %s." % (parts[3], parts[1])
            if parts[0] in ("app", "runtime") and len(parts) == 3:
                return name, "Processor type folder."
            if parts[0] in ("app", "runtime") and len(parts) == 5:
                return "Installed version", "The version Flatpak has installed (an ID of the exact build)."
            if parts[0] in ("app", "runtime") and len(parts) == 6 and name in FLATPAK_PARTS:
                return FLATPAK_PARTS[name]
            return name, ""
        if self.steam and (p == self.steam or is_within(p, self.steam)):
            rel = "" if p == self.steam else os.path.relpath(p, self.steam)
            parts = rel.split("/")
            if rel == "":
                return HOME_LABELS[".local/share/Steam"]
            if it:
                return it["label"], it["detail"]
            if STEAM_LABELS.get(rel):
                return STEAM_LABELS[rel]
            if len(parts) == 3 and parts[:2] == ["steamapps", "common"]:
                for g in self.games.values():
                    if g["installdir"] == parts[2] and g["internal"]:
                        return g["name"], "Installed by Steam."
                return "Leftover folder: " + parts[2], "No installed Steam game or tool uses this folder."
            if len(parts) == 3 and parts[1] in ("compatdata", "shadercache"):
                gname = self.game_name(parts[2])
                kind = "Proton prefix" if parts[1] == "compatdata" else "Shader cache"
                return ("%s: %s" % (kind, gname)) if gname else ("%s (ID %s)" % (kind, parts[2])), ""
            if len(parts) == 4 and parts[1:3] == ["workshop", "content"]:
                gname = self.game_name(parts[3])
                return "Mods for " + (gname or "App " + parts[3]), "Workshop items for this game."
            if len(parts) >= 4 and parts[1] == "compatdata":
                sub = "/".join(parts[3:])
                pfx = {"pfx": ("Windows setup", "The prefix's C: drive and Windows settings."),
                       "pfx/drive_c": ("C: drive", "The fake Windows C: drive."),
                       "pfx/drive_c/users": ("Windows user folders", "Saves are often in here."),
                       "pfx/drive_c/users/steamuser": ("Windows user folder", "Saves are often in Documents or AppData in here."),
                       "pfx/drive_c/windows": ("Windows system files", "Made by Proton. Rebuilt if the prefix is recreated."),
                       "pfx/drive_c/Program Files": ("Program Files", "Programs installed into this prefix."),
                       "pfx/drive_c/Program Files (x86)": ("Program Files (x86)", "Programs installed into this prefix.")}
                if sub in pfx:
                    return pfx[sub]
            return name, ""
        if p == self.home:
            return "Your home folder", "Your own folder, where apps and launchers keep their files."
        if is_within(p, self.home):
            rel = os.path.relpath(p, self.home)
            parts = rel.split("/")
            if len(parts) >= 3 and parts[:2] == [".var", "app"]:
                fid = parts[2]
                nm = self.names.get(fid, fid)
                sub = "/".join(parts[3:])
                if fid == "com.heroicgameslauncher.hgl" and sub in HEROIC_SUB:
                    return HEROIC_SUB[sub]
                if len(parts) == 3:
                    keep = KEEP_APPS.get(fid)
                    if keep:
                        return nm + " (data)", keep
                    if it:
                        return it["label"], it["detail"]
                    return nm + " (data)", "Settings, saves, logins and downloads for %s." % nm
                if len(parts) == 4 and parts[3] in VARAPP_SUB:
                    if parts[3] == "data" and fid in KEEP_APPS:
                        return "Data (your saves)", KEEP_APPS[fid]
                    return VARAPP_SUB[parts[3]]
            if rel in HOME_LABELS:
                return HOME_LABELS[rel]
            if it:
                return it["label"], it["detail"]
            for krel, _sec, label, detail, _s, _a, _b in KNOWN_PATHS:
                if krel == rel:
                    return label, detail
            if rel in USER_DIRS:
                return "Your %s folder" % rel, "Files you saved here."
            if len(parts) == 1 and name.startswith("."):
                return name, "A hidden folder an app or tool made for its files."
        return name, ""

    def game_name(self, aid):
        if aid in self.games:
            return self.games[aid]["name"]
        return self.shortcuts.get(aid)

    def dir_node(self, p, filtered=False, cat=None):
        size = self.size(p) - (self.excl_inside(p) if filtered else 0)
        has_excl = filtered and any(is_within(e, p) for e in self.excl)
        label, detail = self.describe(p)
        tone = "keep" if any(p.endswith("/" + k) for k in KEEP_APPS) else None
        return self.node(("f:" if has_excl else "d:") + p, label, size, detail, bool(self.kids.get(p)) or self._has_files(p),
                         path=p, cat=cat, tone=tone)

    def _has_files(self, p):
        return self.idx.own.get(p, 0) > 8192

    def file_node(self, p, size):
        label, detail = self.describe(p)
        if label == os.path.basename(p) and not detail:
            detail = "A file."
        return self.node("file:" + p, label, size, detail, False, path=p)

    # ---- levels
    def top(self):
        sc = self.sc
        used = sc.fs["used"]
        steam_games = sum(self.size(d) for d in self.steam_dirs)
        kids = []
        if self.store:
            kids.append(self.dir_node(self.store, cat="flatpak"))
        if os.path.isdir(self.user_store) and self.size(self.user_store):
            kids.append(self.dir_node(self.user_store, cat="flatpak"))
        var = self.home + "/.var"
        if var in self.idx.own:
            n = self.dir_node(var, cat="appdata")
            kids.append(n)
        if self.steam:
            n = self.dir_node(self.steam, filtered=True, cat="steam")
            n["label"], n["detail"] = "Steam app and its runtimes", (
                "The Steam client, its runtimes, settings, update files and downloads. Steam doesn't count its own "
                "files as games.")
            kids.append(n)
            for p, label, detail, cat in (
                    (self.prefixes, "Proton prefixes", "A small Windows setup per Windows game, even for games on the SD "
                     "card. Can hold saves. Steam doesn't count these as games.", "prefix"),
                    (self.shaders, "Shader caches", "Pre-built graphics data per game, even for games on the SD card. "
                     "Rebuilds itself if deleted.", "shader")):
                if p in self.idx.own:
                    n = self.dir_node(p, cat=cat)
                    n["label"], n["detail"] = label, detail
                    kids.append(n)
        n = self.dir_node(self.home, filtered=True, cat="home")
        n["label"], n["detail"] = "Other things in your home folder", (
            "Launchers, emulators, tools, caches and your own files that aren't in the groups above.")
        kids.append(n)
        if self.parent:
            swap = os.path.join(self.parent, "swapfile")
            try:
                st = os.lstat(swap)
                if stat.S_ISREG(st.st_mode):
                    n = self.file_node(swap, st.st_blocks * 512)
                    n["cat"] = "system"
                    kids.append(n)
            except OSError:
                pass
            sysd = os.path.join(self.parent, ".steamos")
            if sysd in self.idx.own:
                kids.append(self.dir_node(sysd, cat="system"))
        counted = steam_games + sum(k["size"] for k in kids)
        rest = max(0, used - counted)
        kids.append(self.node("reserved", "Reserved and unreadable", rest,
                              "File system bookkeeping, plus system folders this app isn't allowed to look inside. "
                              "Managed by SteamOS.", False, cat="system"))
        kids = [k for k in kids if k["size"] > 0]
        kids.sort(key=lambda k: -k["size"])
        non_steam = sum(k["size"] for k in kids)
        games = self.node("steam-games", "Steam games and tools", steam_games,
                          "What Steam counts on this drive: games and Steam tools (like Proton and the Steam Linux "
                          "Runtime) it installed here. Steam reports %s for these." % human(self.steam_counted),
                          bool(self.steam_dirs), cat="games")
        other = self.node("non-steam", "Everything else (\"non-Steam\" in Gaming Mode)", non_steam,
                          "Gaming Mode's storage screen lumps all of this together as non-Steam: Discover apps, "
                          "Steam's own app and its prefixes and caches, other launchers, the swap file and SteamOS data.",
                          True, cat="other")
        self.cache["non-steam"] = kids
        return [n for n in (other, games) if n["size"] > 0]

    def children(self, nid):
        if nid in self.cache:
            return self.cache[nid]
        if nid == "root":
            kids = self.top()
        elif nid == "non-steam":
            self.top()
            kids = self.cache["non-steam"]
        elif nid == "steam-games":
            kids = [self.dir_node(d) for d in self.steam_dirs]
        elif nid.startswith("d:") or nid.startswith("f:"):
            p = nid[2:]
            if p not in self.idx.own:
                raise KeyError(nid)
            kids = self.list_dir(p, nid.startswith("f:"))
        else:
            raise KeyError(nid)
        kids = [k for k in kids if k["size"] > 0]
        kids.sort(key=lambda k: -k["size"])
        if len(kids) == 1 and kids[0]["expandable"] and kids[0]["id"][:2] in ("d:", "f:"):
            kids = self.children(kids[0]["id"])  # skip folders that only hold one folder
        if len(kids) > TREE_MAX_CHILDREN:
            rest = kids[TREE_MAX_CHILDREN - 1:]
            kids = kids[:TREE_MAX_CHILDREN - 1] + [self.node("more:" + nid, "%d smaller items" % len(rest),
                                                             sum(k["size"] for k in rest), "Each is small.", False)]
        self.cache[nid] = kids
        return kids

    def list_dir(self, p, filtered):
        kids = []
        for c in self.kids.get(p, []):
            if filtered and c in self.excl:
                continue
            kids.append(self.dir_node(c, filtered))
        # Files directly inside: their sizes come from the folder itself (the index only keeps folders).
        files_total = 0
        listed = []
        try:
            with os.scandir(p) as it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                        listed.append((e.path, st.st_blocks * 512))
            own_dir = os.lstat(p).st_blocks * 512
        except OSError:
            own_dir = 0
        listed.sort(key=lambda x: -x[1])
        small = 0
        nsmall = 0
        for fp, sz in listed:
            files_total += sz
            if sz >= MiB or len(kids) < 20:
                kids.append(self.file_node(fp, sz))
            else:
                small += sz
                nsmall += 1
        if small:
            kids.append(self.node("files:" + p, "%d small files" % nsmall, small, "Files under 1 MB each.", False))
        shared = self.idx.own.get(p, 0) - own_dir - files_total
        if shared >= MiB:
            kids.append(self.node("shared:" + p, "Shared files", shared,
                                  "Files stored once on disk but listed in more than one place (hard links). "
                                  "Flatpak does this to save space.", False))
        return kids

    def view(self, nid):
        kids = self.children(nid)
        out = []
        for k in kids:
            k = dict(k)
            if k["expandable"]:
                try:
                    g = self.children(k["id"])
                    k["kids"] = [dict(x) for x in g[:TREE_PREVIEW]]
                    if not g:
                        k["expandable"] = False
                except KeyError:
                    k["expandable"] = False
            out.append(k)
        fs = self.sc.fs
        return {"id": nid, "children": out, "size": sum(k["size"] for k in kids), "used": fs["used"], "total": fs["total"],
                "free": fs["free"], "steam_counted": self.steam_counted, "non_steam_estimate": max(0, fs["used"] - self.steam_counted)}


def runtime_name(fid, names=None):
    if fid.endswith(".Locale"):
        base = fid[:-len(".Locale")]
        return "Translations for " + ((names or {}).get(base) or runtime_name(base))
    for pat, name in RUNTIME_NAMES:
        if re.search(pat, fid):
            return name
    return fid


def tree_view(nid):
    sc = SCANNER[0]
    if not sc:
        return None
    with sc.tree_lock:
        if sc.tree is None:
            sc.tree = StorageTree(sc)
        return sc.tree.view(nid)


# ----------------------------------------------------------------- jobs (move / delete)


class JobError(Exception):
    pass


STATE_LOCK = threading.Lock()
STATE = {"scan": None, "scanning": False, "scan_files": 0, "scan_error": None, "job": None, "last_result": None,
         "target": None}
LAST_SEEN = [time.time()]


def load_history():
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def save_history(h):
    atomic_write_json(HISTORY_FILE, h)


def open_paths():
    """Every file currently open, mapped or used as working folder by this user's processes."""
    uid = os.getuid()
    me = os.getpid()
    result = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == me:
            continue
        base = "/proc/" + pid
        try:
            if os.stat(base).st_uid != uid:
                continue
        except OSError:
            continue
        comm = (read_text(base + "/comm") or "?").strip()
        paths = []
        for ln in ("cwd", "exe"):
            try:
                paths.append(os.readlink(base + "/" + ln))
            except OSError:
                pass
        try:
            for fd in os.listdir(base + "/fd"):
                try:
                    paths.append(os.readlink(base + "/fd/" + fd))
                except OSError:
                    pass
        except OSError:
            pass
        maps = read_text(base + "/maps") or ""
        for line in maps.splitlines():
            i = line.find(" /")
            if i != -1:
                paths.append(line[i + 1:].strip())
        for p in paths:
            if p.startswith("/"):
                result.append((p.replace(" (deleted)", ""), comm))
    return result


def users_of(path, opened):
    real = os.path.realpath(path)
    cands = {str(path).rstrip("/"), real.rstrip("/")}
    names = set()
    for p, comm in opened:
        for c in cands:
            if p == c or p.startswith(c + "/"):
                names.add(comm)
    return sorted(names)


def remove_path(path):
    """Delete a file, link or folder (not following links). Returns list of errors."""
    errors = []
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return errors
    if stat.S_ISDIR(st.st_mode):
        def onerr(func, p, exc):
            # Make read-only folders writable and retry once.
            try:
                os.chmod(os.path.dirname(p), 0o700)
                os.chmod(p, 0o700) if os.path.isdir(p) and not os.path.islink(p) else None
                func(p)
            except OSError as e:
                errors.append("%s: %s" % (p, e.strerror))
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=onerr)
        else:
            shutil.rmtree(path, onerror=onerr)
    else:
        try:
            os.unlink(path)
        except OSError as e:
            errors.append("%s: %s" % (path, e.strerror))
    return errors


def _evict(path):
    """Flush a copied file to the card and drop it from memory, so verification reads the card itself."""
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
            if hasattr(os, "posix_fadvise"):
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
    except OSError:
        pass


def copy_any(src, dst, job):
    st = os.lstat(src)
    if stat.S_ISREG(st.st_mode):
        shutil.copy2(src, dst, follow_symlinks=False)
        _evict(dst)
        job["done"] += st.st_size
        return
    if not stat.S_ISDIR(st.st_mode):
        raise JobError("Only folders and regular files can be moved.")
    os.mkdir(dst, 0o700)
    for root, dirs, files in os.walk(src, followlinks=False):
        rel = os.path.relpath(root, src)
        troot = dst if rel == "." else os.path.join(dst, rel)
        for name in dirs + files:
            s = os.path.join(root, name)
            t = os.path.join(troot, name)
            s_st = os.lstat(s)
            if stat.S_ISLNK(s_st.st_mode):
                os.symlink(os.readlink(s), t)
            elif stat.S_ISDIR(s_st.st_mode):
                os.mkdir(t, 0o700)
            elif stat.S_ISREG(s_st.st_mode):
                shutil.copy2(s, t, follow_symlinks=False)
                _evict(t)
                job["done"] += s_st.st_size
                job["detail"] = os.path.relpath(s, src)
            else:
                raise JobError("It contains a special file that can't be copied safely: " + os.path.relpath(s, src))
    # Folder permissions and dates last, deepest first, so read-only folders don't block the copy.
    for root, dirs, files in os.walk(src, topdown=False, followlinks=False):
        for name in dirs:
            s = os.path.join(root, name)
            if not os.path.islink(s):
                rel = os.path.relpath(s, src)
                shutil.copystat(s, os.path.join(dst, rel), follow_symlinks=False)
    shutil.copystat(src, dst, follow_symlinks=False)
    try:
        os.sync()
    except AttributeError:
        pass


def same_content(a, b, job):
    with open(a, "rb") as fa, open(b, "rb") as fb:
        while True:
            x = fa.read(MiB)
            y = fb.read(MiB)
            if x != y:
                return False
            if not x:
                return True
            job["done"] += len(x)


def verify_copy(src, dst, job):
    s_st, d_st = os.lstat(src), os.lstat(dst)
    if stat.S_IFMT(s_st.st_mode) != stat.S_IFMT(d_st.st_mode):
        raise JobError("The copy doesn't match the original (type differs).")
    if stat.S_ISREG(s_st.st_mode):
        if s_st.st_size != d_st.st_size or not same_content(src, dst, job):
            raise JobError("The copy doesn't match the original.")
        return 1
    count = 0
    for root, dirs, files in os.walk(src, followlinks=False):
        rel = os.path.relpath(root, src)
        troot = dst if rel == "." else os.path.join(dst, rel)
        for name in dirs + files:
            s = os.path.join(root, name)
            t = os.path.join(troot, name)
            try:
                a, b = os.lstat(s), os.lstat(t)
            except OSError:
                raise JobError("Missing from the copy: " + os.path.relpath(s, src))
            if stat.S_IFMT(a.st_mode) != stat.S_IFMT(b.st_mode):
                raise JobError("Type differs in the copy: " + os.path.relpath(s, src))
            if stat.S_ISLNK(a.st_mode):
                if os.readlink(s) != os.readlink(t):
                    raise JobError("A link differs in the copy: " + os.path.relpath(s, src))
            elif stat.S_ISREG(a.st_mode):
                job["detail"] = os.path.relpath(s, src)
                if a.st_size != b.st_size or not same_content(s, t, job):
                    raise JobError("A file differs in the copy: " + os.path.relpath(s, src))
            count += 1
    dcount = sum(len(d) + len(f) for _, d, f in os.walk(dst, followlinks=False))
    if dcount != count:
        raise JobError("The copy has a different number of files (%d vs %d)." % (dcount, count))
    return count


def tree_bytes(path):
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        return st.st_size
    total = 0
    for root, dirs, files in os.walk(path, followlinks=False):
        for f in files:
            try:
                s = os.lstat(os.path.join(root, f))
                if stat.S_ISREG(s.st_mode):
                    total += s.st_size
            except OSError:
                pass
    return total


# ----------------------------------------------------------------- hard safety guard
#
# The scanner decides what to *offer*. This guard runs again, from scratch, right before
# anything is moved or deleted, and refuses anything that isn't on a short allowlist.
# It never trusts the page or the earlier scan.

# Folders that must never be deleted, cleared or moved themselves (and nothing that contains them).
PROTECTED = [
    "", ".local", ".local/share", ".local/state", ".local/bin", ".config", ".steam", ".var", ".var/app",
    ".local/share/Steam", ".local/share/flatpak", ".local/share/applications", ".local/share/icons",
    ".local/share/kwalletd", ".local/share/keyrings", ".ssh", ".gnupg", ".pki", ".mozilla", ".pulse",
    "Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music", "Templates", "Public",
    "Applications", "Games", "Emulation", "Projects",
]


class Refused(JobError):
    pass


def _links_between(base, path):
    """True if any folder between base and path's parent is a link (so the real target could be elsewhere)."""
    rel = os.path.relpath(os.path.dirname(path), base)
    if rel == ".":
        return False
    if rel == ".." or rel.startswith("../"):
        return True
    cur = base
    for part in rel.split(os.sep):
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            return True
    return False


def installed_flatpak_ids():
    """IDs of installed Flatpak apps, or None if no Flatpak store can be read."""
    ids = set()
    found = False
    try:
        home_dev = os.stat(HOME).st_dev
    except OSError:
        return None
    for store in (find_flatpak_store(home_dev), str(HOME / ".local/share/flatpak")):
        if store and os.path.isdir(os.path.join(store, "app")):
            found = True
            ids |= set(_ls(os.path.join(store, "app")))
    return ids if found else None


def check_allowed(action, path):
    """Raise Refused unless this exact action on this exact path is on the allowlist."""
    _check_allowed_base(action, path)
    if action == "delete" and needs_save_check(action, path):
        others = launcher_refs(path)
        if others:
            raise Refused("Blocked: %s's settings point at this folder, so deleting it could break a game there."
                          % " and ".join(others))


def _check_allowed_base(action, path):
    p = os.path.abspath(str(path))
    home = os.path.abspath(str(HOME))
    if action not in ("move", "delete", "clear"):
        raise Refused("Unknown action.")
    if not is_within(p, home):
        raise Refused("Blocked: it's outside your home folder.")
    if os.path.islink(p) or not os.path.lexists(p):
        raise Refused("Blocked: it's a link or no longer exists. Rescan and try again.")
    if _links_between(home, p):
        raise Refused("Blocked: the path goes through a link, so the real location can't be confirmed.")
    rel = os.path.relpath(p, home)
    for prot in PROTECTED:
        if rel == prot or (prot and prot.startswith(rel + "/")):
            raise Refused("Blocked: %s is a core folder and is never touched." % display_path(p))
    is_dir = os.path.isdir(p)

    steam = find_steam_root()
    if steam and (os.path.abspath(str(steam)) == p or is_within(p, steam)):
        srel = os.path.relpath(p, str(steam))
        parts = srel.split("/")
        si = steam_info(steam)
        if action == "clear" and srel == "logs":
            return
        if action == "delete" and len(parts) == 3 and parts[:2] == ["steamapps", "shadercache"] and is_dir:
            return
        if len(parts) == 3 and parts[:2] == ["steamapps", "compatdata"] and parts[2].isdigit() and is_dir:
            aid = parts[2]
            if aid in si["games"]:
                raise Refused("Blocked: this prefix belongs to an installed Steam game.")
            if action == "move":
                return  # a shortcut's prefix, or a leftover one (installed games were refused above)
            if action == "delete" and aid not in si["shortcuts"]:
                return
            raise Refused("Blocked: this prefix belongs to one of your non-Steam shortcuts.")
        if action == "delete" and len(parts) == 3 and parts[:2] == ["steamapps", "common"] and is_dir:
            if any(g["installdir"] == parts[2] for g in si["games"].values() if g["internal"]):
                raise Refused("Blocked: an installed game or Steam tool uses this folder.")
            return
        if action == "delete" and len(parts) == 2 and parts[0] == "compatibilitytools.d" and is_dir:
            used = si["tools_used"]
            if used is None:
                raise Refused("Blocked: Steam's settings couldn't be read to confirm nothing uses it.")
            names = {parts[1]}
            vdf = ci_get(parse_vdf(read_text(os.path.join(p, "compatibilitytool.vdf"))), "compatibilitytools", "compat_tools")
            if isinstance(vdf, dict):
                names |= set(vdf.keys())
            if names & used:
                raise Refused("Blocked: a game is set to use this Proton version.")
            others = launcher_refs(p, proton_names(p))
            if others:
                raise Refused("Blocked: %s is set to use this Proton version." % " and ".join(others))
            return
        raise Refused("Blocked: only shader caches, leftover prefixes, unused custom Proton versions, leftover game "
                      "folders and logs inside Steam can be changed.")

    if action == "clear":
        if is_dir and (rel in (".cache", ".local/share/Trash", ".xlcore/patch") or re.fullmatch(r"\.var/app/[^/]+/cache", rel)):
            return
        raise Refused("Blocked: only cache, Trash and patch-download folders can be cleared.")
    if action == "delete":
        m = re.fullmatch(r"\.var/app/([^/]+)", rel)
        if m and is_dir:
            ids = installed_flatpak_ids()
            if ids is None:
                raise Refused("Blocked: the list of installed apps couldn't be read.")
            if m.group(1) in ids:
                raise Refused("Blocked: this app is still installed.")
            return
        raise Refused("Blocked: this can't be deleted with this app.")
    # move: single regular files only, in your own folders or AppImages
    try:
        st = os.lstat(p)
    except OSError:
        raise Refused("Blocked: it no longer exists.")
    top = rel.split("/")[0]
    if stat.S_ISREG(st.st_mode) and (top in USER_DIRS or p.lower().endswith(".appimage")) and not top.startswith("."):
        return
    raise Refused("Blocked: only your own files, AppImages and non-Steam shortcut prefixes can be moved.")


def valid_target(target_path):
    for t in find_targets():
        if t["path"] == target_path:
            return t
    return None


def do_move(entry, target, job):
    src = entry["path"]
    check_allowed("move", src)
    if not target["links"]:
        raise JobError("The SD card is formatted as %s, which can't hold the link this needs. Cards formatted by the "
                       "Steam Deck (ext4) work." % target["fstype"])
    job["phase"] = "Checking"
    busy = users_of(src, open_paths())
    if busy:
        raise JobError("It's in use by: %s. Close that program and try again." % ", ".join(busy))
    total = tree_bytes(src)
    free = fs_usage(target["path"])["free"]
    if free < total * 1.05 + 256 * MiB:
        raise JobError("Not enough free space on the SD card (needs %s, has %s)." % (human(total), human(free)))
    dest_dir = os.path.join(target["path"], MOVED_FOLDER, safe_name(entry["group"]))
    os.makedirs(dest_dir, exist_ok=True)
    base = safe_name(entry["name_hint"])
    dst = os.path.join(dest_dir, base)
    n = 2
    while os.path.lexists(dst):
        dst = os.path.join(dest_dir, "%s (%d)" % (base, n))
        n += 1
    job.update(phase="Copying to the SD card", done=0, total=total)
    try:
        copy_any(src, dst, job)
        job.update(phase="Checking the copy, file by file", done=0, total=total)
        verify_copy(src, dst, job)
    except BaseException:
        remove_path(dst)
        raise
    job.update(phase="Swapping in the link", detail="")
    try:
        check_allowed("move", src)
    except Refused:
        remove_path(dst)
        raise
    old = src + ".dsh-old"
    if os.path.lexists(old):
        remove_path(dst)
        raise JobError("A leftover from an earlier attempt is in the way: " + display_path(old))
    os.rename(src, old)
    try:
        os.symlink(dst, src)
        if os.path.realpath(src) != os.path.realpath(dst):
            raise JobError("The link didn't point where expected.")
    except BaseException:
        if os.path.islink(src):
            os.unlink(src)
        os.rename(old, src)
        remove_path(dst)
        raise
    hist = load_history()
    hist.append({"id": secrets.token_hex(6), "original": src, "moved_to": dst, "label": entry["label"],
                 "size": total, "kind": entry["kind"], "time": time.time()})
    save_history(hist)
    job["phase"] = "Removing the internal copy"
    errors = remove_path(old)
    if errors:
        return "Moved, but some of the old copy couldn't be removed: " + display_path(old)
    return "Moved %s to the SD card and left a link in its place." % human(total)


def do_move_back(hid, job):
    hist = load_history()
    entry = next((h for h in hist if h.get("id") == hid), None)
    if not entry:
        raise JobError("That move isn't in the log anymore.")
    src, dst = entry["original"], entry["moved_to"]
    if not is_within(src, HOME):
        raise JobError("The logged location isn't in your home folder.")
    if not any(is_within(dst, t["path"]) for t in find_targets()):
        raise JobError("The logged SD card location isn't on a connected SD card or drive, so it's left alone.")
    if _links_between(os.path.abspath(str(HOME)), os.path.abspath(src)):
        raise JobError("The logged location goes through a link, so it's left alone for safety.")
    if not (os.path.islink(src) and os.readlink(src) == dst):
        raise JobError("The link at %s has changed, so it's left alone for safety." % display_path(src))
    if not os.path.exists(dst):
        raise JobError("The moved copy isn't there. Is the SD card inserted?")
    job["phase"] = "Checking"
    busy = users_of(dst, open_paths())
    if busy:
        raise JobError("It's in use by: %s. Close that program and try again." % ", ".join(busy))
    total = tree_bytes(dst)
    free = fs_usage(os.path.dirname(src))["free"]
    if free < total * 1.05 + 512 * MiB:
        raise JobError("Not enough free internal space (needs %s, has %s)." % (human(total), human(free)))
    tmp = src + ".dsh-new"
    if os.path.lexists(tmp):
        raise JobError("A leftover from an earlier attempt is in the way: " + display_path(tmp))
    job.update(phase="Copying back to internal storage", done=0, total=total)
    try:
        copy_any(dst, tmp, job)
        job.update(phase="Checking the copy, file by file", done=0, total=total)
        verify_copy(dst, tmp, job)
    except BaseException:
        remove_path(tmp)
        raise
    job.update(phase="Swapping back", detail="")
    os.unlink(src)
    try:
        os.rename(tmp, src)
    except BaseException:
        os.symlink(dst, src)
        raise
    hist = [h for h in load_history() if h.get("id") != hid]
    save_history(hist)
    errors = remove_path(dst)
    if errors:
        return "Moved back, but the SD card copy couldn't be fully removed: " + dst
    return "Moved %s back to internal storage." % human(total)


def do_delete(entry, mode, job, saves_ok=False):
    path = entry["path"]
    check_allowed(mode, path)
    if not saves_ok and needs_save_check(mode, path) and save_hints(path):
        raise JobError("This may hold saved games, and that wasn't confirmed. Nothing was deleted.")
    job["phase"] = "Checking"
    opened = open_paths()
    before = fs_usage(HOME)["free"]
    skipped = []
    errors = []
    if mode == "delete":
        busy = users_of(path, opened)
        if busy:
            raise JobError("It's in use by: %s. Close that program and try again." % ", ".join(busy))
        job["phase"] = "Deleting"
        errors = remove_path(path)
    else:
        job["phase"] = "Clearing"
        for name in _ls(path):
            child = os.path.join(path, name)
            if users_of(child, opened):
                skipped.append(name)
                continue
            errors += remove_path(child)
    try:
        os.sync()
    except AttributeError:
        pass
    freed = max(0, fs_usage(HOME)["free"] - before)
    msg = "Freed %s." % human(freed)
    if skipped:
        msg += " Skipped %d item(s) that open programs are using." % len(skipped)
    if errors:
        msg += " %d item(s) couldn't be removed." % len(errors)
    return msg


def start_job(title, fn):
    with STATE_LOCK:
        if STATE["job"] and STATE["job"]["running"]:
            return False
        job = {"id": secrets.token_hex(4), "running": True, "title": title, "phase": "Starting", "done": 0, "total": 0, "detail": "",
               "error": None, "result": None}
        STATE["job"] = job

    def runner():
        try:
            job["result"] = fn(job)
        except JobError as e:
            job["error"] = str(e)
        except Exception as e:  # pragma: no cover - unexpected
            job["error"] = "Something went wrong: %s" % e
            traceback.print_exc()
        finally:
            job["running"] = False
            run_scan()

    threading.Thread(target=runner, daemon=True).start()
    return True


SCANNER = [None]


def run_scan(background=False):
    def work():
        with STATE_LOCK:
            if STATE["scanning"]:
                return
            STATE["scanning"] = True
            STATE["scan_files"] = 0
        try:
            sc = Scanner(progress=lambda n: STATE.__setitem__("scan_files", n))
            result = sc.run()
            SCANNER[0] = sc
            STATE["scan"] = result
            STATE["scan_error"] = None
            if not STATE["target"] or not any(t["path"] == STATE["target"] for t in result["targets"]):
                good = [t for t in result["targets"] if t["links"]] or result["targets"]
                STATE["target"] = good[0]["path"] if good else None
        except Exception as e:  # pragma: no cover
            traceback.print_exc()
            STATE["scan_error"] = str(e)
        finally:
            STATE["scanning"] = False

    if background:
        threading.Thread(target=work, daemon=True).start()
    else:
        work()


SETTINGS_FILE = DATA_DIR / "settings.json"
TERMS_VERSION = 1


def terms_accepted():
    try:
        return json.loads(SETTINGS_FILE.read_text()).get("accepted_terms") == TERMS_VERSION
    except (OSError, ValueError, AttributeError):
        return False


def accept_terms():
    atomic_write_json(SETTINGS_FILE, {"accepted_terms": TERMS_VERSION, "accepted_at": time.time()})


def live_storage():
    try:
        internal = fs_usage(HOME)
    except OSError:
        internal = None
    ext = [{"label": t["label"], "total": t["total"], "free": t["free"], "used": max(0, t["total"] - t["free"])}
           for t in find_targets()]
    return {"internal": internal, "external": ext}


def public_state():
    hist = load_history()
    for h in hist:
        h["original_display"] = display_path(h.get("original", ""))
        h["link_ok"] = os.path.islink(h.get("original", "")) and os.path.exists(h.get("moved_to", ""))
    return {"app": APP_NAME, "version": VERSION, "scan": STATE["scan"], "scanning": STATE["scanning"],
            "scan_files": STATE["scan_files"], "scan_error": STATE["scan_error"], "job": STATE["job"],
            "history": hist, "target": STATE["target"], "accepted": terms_accepted(), "storage": live_storage()}


def handle_action(body):
    iid = body.get("id")
    action = body.get("action")
    sc = SCANNER[0]
    entry = sc.actions.get(iid) if sc else None
    if not entry or action not in entry["actions"]:
        return 400, {"error": "That action isn't available for this item. Rescan and try again."}
    if not terms_accepted():
        return 403, {"error": "Please read and accept the notice first."}
    try:
        check_allowed(action, entry["path"])
    except Refused as e:
        return 400, {"error": str(e)}
    if action == "move":
        target = valid_target(body.get("target") or STATE["target"])
        if not target:
            return 400, {"error": "No SD card found to move to."}
        ok = start_job("Moving " + entry["label"], lambda job: do_move(entry, target, job))
    else:
        saves_ok = body.get("saves_ok") is True
        if needs_save_check(action, entry["path"]) and not saves_ok:
            h = save_hints(entry["path"])
            if h:
                return 409, {"error": "This may hold saved games.", "needs_save_ok": True, "saves": h,
                             "can_move": "move" in entry["actions"]}
        verb = "Clearing " if action == "clear" else "Deleting "
        ok = start_job(verb + entry["label"], lambda job: do_delete(entry, action, job, saves_ok))
    return (200, {"ok": True}) if ok else (409, {"error": "Another task is still running."})


# ----------------------------------------------------------------- web server

TOKEN = secrets.token_urlsafe(24)
PORT = [0]
SERVER = [None]


class Handler(BaseHTTPRequestHandler):
    server_version = "DeckStorageHelper"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass

    def _host_ok(self):
        return self.headers.get("Host", "") in ("127.0.0.1:%d" % PORT[0], "localhost:%d" % PORT[0])

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                         "connect-src 'self'; img-src data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(data)

    def _authed(self):
        tok = self.headers.get("X-DSH-Token", "")
        return secrets.compare_digest(tok, TOKEN)

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden"})
        path = urlparse(self.path).path
        if path == "/":
            return self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        if path == "/api/state":
            if not self._authed():
                return self._send(403, {"error": "forbidden"})
            LAST_SEEN[0] = time.time()
            return self._send(200, public_state())
        if path == "/api/tree":
            if not self._authed():
                return self._send(403, {"error": "forbidden"})
            LAST_SEEN[0] = time.time()
            q = parse_qs(urlparse(self.path).query)
            nid = (q.get("id") or ["root"])[0]
            try:
                view = tree_view(nid)
            except KeyError:
                return self._send(404, {"error": "That folder isn't in the last scan. Rescan and try again."})
            if view is None:
                return self._send(409, {"error": "The scan hasn't finished yet."})
            view["scan_time"] = STATE["scan"]["time"] if STATE["scan"] else None
            return self._send(200, view)
        if path == "/api/ping":
            return self._send(200 if self._authed() else 403, {"ok": self._authed()})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._host_ok() or not self._authed():
            return self._send(403, {"error": "forbidden"})
        origin = self.headers.get("Origin")
        if origin and origin not in ("http://127.0.0.1:%d" % PORT[0], "http://localhost:%d" % PORT[0]):
            return self._send(403, {"error": "forbidden"})
        LAST_SEEN[0] = time.time()
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(min(n, 65536)) or b"{}") if n else {}
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._send(400, {"error": "bad request"})
        path = urlparse(self.path).path
        if path == "/api/scan":
            run_scan(background=True)
            return self._send(200, {"ok": True})
        if path == "/api/action":
            code, res = handle_action(body)
            return self._send(code, res)
        if path == "/api/moveback":
            if not terms_accepted():
                return self._send(403, {"error": "Please read and accept the notice first."})
            hid = str(body.get("id", ""))
            ok = start_job("Moving back", lambda job: do_move_back(hid, job))
            return self._send(200 if ok else 409, {"ok": ok} if ok else {"error": "Another task is still running."})
        if path == "/api/accept":
            accept_terms()
            return self._send(200, {"ok": True})
        if path == "/api/target":
            t = valid_target(body.get("path"))
            if not t:
                return self._send(400, {"error": "unknown target"})
            STATE["target"] = t["path"]
            return self._send(200, {"ok": True})
        if path == "/api/quit":
            self._send(200, {"ok": True})
            threading.Thread(target=shutdown, daemon=True).start()
            return
        return self._send(404, {"error": "not found"})


# ----------------------------------------------------------------- app window
#
# The page opens in its own window using Qt's web view (part of KDE, so it ships with
# SteamOS). If that isn't available it falls back to the default browser.

WINDOW = [None]


def find_qml_runner():
    for name in ("qml6", "qml"):
        path = shutil.which(name)
        if path:
            return path
    for path in ("/usr/lib/qt6/bin/qml", "/usr/lib64/qt6/bin/qml"):
        if os.access(path, os.X_OK):
            return path
    return None


def start_window(url):
    """Start the app window. Returns the process, or None if no window could be shown."""
    qml = find_qml_runner()
    qml_file = Path(__file__).resolve().parent / "window.qml"
    if not qml or not qml_file.is_file():
        return None
    try:
        env = dict(os.environ)
        # The qml runner hands KDE its own Qt logo as the window icon; turning that off lets
        # KDE use our launcher's icon (deck-storage-helper.qml.desktop) instead.
        off = [x for x in env.get("QT_WAYLAND_DISABLED_INTERFACES", "").split(",") if x]
        env["QT_WAYLAND_DISABLED_INTERFACES"] = ",".join(off + ["xdg_toplevel_icon_manager_v1"])
        proc = subprocess.Popen([qml, "--quiet", str(qml_file), "--", url], env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return None
    t0 = time.time()
    while time.time() - t0 < 4:  # a missing Qt web module makes it exit straight away
        if proc.poll() is not None:
            return None
        time.sleep(0.2)
    return proc


def open_ui(url, own_lifecycle):
    """Show the page in the app window, or the browser as a fallback.

    With own_lifecycle, closing the window quits the helper (after any running task finishes)."""
    if os.environ.get("DSH_BROWSER") or "--browser" in sys.argv:
        webbrowser.open(url)
        return
    proc = start_window(url)
    if proc is None:
        webbrowser.open(url)
        return
    if not own_lifecycle:
        return
    WINDOW[0] = proc

    def wait_for_close():
        proc.wait()
        if WINDOW[0] is not proc:
            return
        WINDOW[0] = None
        while STATE["scanning"] or (STATE["job"] and STATE["job"]["running"]):
            time.sleep(1)  # never stop in the middle of a move or delete
        shutdown()

    threading.Thread(target=wait_for_close, daemon=True).start()


def close_window():
    proc = WINDOW[0]
    WINDOW[0] = None
    if proc and proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass


def shutdown():
    time.sleep(0.3)
    close_window()
    try:
        if INSTANCE_FILE.exists():
            data = json.loads(INSTANCE_FILE.read_text())
            if data.get("pid") == os.getpid():
                INSTANCE_FILE.unlink()
    except (OSError, ValueError):
        pass
    if SERVER[0]:
        SERVER[0].shutdown()


def watchdog():
    while True:
        time.sleep(30)
        job = STATE["job"]
        busy = STATE["scanning"] or (job and job["running"])
        if not busy and time.time() - LAST_SEEN[0] > IDLE_SECONDS:
            shutdown()
            return


def existing_instance():
    try:
        data = json.loads(INSTANCE_FILE.read_text())
        req = urllib.request.Request("http://127.0.0.1:%d/api/ping" % int(data["port"]),
                                     headers={"X-DSH-Token": data["token"]})
        with urllib.request.urlopen(req, timeout=2) as r:
            if json.loads(r.read()).get("ok"):
                return "http://127.0.0.1:%d/?t=%s" % (int(data["port"]), data["token"])
    except Exception:
        pass
    return None


def main(argv):
    if "--version" in argv:
        print(APP_NAME, VERSION)
        return 0
    if "--tree-json" in argv:
        sc = Scanner()
        sc.run()
        SCANNER[0] = sc
        nid = argv[argv.index("--tree-json") + 1] if len(argv) > argv.index("--tree-json") + 1 else "root"
        print(json.dumps(tree_view(nid), indent=1))
        return 0
    if "--scan-json" in argv:
        sc = Scanner()
        print(json.dumps(sc.run(), indent=1))
        return 0
    open_browser = "--no-browser" not in argv
    port = 0
    if "--port" in argv:
        port = int(argv[argv.index("--port") + 1])
    url = existing_instance()
    if url:
        print("Already running:", url.split("?")[0])
        if open_browser:
            open_ui(url, own_lifecycle=False)
        return 0
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    PORT[0] = srv.server_address[1]
    SERVER[0] = srv
    url = "http://127.0.0.1:%d/?t=%s" % (PORT[0], TOKEN)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(DATA_DIR, 0o700)
    atomic_write_json(INSTANCE_FILE, {"port": PORT[0], "token": TOKEN, "pid": os.getpid()})
    run_scan(background=True)
    threading.Thread(target=watchdog, daemon=True).start()
    print("%s %s running at http://127.0.0.1:%d (closes itself after %d idle minutes)"
          % (APP_NAME, VERSION, PORT[0], IDLE_SECONDS // 60))
    if open_browser:
        threading.Thread(target=open_ui, args=(url, True), daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        shutdown_cleanup()
    return 0


def shutdown_cleanup():
    try:
        data = json.loads(INSTANCE_FILE.read_text())
        if data.get("pid") == os.getpid():
            INSTANCE_FILE.unlink()
    except (OSError, ValueError):
        pass


def load_page():
    try:
        return (Path(__file__).resolve().parent / "page.html").read_text(encoding="utf-8")
    except OSError:
        return "<h1>page.html is missing</h1><p>Keep page.html next to deck_storage_helper.py.</p>"


PAGE = load_page()

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
