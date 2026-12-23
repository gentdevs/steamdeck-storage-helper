#!/usr/bin/env python3
"""Build dist/DeckStorageHelper-v<version>.zip for a GitHub release.

The zip holds one folder with the app and the double-click installers, with their
"executable" flag set so KDE can run them.
"""
import os
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# What a user sees after extracting: the two double-click files, the README and LICENSE, and an
# "app" folder with everything else, so the installer is easy to spot.
TOP_FILES = ["Install Deck Storage Helper.desktop", "Uninstall Deck Storage Helper.desktop", "README.md", "LICENSE"]
APP_FILES = ["install.sh", "uninstall.sh", "deck_storage_helper.py", "page.html", "window.qml"]
FILES = TOP_FILES + APP_FILES
EXECUTABLE = {"Install Deck Storage Helper.desktop", "Uninstall Deck Storage Helper.desktop", "install.sh",
              "uninstall.sh", "deck_storage_helper.py"}


def main():
    version = re.search(r'^VERSION = "([^"]+)"', (ROOT / "deck_storage_helper.py").read_text(), re.M).group(1)
    out = ROOT / "dist" / ("DeckStorageHelper-v%s.zip" % version)
    out.parent.mkdir(exist_ok=True)
    stamp = __import__("time").localtime()[:6]
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        d = zipfile.ZipInfo("DeckStorageHelper/", date_time=stamp)
        d.external_attr = (0o040755 << 16) | 0x10
        d.create_system = 3
        z.writestr(d, b"")
        d = zipfile.ZipInfo("DeckStorageHelper/app/", date_time=stamp)
        d.external_attr = (0o040755 << 16) | 0x10
        d.create_system = 3
        z.writestr(d, b"")
        for name in FILES:
            info = zipfile.ZipInfo("DeckStorageHelper/" + ("app/" if name in APP_FILES else "") + name, date_time=stamp)
            mode = 0o755 if name in EXECUTABLE else 0o644
            info.external_attr = (0o100000 | mode) << 16
            info.create_system = 3  # Unix, so the modes are honoured
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, (ROOT / name).read_bytes())
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
