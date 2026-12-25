"""Steam Game Adder: scan a folder for games and add them to Steam as non-Steam games.

Needs only Python 3.12+ on Windows. It goes online only to look for updates.
"""
import ctypes
import difflib
import hashlib
import itertools
import json
import math
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import winreg
import zlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

APP = "Steam Game Adder"
VERSION = "1.1.1"
UPDATE_REPO = "gruzzistaken/steam-game-adder"    # GitHub "owner/name"; empty turns updates off
UPDATE_FILE = "SteamGameAdder.pyw"
GITHUB_API = "https://api.github.com"
GITHUB = "https://github.com"
SETTINGS = Path(os.environ.get("APPDATA", Path.home())) / "SteamGameAdder" / "settings.json"

# --------------------------------------------------------------- shortcuts.vdf
# Maps are lists of [type, key, value], with text kept as raw bytes, so that
# everything Steam wrote goes back exactly as it was.

T_MAP, T_STR, T_INT, T_FLOAT, T_U64, T_END = 0, 1, 2, 3, 7, 8
FIXED = {T_INT: 4, T_FLOAT: 4, T_U64: 8}


class VdfError(Exception):
    pass


def vdf_parse(data):
    pos = 0

    def text():
        nonlocal pos
        end = data.find(b"\0", pos)
        if end < 0:
            raise VdfError("text without an end")
        out, pos = data[pos:end], end + 1
        return out

    def read_map():
        nonlocal pos
        items = []
        while True:
            if pos >= len(data):
                raise VdfError("file ends too early")
            kind = data[pos]
            pos += 1
            if kind == T_END:
                return items
            key = text()
            if kind == T_MAP:
                value = read_map()
            elif kind == T_STR:
                value = text()
            elif kind in FIXED:
                value = data[pos:pos + FIXED[kind]]
                if len(value) != FIXED[kind]:
                    raise VdfError("file ends too early")
                pos += FIXED[kind]
            else:
                raise VdfError(f"unknown field type {kind}")
            items.append([kind, key, value])

    root = read_map()
    if pos != len(data):
        raise VdfError("unexpected data at the end")
    return root


def vdf_dump(items):
    out = bytearray()
    for kind, key, value in items:
        out += bytes([kind]) + key + b"\0"
        if kind == T_MAP:
            out += vdf_dump(value)
        elif kind == T_STR:
            out += value + b"\0"
        else:
            out += value
    return bytes(out) + bytes([T_END])


def field(entry, name):
    for _, key, value in entry:
        if key.lower() == name.lower().encode():
            return value
    return None


def load_shortcuts(path):
    """Return (root, list of shortcut items). A missing file is an empty list."""
    data = path.read_bytes() if path.exists() else b""
    if not data:
        shortcuts = []
        return [[T_MAP, b"shortcuts", shortcuts]], shortcuts
    root = vdf_parse(data)
    if vdf_dump(root) != data:
        raise VdfError("the file could not be reproduced exactly")
    shortcuts = field(root, "shortcuts")
    if not isinstance(shortcuts, list):
        raise VdfError("no shortcuts list in the file")
    return root, shortcuts


def norm(path):
    return os.path.normcase(os.path.normpath(str(path).strip().strip('"')))


def existing_exes(path):
    _, shortcuts = load_shortcuts(path)
    found = set()
    for kind, _, entry in shortcuts:
        exe = field(entry, "exe") if kind == T_MAP else None
        if exe:
            found.add(norm(exe.decode("utf-8", "replace")))
    return found


def make_entry(name, exe, used_ids):
    quoted = f'"{exe}"'
    appid = zlib.crc32((quoted + name).encode("utf-8")) | 0x80000000
    while appid in used_ids:
        appid = ((appid + 1) & 0xFFFFFFFF) | 0x80000000
    used_ids.add(appid)

    def s(key, value=""):
        return [T_STR, key.encode(), value.encode("utf-8")]

    def i(key, value=0):
        return [T_INT, key.encode(), struct.pack("<I", value)]

    return [
        i("appid", appid), s("AppName", name), s("Exe", quoted),
        s("StartDir", os.path.join(os.path.dirname(exe), "")), s("icon"),
        s("ShortcutPath"), s("LaunchOptions"), i("IsHidden"),
        i("AllowDesktopConfig", 1), i("AllowOverlay", 1), i("OpenVR"),
        i("Devkit"), s("DevkitGameID"), i("DevkitOverrideAppID"),
        i("LastPlayTime"), s("FlatpakAppID"), s("sortas"), [T_MAP, b"tags", []],
    ]


