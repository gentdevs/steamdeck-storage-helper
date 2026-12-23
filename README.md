# Deck Storage Helper

**See what's really filling your Steam Deck's internal storage, in plain English, and safely clean it up or move it to your SD card.**

The built-in disk analyzer shows folder names like `compatdata/1245620`. Deck Storage Helper tells you *"Proton prefix: ELDEN RING. Can hold save files. Keep."* instead, and gives you one-click buttons for the things that are actually safe to clear or move.

Made for the 64 GB Steam Deck, useful on any Deck. Runs in Desktop Mode in its own app window. No terminal needed.

![What's using my storage](docs/screenshot-understand.png)

> [!WARNING]
> **Use at your own discretion.** This is a free, unofficial tool, not made by or affiliated with Valve. It is designed so it *cannot* delete or move anything your Deck needs (see [What it can never touch](#what-it-can-never-touch)), but **deleting is permanent** and you choose what to remove. Leftovers from uninstalled games can still hold save files for games without Steam Cloud, so back up anything you can't lose. Provided as is, with no warranty ([MIT license](LICENSE)).

---

## Install (no terminal needed)

About two minutes, all in Desktop Mode:

1. **Switch to Desktop Mode.** Press the **STEAM** button → **Power** → **Switch to Desktop**.
2. **Download the app.** In Firefox (or any browser) open this project's **[Releases page](../../releases/latest)** and click **`DeckStorageHelper-v….zip`** under *Assets*. It saves to **Downloads**.
3. **Extract it.** Open **Dolphin** (the folder icon in the taskbar) → **Downloads** → right-click the zip → **Extract** → **Extract archive here**.
4. **Double-click "Install Deck Storage Helper"** in the new **DeckStorageHelper** folder. If KDE asks whether to run it, choose **Execute** (or **Continue**).

   ![The extracted folder](docs/install-folder.png)

5. **Choose whether to open it now.** That's the install done.

   ![Installed](docs/install-done.png)

6. **Tidy up (optional).** It offers to move the zip and the folder to the Trash, since the app doesn't need them any more. Pick **Keep them** if you'd rather not.

   ![Move the download to the Trash?](docs/install-cleanup.png)

From then on, open **Deck Storage Helper** from its icon on your **Desktop** or from the app menu (bottom-left corner) under **Utilities**. The first time it opens, it shows a short notice about what it will and won't touch; tick the box and press **Continue**.

The app lives in your home folder, so it survives SteamOS updates. It uses only the Python that comes with SteamOS; nothing else is downloaded. **To update**, install a newer zip the same way: your settings and move history are kept.

**Gaming Mode:** it's a Desktop Mode app. It isn't added to your Steam library, and we haven't tested it from Gaming Mode, so switch to Desktop Mode to use it.

**To uninstall:** right-click **Deck Storage Helper** in the app menu → **Uninstall Deck Storage Helper**. You can also double-click **Uninstall Deck Storage Helper** in the downloaded folder. Anything you moved to the SD card stays there and keeps working.

<details>
<summary>Prefer the terminal?</summary>

```bash
git clone <this repository's URL> && cd steamdeck-storage-helper && sh install.sh
```
Uninstall with `sh uninstall.sh`.
</details>

## Using it

Double-click **Deck Storage Helper** on the Desktop (or find it in the app menu). It opens in its own window and scans for about 10 seconds. Close the window, or click **Quit**, when you're done.

The first time it opens you'll see the notice above; tick the box to continue. The header always shows how full your **internal storage** and **SD card** are, with a warning when internal storage passes 85%.

**Tab 1: What's using my storage.** One bar for the whole drive, split into easy categories, then every big folder with a name you can understand and a rating:

| Rating | Meaning |
|---|---|
| ✓ **Safe to clear** | Rebuilds itself or isn't needed: shader caches, app caches, unused custom Proton versions, Steam logs, Trash |
| → **Can move to SD** | Prefixes of non-Steam games (e.g. Battle.net, EA app), AppImages, big files |
| → **Move with Steam** | Games on internal storage. It tells you how to move them in Steam itself |
| ! **Check first** | Leftovers from uninstalled games and apps that might still hold saves |
| ■ **Keep** | Steam, runtimes, prefixes of installed games, system files. No buttons at all |

**Tab 2: Storage map.** Everything on internal storage as blocks sized by the space they take, with a table beside it. Click a block or a row to look inside (see [Storage map](#storage-map) below).

**Tab 3: Move & clean.** Buttons for the safe and movable items, a list of everything it moved with **Move back**, and the one Flatpak command for removing unused runtimes.

![Move & clean](docs/screenshot-manage.png)

## What it can never touch

These are hard rules in the code. The scan decides what to *offer*. Right before anything happens, a separate safety check runs again from scratch and refuses anything not on a short allowlist, even if the page were tampered with.

- **Nothing outside your home folder.** Never SteamOS system files, never as root.
- **Never Steam itself**: the client, `steamapps`, `userdata`, config, Steam Linux Runtimes, Proton versions a game uses.
- **Never installed games or their Proton prefixes** (where save data lives). Games are moved with Steam's own *Move install folder*, never by this app.
- **Never core folders**: `~/.config`, `~/.local`, `~/.var`, Flatpak's store, `Desktop`, `Documents`, `Downloads`, `Pictures`, `Videos`, `Music`, and anything else on its protected list. They can't be deleted or cleared, even partially.
- **Never your own files.** It can only *move* large files to the SD card (with **Move back**), never delete them.
- **Never anything that's in use.** If a program has a file open, the action is refused (or, when clearing a cache, that file is skipped).
- **Never through links.** Paths that pass through a link are refused, so it can't be tricked into acting somewhere else.
- **Never what another launcher uses.** Heroic, Lutris and Bottles can use Steam's Proton versions and install games anywhere. Their settings are read first, and anything they point at is never deleted.
- **Never saved games without a second warning.** Before deleting or clearing a folder, it looks inside for things that look like saves (Windows save folders in a prefix, save files, emulator saves and memory cards). If it finds any, a separate warning lists them and needs its own confirmation, and leftover prefixes can be moved to the SD card instead.

What it *can* delete is limited to: shader caches, Steam logs, app caches, Trash, the FFXIV launcher's patch downloads, custom Proton versions no game or launcher uses, and leftovers from games and apps that are no longer installed (the "Check first" ones need an extra confirmation tick).

**How a move works:** copy to the SD card → re-read every byte of the copy *from the card* and compare it with the original → only then replace the original with a link. If anything doesn't match, the copy is deleted and the original is untouched. Moves need an ext4 or btrfs card (what the Deck formats cards as). exFAT cards can't hold links, so it tells you instead.

## Privacy

- Runs only on your Deck. **No internet access, no accounts, no analytics, no update checks.** The page talks only to the helper on `127.0.0.1` (your Deck itself).
- The page is locked with a random key that changes every launch.
- The window uses Qt's web view, which is part of KDE and already on every Steam Deck. It keeps no browsing history or cookies. If it's ever missing, the app opens in your normal browser instead.
- It writes only small files in `~/.local/share/deck-storage-helper/` (readable only by you): the move log (so you can move things back), whether you accepted the notice, and a temporary file while it runs.

## Storage map

The **Storage map** tab shows everything on the Deck's internal drive as nested blocks, each sized by the space it takes, with a sortable table of the same items beside it. Click a block or a row to go one level deeper: Discover apps → each app and runtime, Steam → Proton prefixes and shader caches named by game, Heroic → its Wine and Proton versions, and so on. The breadcrumb or **Back** goes up again.

The top level splits what Steam counts as games from what Gaming Mode's storage screen calls **non-Steam**, so you can see what that number is made of: Discover apps, their data, Steam's own files, prefixes, shader caches, the swap file and SteamOS's own data. Looking is read-only; any delete or move buttons are the same guarded ones as in the other tabs.

![Storage map](docs/screenshot-map.jpg)

## For developers

One Python file using only the standard library (`deck_storage_helper.py`), the page (`page.html`), and a tiny Qt window file (`window.qml`).

```bash
python3 -m unittest discover -s tests -v   # builds a fake Deck in a temp folder; never touches your files
python3 deck_storage_helper.py --scan-json # print the scan without starting the page
python3 deck_storage_helper.py --tree-json root  # print one level of the storage map
python3 deck_storage_helper.py --browser   # open in the browser instead of the app window
python3 tools/build_release.py             # makes dist/DeckStorageHelper-v<version>.zip for a GitHub release
```

The tests include a check that the scanner and the safety guard always agree: every action the scanner offers passes the guard, and everything else (including Steam, home, config and installed-game prefixes) is refused.

## License

[MIT](LICENSE). Use at your own discretion.