def add_shortcuts(path, games):
    """Append (name, exe) pairs. Returns (number added, backup path or None)."""
    root, shortcuts = load_shortcuts(path)
    have = existing_exes(path)
    used_ids, top = set(), -1
    for kind, key, entry in shortcuts:
        if key.isdigit():
            top = max(top, int(key))
        appid = field(entry, "appid") if kind == T_MAP else None
        if appid and len(appid) == 4:
            used_ids.add(struct.unpack("<I", appid)[0])
    added = 0
    for name, exe in games:
        if norm(exe) in have:
            continue
        have.add(norm(exe))
        top += 1
        added += 1
        shortcuts.append([T_MAP, str(top).encode(), make_entry(name, exe, used_ids)])
    if not added:
        return 0, None

    data = vdf_dump(root)
    vdf_parse(data)
    backup = None
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = path.with_name(f"{path.name}.before-adder-{stamp}")
        shutil.copy2(path, backup)
    temp = path.with_name(path.name + ".adder-tmp")
    temp.write_bytes(data)
    os.replace(temp, path)
    return added, backup


# ------------------------------------------------------------------ collections
# Steam keeps library collections in a JSON file and syncs it with the account.
# Entries are written the way Steam ROM Manager writes its own: Steam merges
# them ("union-collections") at its next start. Only one entry is ever changed.

COLLECTION_NAME = "Non-Steam"
COLLECTION_ID = "steam-game-adder-non-steam"


def collections_path(config):
    folder = config / "cloudstorage"
    files = sorted(f for f in folder.glob("cloud-storage-namespace-*.json")
                   if re.fullmatch(r"cloud-storage-namespace-\d+\.json", f.name))
    for file in files:
        if b'"user-collections.' in file.read_bytes():
            return file
    first = folder / "cloud-storage-namespace-1.json"
    return first if first.exists() else None


def collection_value(item):
    """What a live collection entry holds, or None for anything else."""
    if not str(item[0]).startswith("user-collections.") or item[1].get("is_deleted"):
        return None
    try:
        value = json.loads(item[1].get("value") or "")
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def add_to_collection(shortcuts_file, exes):
    """Put these programs' entries in the collection. Steam must be closed.

    A new collection starts with every non-Steam game already in Steam.
    """
    config = shortcuts_file.parent
    path = collections_path(config)
    if not path:
        raise RuntimeError("Steam hasn't made its collections file yet.")
    original = path.read_bytes()
    items = json.loads(original)
    if (not isinstance(items, list)
            or not all(isinstance(i, list) and len(i) == 2 and isinstance(i[1], dict)
                       for i in items)):
        raise RuntimeError("Steam's collections file has an unknown format.")

    wanted, every = [], []
    exes = {norm(exe) for exe in exes}
    for kind, _, entry in load_shortcuts(shortcuts_file)[1]:
        appid = field(entry, "appid") if kind == T_MAP else None
        appid = struct.unpack("<I", appid)[0] if appid and len(appid) == 4 else 0
        if appid:
            every.append(appid)
            if norm((field(entry, "exe") or b"").decode("utf-8", "replace")) in exes:
                wanted.append(appid)

    key = f"user-collections.{COLLECTION_ID}"
    own = next((i for i in items if i[0] == key), None)
    target = own if own and collection_value(own) else None
    if not target:      # the user may have made one with this name
        for item in items:
            value = collection_value(item)
            if (value and "filterSpec" not in value
                    and str(value.get("name", "")).strip().lower() == COLLECTION_NAME.lower()):
                target = item
                break
    if target:
        value = collection_value(target)
    else:
        value = {"id": COLLECTION_ID, "name": COLLECTION_NAME, "added": [], "removed": []}
        wanted = every
        target = own
        if not target:
            target = [key, {}]
            items.append(target)
    have = value.get("added") or []
    new = [appid for appid in wanted if appid not in have]
    if not new:
        return 0
    value["added"] = have + new
    value["removed"] = [a for a in value.get("removed") or [] if a not in new]
    stamp = int(time.time())
    target[1] = {"key": target[0], "timestamp": stamp,
                 "value": json.dumps(value, separators=(",", ":"), ensure_ascii=False),
                 "version": str(stamp), "conflictResolutionMethod": "custom",
                 "strMethodId": "union-collections"}

    when = datetime.now().strftime("%Y%m%d-%H%M%S")
    (config / f"{path.name}.before-adder-{when}").write_bytes(original)
    temp = path.with_name(path.name + ".adder-tmp")
    temp.write_bytes(json.dumps(items, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    os.replace(temp, path)
    return len(new)


# ----------------------------------------------------------------------- Steam

def reg_value(subkey, name):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as key:
            return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return None


def steam_dir():
    path = reg_value(r"Software\Valve\Steam", "SteamPath")
    return Path(path) if path and Path(path).is_dir() else None


def steam_accounts(steam):
    """Accounts used on this PC as (id, name), the current one first."""
    active = reg_value(r"Software\Valve\Steam\ActiveProcess", "ActiveUser") or 0
    found = []
    base = steam / "userdata"
    for folder in base.iterdir() if base.is_dir() else []:
        if not folder.name.isdigit() or folder.name == "0":
            continue
        local = folder / "config" / "localconfig.vdf"
        name, changed = folder.name, 0
        if local.exists():
            changed = local.stat().st_mtime
            match = re.search(r'"PersonaName"\s+"([^"]*)"',
                              local.read_text("utf-8", "replace"))
            if match:
                name = match.group(1)
        found.append((folder.name == str(active), changed, folder.name, name))
    found.sort(reverse=True)
    return [(account, name) for _, _, account, name in found]


def shortcuts_path(steam, account):
    return steam / "userdata" / account / "config" / "shortcuts.vdf"


def steam_running():
    result = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq steam.exe", "/FO", "CSV", "/NH"],
        capture_output=True, text=True, errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        raise RuntimeError("Couldn't check whether Steam is running.")
    return "steam.exe" in result.stdout.lower()


def close_steam(steam, timeout=90):
    """Ask Steam to exit the normal way. Never forces it."""
    subprocess.Popen([str(steam / "steam.exe"), "-shutdown"])
    end = time.time() + timeout
    while time.time() < end:
        time.sleep(1)
        if not steam_running():
            time.sleep(1)
            return True
    return False


# -------------------------------------------------------------------- scanning

SKIP_DIRS = {"$recycle.bin", "system volume information", "steamapps",
             "node_modules", "__pycache__", ".git"}
HELPER_DIRS = re.compile(
    r"^(_*common_?redist|_*redist(ributables?)?|_*installers?|_*support|directx|"
    r"vc_?redist.*|dotnet.*|prerequisites|prereqs?|easyanticheat.*|battleye|"
    r"crashpad|crashreport.*|thirdparty)$", re.I)
HELPER_EXES = re.compile(
    r"^(unins(tall)?\w*|setup|install(er)?|vc_?redist.*|vcredist.*|dxsetup|dxwebsetup|"
    r"directx.*|dotnet.*|ndp\d.*|physx.*|oalinst|quicksfv|touchup|cleanup|"
    r"notification_helper|easyanticheat.*|start_protected_game_setup|beservice.*|"
    r"python(w)?|7z(a|g)?|ffmpeg|ffprobe|createdump|steamcmd|"
    r"dowser|crashpad.*|ue\w*prereq.*|cef\w*process.*)$"
    r"|crash_?(handler|report|sender|dump|pad)|bug_?report|web_?helper|sub_?process"
    r"|(^|[ _\-])(un)?install(er)?$|(^|[ _\-])setup$|setup$|redist", re.I)
SIDE_WORDS = re.compile(
    r"art ?book|comic|soundtrack|ost$|music|artand|wallpaper|toolkit|editor|config|"
    r"settings|server|benchmark|updater|patcher|modmanager|oculus|launcher|debug|tool",
    re.I)
GENERIC = {"bin", "bin32", "bin64", "binaries", "win", "win32", "win64", "x64", "x86",
           "windows", "windowsnoeditor", "release", "build", "game", "app", "system",
           "retail", "exe", "client", "data"}
NOT_GAME_FILES = {"desktop.ini", "thumbs.db", ".ds_store"}
# Files that can also lie around in a folder that only sorts games.
LOOSE_FILES = (".txt", ".nfo", ".md", ".pdf", ".rtf", ".doc", ".docx", ".html", ".htm",
               ".url", ".lnk", ".torrent", ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".ico",
               ".zip", ".rar", ".7z")


@dataclass
class Program:
    exe: str
    name: str
    game: str          # folder that groups the programs of one game
    helper: bool
    score: float = 0.0
    best: bool = False


def squash(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def nice_name(text):
    name = re.sub(r"\[[^\]]*\]", " ", text)
    if " " not in name.strip():
        name = re.sub(r"[._]+(?!\d)|(?<!\d)[._]+", " ", name)
    name = re.sub(r"[\s\-_]+v\d+(\.\d+)*\w?$", "", name.strip(), flags=re.I)
    if " " not in name.strip():
        name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)
    return re.sub(r"\s+", " ", name).strip(" -_") or text


def is_windows(folder):
    """True for Windows itself, but not for a game's own "Windows" folder."""
    return (norm(folder) == norm(os.environ.get("SystemRoot", r"C:\Windows"))
            or (os.path.basename(folder).lower() == "windows"
                and os.path.isdir(os.path.join(folder, "System32"))))


def sorting_folders(root, raw, only_loose):
    """Folders that hold several games and, besides those, only loose files."""
    inside = {}     # folder: {folder in it: names of the programs below that}
    for exe in raw:
        parts = os.path.relpath(exe, root).split(os.sep)
        stem = Path(parts.pop()).stem.lower()
        if HELPER_EXES.search(stem) or any(HELPER_DIRS.match(p) for p in parts):
            continue
        for n in range(1, len(parts)):
            folder = os.path.join(root, *parts[:n])
            if (folder in only_loose and parts[n].lower() not in GENERIC
                    and not SIDE_WORDS.search(parts[n])):
                inside.setdefault(folder, {}).setdefault(parts[n], set()).add(stem)
    # Folders that share a program are editions of one game, like "x86" and "x64".
    return {folder for folder, found in inside.items()
            if any(a.isdisjoint(b) for a, b in itertools.combinations(found.values(), 2))}


def scan(root, stop=lambda: False, progress=lambda folder: None):
    """Find every .exe below root and pick the likeliest one for each game."""
    root = os.path.abspath(root)
    has_files, only_loose, raw = {}, set(), []
    for folder, dirs, files in os.walk(root):
        if stop():
            return []
        progress(folder)
        dirs[:] = [d for d in dirs if d.lower() not in SKIP_DIRS
                   and not is_windows(os.path.join(folder, d))]
        own = [f.lower() for f in files if f.lower() not in NOT_GAME_FILES]
        has_files[folder] = bool(own)
        if own and all(f.endswith(LOOSE_FILES) for f in own):
            only_loose.add(folder)
        raw += [os.path.join(folder, f) for f in files if f.lower().endswith(".exe")]

    for folder in sorting_folders(root, raw, only_loose):
        has_files[folder] = False
    groups = {}
    for exe in raw:
        folder, stem = os.path.dirname(exe), Path(exe).stem
        parts = [] if folder == root else os.path.relpath(folder, root).split(os.sep)
        helper = bool(HELPER_EXES.search(stem)) or any(HELPER_DIRS.match(p) for p in parts)
        if not parts:
            groups[exe] = [Program(exe, nice_name(stem), exe, helper)]
            continue
        # The game's folder is the highest one with files in it. Folders above
        # that only sort games ("RPG", "Finished").
        depth = next((n for n in range(1, len(parts) + 1)
                      if has_files.get(os.path.join(root, *parts[:n]))), len(parts))
        while depth > 1 and parts[depth - 1].lower() in GENERIC:
            depth -= 1
        game = os.path.join(root, *parts[:depth])
        program = Program(exe, nice_name(parts[depth - 1]), game, helper)
        plain = re.sub(r"[-_](win64|win32|shipping)", "", stem, flags=re.I)
        alike = difflib.SequenceMatcher(None, squash(plain), squash(parts[depth - 1])).ratio()
        try:
            size = os.path.getsize(exe)
        except OSError:
            size = 0
        program.score = (alike * 4 - (len(parts) - depth) * 0.4
                         + math.log10(size + 1) * 0.25
                         - (2 if SIDE_WORDS.search(stem) else 0))
        groups.setdefault(game, []).append(program)

    programs = []
    for game in sorted(groups, key=str.lower):
        members = sorted(groups[game], key=lambda p: (p.helper, -p.score))
        if not members[0].helper:
            members[0].best = True
        for other in members[1 if members[0].best else 0:]:
            other.name = nice_name(Path(other.exe).stem)
        programs += members
    return programs


# -------------------------------------------------------------------- settings

def load_settings():
    try:
        data = json.loads(SETTINGS.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(data):
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS.write_text(json.dumps(data, indent=2), "utf-8")


# --------------------------------------------------------------------- updates

def version_key(text):
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", text.strip())
    return tuple(map(int, match.groups())) if match else None


def download(url, limit=5_000_000):
    request = urllib.request.Request(url, headers={"User-Agent": "SteamGameAdder"})
    with urllib.request.urlopen(request, timeout=20) as answer:
        data = answer.read(limit + 1)
    if len(data) > limit:
        raise ValueError("the download is too large")
    return data


def update(target):
    """Install the newest release over target. Returns its version, or None."""
    if not UPDATE_REPO:
        return None
    release = json.loads(download(f"{GITHUB_API}/repos/{UPDATE_REPO}/releases/latest"))
    newest = version_key(release["tag_name"])
    if not newest or newest <= version_key(VERSION):
        return None
    asset = next(a for a in release["assets"] if a["name"] == UPDATE_FILE)
    if not asset["browser_download_url"].startswith(f"{GITHUB}/{UPDATE_REPO}/releases/download/"):
        raise ValueError("unexpected download address")
    data = download(asset["browser_download_url"])
    if asset.get("digest") != "sha256:" + hashlib.sha256(data).hexdigest():
        raise ValueError("the download doesn't match its checksum")
    compile(data, UPDATE_FILE, "exec")
    version = ".".join(map(str, newest))
    if f'VERSION = "{version}"'.encode() not in data:
        raise ValueError("the download isn't the version it claims to be")
    shutil.copy2(target, target.with_name(target.name + ".previous"))
    temp = target.with_name(target.name + ".new")
    temp.write_bytes(data)
    os.replace(temp, target)
    return version


# ---------------------------------------------------------------------- window

class Window:
    def __init__(self, tk, ttk, dialogs):
        self.tk, self.dialogs = tk, dialogs
        self.settings = load_settings()
        self.programs, self.ticked, self.names = [], set(), {}
        self.in_steam, self.busy, self.closing = set(), False, False
        self.scanned = ""       # folder the listed programs came from
        self.events = queue.Queue()

        self.root = root = tk.Tk()
        root.title(f"{APP} {VERSION}")
        scale = root.winfo_fpixels("1i") / 96
        root.geometry(f"{int(980 * scale)}x{int(560 * scale)}")
        root.minsize(int(640 * scale), int(360 * scale))
        style = ttk.Style(root)
        style.configure("Treeview", rowheight=int(26 * scale))
        pad = int(10 * scale)

        top = ttk.Frame(root, padding=pad)
        top.pack(fill="x")
        ttk.Label(top, text="Games folder:").pack(side="left")
        self.folder = tk.StringVar(value=self.settings.get("folder", ""))
        ttk.Entry(top, textvariable=self.folder, state="readonly").pack(
            side="left", fill="x", expand=True, padx=pad)
        self.choose_button = ttk.Button(top, text="Choose folder…", command=self.choose)
        self.choose_button.pack(side="left")
        self.scan_button = ttk.Button(top, text="Scan again", command=self.start_scan)
        self.scan_button.pack(side="left", padx=(pad // 2, 0))

        options = ttk.Frame(root, padding=(pad, 0))
        options.pack(fill="x")
        self.show_all = tk.BooleanVar(value=False)
        ttk.Checkbutton(options, text="Show every program found", variable=self.show_all,
                        command=self.fill).pack(side="left")
        self.collect = tk.BooleanVar(value=self.settings.get("collection", True) is not False)
        ttk.Checkbutton(options, text=f'Put added games in a "{COLLECTION_NAME}" collection',
                        variable=self.collect, command=self.save_collect).pack(
                            side="left", padx=(pad * 2, 0))
        ttk.Button(options, text="Tick none", command=lambda: self.tick_all(False)).pack(side="right")
        ttk.Button(options, text="Tick all", command=lambda: self.tick_all(True)).pack(
            side="right", padx=pad // 2)
        self.steam = steam_dir()
        self.accounts = steam_accounts(self.steam) if self.steam else []
        self.account = tk.StringVar()
        if self.accounts:
            labels = [f"{name} ({account})" for account, name in self.accounts]
            self.account.set(labels[0])
            if len(labels) > 1:
                ttk.Label(options, text="Steam account:").pack(side="left", padx=(pad * 2, pad // 2))
                box = ttk.Combobox(options, textvariable=self.account, values=labels,
                                   state="readonly", width=28)
                box.pack(side="left")
                box.bind("<<ComboboxSelected>>", lambda _: self.refresh_steam())

        bottom = ttk.Frame(root, padding=pad)
        bottom.pack(side="bottom", fill="x")
        self.status = tk.StringVar()
        self.add_button = ttk.Button(bottom, text="Add to Steam", command=self.add)
        self.add_button.pack(side="right")
        self.restart_button = ttk.Button(bottom, command=self.restart)
        self.pad = pad
        ttk.Label(bottom, textvariable=self.status).pack(side="left", fill="x", expand=True)

        middle = ttk.Frame(root, padding=(pad, pad, pad, 0))
        middle.pack(fill="both", expand=True)
        self.tree = tree = ttk.Treeview(middle, columns=("tick", "name", "exe", "state"),
                                        show="headings", selectmode="browse")
        for column, title, width, stretch in (
                ("tick", "Add", 50, False), ("name", "Name in Steam (double-click to change)", 270, False),
                ("exe", "Program", 400, True), ("state", "", 120, False)):
            tree.heading(column, text=title, anchor="center" if column == "tick" else "w")
            tree.column(column, width=int(width * scale), stretch=stretch,
                        anchor="center" if column == "tick" else "w")
        bar = ttk.Scrollbar(middle, command=tree.yview)
        tree.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        tree.pack(fill="both", expand=True)
        tree.tag_configure("grey", foreground="#808080")
        tree.bind("<Button-1>", self.click)
        tree.bind("<Double-1>", self.double_click)
        tree.bind("<space>", lambda _: self.toggle(tree.focus()))
        tree.bind("<F2>", lambda _: self.rename(tree.focus()))
        root.protocol("WM_DELETE_WINDOW", self.close)

        self.poll()
        if not self.steam or not self.accounts:
            self.status.set("Steam wasn't found, or nobody has signed in to it on this PC yet.")
        elif self.folder.get():
            self.start_scan()
        else:
            self.status.set("Choose the folder your games are in to start.")
        self.update_buttons()
        threading.Thread(target=self.look_for_update, daemon=True).start()

    # The new version is installed in the background and used from the next start.
    def look_for_update(self):
        try:
            version = update(Path(__file__).resolve())
        except Exception:
            return      # offline or a bad release: keep this version, try next time
        if version:
            self.events.put((self.show_update, version))

    def show_update(self, version):
        self.restart_button.configure(text=f"Updated to {version}: restart")
        self.restart_button.pack(side="right", padx=self.pad)

    def restart(self):
        if self.busy and not self.scanning:
            return
        subprocess.Popen([sys.executable, str(Path(__file__).resolve())])
        self.close()

    # Background work reports back through the queue; only this thread draws.
    def poll(self):
        try:
            while True:
                action, value = self.events.get_nowait()
                action(value)
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def run(self, work, done):
        self.busy = True
        self.update_buttons()

        def runner():
            try:
                result = (work(), None)
            except Exception as error:
                result = (None, error)
            self.events.put((finish, result))

        def finish(result):
            self.busy = False
            done(*result)
            self.update_buttons()

        threading.Thread(target=runner, daemon=True).start()

    def close(self):
        if self.busy and not self.scanning:
            return      # wait until Steam's file is written
        self.closing = True
        self.root.destroy()

    scanning = False

    def path(self):
        account = re.search(r"\((\d+)\)$", self.account.get()).group(1)
        return shortcuts_path(self.steam, account)

    def choose(self):
        folder = self.dialogs["file"].askdirectory(
            title="Choose the folder your games are in", mustexist=True,
            initialdir=self.folder.get() or None)
        if folder:
            self.folder.set(os.path.normpath(folder))
            self.settings["folder"] = self.folder.get()
            save_settings(self.settings)
            self.start_scan()

    def start_scan(self):
        if self.busy or not self.folder.get() or not self.accounts:
            return
        folder = self.folder.get()
        if not os.path.isdir(folder):
            self.status.set(f"{folder} isn't there. Choose another folder.")
            return
        last = [0.0]

        def progress(current):
            if time.time() - last[0] > 0.2:
                last[0] = time.time()
                self.events.put((self.status.set, f"Scanning {current}"))

        def done(result, error):
            self.scanning = False
            if not error:
                try:        # read now: the account can be switched during a scan
                    self.in_steam = existing_exes(self.path())
                except (OSError, VdfError) as problem:
                    error = problem
            if error:
                self.programs = []
                self.fill()
                self.status.set(f"The scan failed: {error}")
                return
            self.programs = result
            self.scanned = folder
            self.names = {p.exe: self.names.get(p.exe, p.name) for p in self.programs}
            self.ticked = self.default_ticks()
            self.fill()

        self.scanning = True
        self.run(lambda: scan(folder, lambda: self.closing, progress), done)

    def default_ticks(self):
        skipped = set(self.settings.get("skipped", []))
        return {p.exe for p in self.programs if p.best
                and norm(p.exe) not in self.in_steam and norm(p.exe) not in skipped}

    def save_collect(self):
        self.settings["collection"] = self.collect.get()
        try:
            save_settings(self.settings)
        except OSError:
            pass

    def refresh_steam(self):
        if self.busy:
            return
        before = self.in_steam
        try:
            self.in_steam = existing_exes(self.path())
        except (OSError, VdfError) as error:
            self.dialogs["message"].showerror(APP, f"Couldn't read Steam's list: {error}")
            return
        # Keep the user's own ticks; games only the other account had start as after a scan.
        self.ticked = {e for e in self.ticked if norm(e) not in self.in_steam}
        self.ticked |= {e for e in self.default_ticks() if norm(e) in before}
        self.fill()

    def visible(self):
        return [p for p in self.programs if p.best or self.show_all.get()]

    def row(self, program):
        added = norm(program.exe) in self.in_steam
        tick = "" if added else ("☑" if program.exe in self.ticked else "☐")
        state = "Already in Steam" if added else ("Helper program" if program.helper else "")
        shown = os.path.relpath(program.exe, self.scanned)
        return (tick, self.names[program.exe], shown, state), ("grey",) if state else ()

    def fill(self):
        if not self.show_all.get():
            self.ticked &= {p.exe for p in self.programs if p.best}
        self.tree.delete(*self.tree.get_children())
        self.rows = {}
        for number, program in enumerate(self.visible()):
            values, tags = self.row(program)
            self.rows[str(number)] = program
            self.tree.insert("", "end", iid=str(number), values=values, tags=tags)
        self.count()

    def count(self):
        games = [p for p in self.programs if p.best]
        new = sum(norm(p.exe) not in self.in_steam for p in games)
        if not self.programs:
            self.status.set("No programs found in this folder.")
        else:
            self.status.set(f"{len(games)} games found, {new} not in Steam yet, "
                            f"{len(self.ticked)} ticked.")
        self.update_buttons()

    def update_buttons(self):
        free = not self.busy and bool(self.accounts)
        for button, on in ((self.choose_button, free),
                           (self.scan_button, free and bool(self.folder.get())),
                           (self.add_button, free and bool(self.ticked))):
            button.state(["!disabled" if on else "disabled"])

    def click(self, event):
        if self.tree.identify_column(event.x) == "#1":
            self.toggle(self.tree.identify_row(event.y))

    def double_click(self, event):
        if self.tree.identify_column(event.x) == "#2":
            self.rename(self.tree.identify_row(event.y))

    def toggle(self, row):
        program = self.rows.get(row) if row else None
        if self.busy or not program or norm(program.exe) in self.in_steam:
            return
        self.ticked ^= {program.exe}
        self.tree.item(row, values=self.row(program)[0])
        self.count()

    def tick_all(self, on):
        if self.busy:
            return
        self.ticked = {p.exe for p in self.programs
                       if on and p.best and norm(p.exe) not in self.in_steam}
        self.fill()

    def rename(self, row):
        program = self.rows.get(row) if row else None
        if self.busy or not program or norm(program.exe) in self.in_steam:
            return
        name = self.dialogs["simple"].askstring(APP, "Name in Steam:", parent=self.root,
                                                initialvalue=self.names[program.exe])
        if name and name.strip():
            self.names[program.exe] = name.replace("\0", "").strip()
            self.tree.item(row, values=self.row(program)[0])

    def add(self):
        message = self.dialogs["message"]
        games = [(self.names[p.exe], p.exe) for p in self.programs if p.exe in self.ticked]
        if self.busy or not games:
            return
        try:
            running = steam_running()
        except Exception as error:
            message.showerror(APP, str(error))
            return
        if running:
            text = (f"Steam has to close while {len(games)} game(s) are added, "
                    "or it would undo the change. It opens again by itself afterwards.")
            if reg_value(r"Software\Valve\Steam", "RunningAppID"):
                text += "\n\nA game seems to be running in Steam. Save and close it first."
            if not message.askokcancel(APP, text + "\n\nClose Steam now?"):
                return
        steam, path, collect = self.steam, self.path(), self.collect.get()
        self.status.set("Closing Steam and adding your games…" if running else "Adding your games…")

        def work():
            if running and not close_steam(steam):
                raise RuntimeError("Steam didn't close, so nothing was added. "
                                   "Close it yourself (Steam > Exit) and try again.")
            try:
                if steam_running():
                    raise RuntimeError("Steam opened again, so nothing was added. Try again.")
                added, problem = add_shortcuts(path, games)[0], None
                if collect:
                    try:
                        add_to_collection(path, [exe for _, exe in games])
                    except Exception as error:
                        problem = error
                return added, problem
            finally:
                if running:
                    os.startfile(steam / "steam.exe")

        def done(result, error):
            if error:
                self.count()
                message.showerror(APP, f"Nothing was added.\n\n{error}")
                return
            # Games left unticked stay unticked at the next scan.
            here = {norm(p.exe) for p in self.programs}
            skipped = set(self.settings.get("skipped", [])) - here
            skipped |= {norm(p.exe) for p in self.programs
                        if p.best and p.exe not in self.ticked and norm(p.exe) not in self.in_steam}
            self.settings["skipped"] = sorted(skipped)
            try:
                save_settings(self.settings)
            except OSError:
                pass
            self.ticked = set()
            self.refresh_steam_after_add()
            self.status.set(f"Added {result[0]} game(s) to Steam.")
            if result[1]:
                message.showwarning(APP, "Your games were added to Steam, but not to the "
                                         f'"{COLLECTION_NAME}" collection.\n\n{result[1]}')

        self.run(work, done)

    def refresh_steam_after_add(self):
        try:
            self.in_steam = existing_exes(self.path())
        except (OSError, VdfError):
            pass
        self.fill()


def main():
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    window = Window(tk, ttk, {"file": filedialog, "message": messagebox, "simple": simpledialog})
    window.root.mainloop()


if __name__ == "__main__":
    main()
