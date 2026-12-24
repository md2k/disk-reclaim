#!/usr/bin/env python3
# Copyright 2026 md2k
# SPDX-License-Identifier: Apache-2.0
"""disk-reclaim (`reclaim`): find disk space you can safely get back, then choose what to clean.

Standard library only, Python 3.9+. Built for macOS; the generic detectors also work on Linux.
Nothing is deleted without an explicit confirmation.
"""
from __future__ import annotations

import argparse
import errno
import json
import locale
import os
import plistlib
import queue
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Callable, Dict, List, Optional, Set, Tuple

try:
    import curses
except ImportError:  # e.g. Windows without windows-curses; --dry-run still works
    curses = None  # type: ignore[assignment]

__version__ = "0.3.0"

IS_MAC = sys.platform == "darwin"
DAY = 86400.0
MiB = 1024 ** 2
GiB = 1024 ** 3

# Tests swap these out.
_run = subprocess.run
_which = shutil.which


def _sudo_user() -> Optional[str]:
    """The real user when running under sudo, else None."""
    user = os.environ.get("SUDO_USER")
    if user and user != "root" and hasattr(os, "geteuid") and os.geteuid() == 0:
        return user
    return None


def _home() -> str:
    if SUDO_USER:  # under sudo, work on the invoking user's home, not root's
        try:
            import pwd
            return os.path.realpath(pwd.getpwnam(SUDO_USER).pw_dir)
        except (ImportError, KeyError):
            pass
    return os.path.realpath(os.path.expanduser("~"))


SUDO_USER = _sudo_user()
IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0
HOME = _home()

# Item status: decides the default selection and whether an item can be selected at all.
PRESELECT = "preselect"  # safe and stale: selected by default
OPTIONAL = "optional"    # safe, but recent or costly to get back: off by default
REVIEW = "review"        # may hold real data: off by default, check before selecting
PROTECTED = "protected"  # in use, active or not backed up: cannot be selected


# ---------------------------------------------------------------- model


@dataclass
class Item:
    label: str
    size: int                              # allocated bytes; -1 = unknown
    status: str
    note: str = ""
    last_used: Optional[float] = None
    path: Optional[str] = None             # removed with rm when set
    guard: Optional[str] = None            # path must stay strictly under this folder
    expect_name: Optional[str] = None      # path basename must still match at delete time
    command: Optional[List[str]] = None    # run instead of rm when set
    as_user: bool = False                  # under sudo, run the command as the invoking user
    selected: bool = False
    covers: Optional[str] = None           # folder their size is part of, when there is no path

    def __post_init__(self) -> None:
        self.selected = self.status == PRESELECT

    @property
    def selectable(self) -> bool:
        return self.status != PROTECTED

    def action(self) -> str:
        if self.command:
            return " ".join([os.path.basename(self.command[0])] + self.command[1:])
        if self.path:
            return f"delete {self.path}"
        return "nothing to do"


@dataclass
class Category:
    key: str
    title: str
    hint: str                              # how the space comes back, or what it costs
    items: List[Item] = field(default_factory=list)

    def total(self) -> int:
        return sum_size(self.items)

    def selected_size(self) -> int:
        return sum_size([i for i in self.items if i.selected])

    def size_known(self) -> bool:
        return any(i.size >= 0 for i in self.items)


def sum_size(items: List[Item]) -> int:
    return sum(i.size for i in items if i.size > 0)


def selected_items(cats: List[Category]) -> List[Item]:
    return [i for c in cats for i in c.items if i.selected and i.selectable]


@dataclass
class Config:
    roots: List[str]
    older_than: float = 7.0                # days; project leftovers unused longer are preselected
    big_file: int = GiB                    # files at least this big are listed; 0 = off
    min_size: int = MiB                    # smaller project leftovers are not listed
    skip: Set[str] = field(default_factory=set)  # parts left out on request, see SKIPPABLE


# ---------------------------------------------------------------- helpers


def human(n: float) -> str:
    if n < 0:
        return "?"
    for unit in ("B", "K", "M", "G", "T"):
        if n < 1024 or unit == "T":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return "?"


def age(ts: Optional[float], now: Optional[float] = None) -> str:
    if not ts:
        return "-"
    days = ((now or time.time()) - ts) / DAY
    return "today" if days < 1 else f"{int(days)}d"


def short(path: str) -> str:
    if path == HOME:
        return "~"
    if path.startswith(HOME + os.sep):
        return "~" + path[len(HOME):]
    return path


def norm(path: str) -> str:
    return os.path.realpath(os.path.expanduser(path))


def is_under(path: str, dirs: List[str]) -> bool:
    """True when path is one of dirs or inside one of them."""
    for d in dirs:
        d = d.rstrip(os.sep) or os.sep
        if path == d or path.startswith(d if d == os.sep else d + os.sep):
            return True
    return False


def _alloc(st: os.stat_result) -> int:
    blocks = getattr(st, "st_blocks", None)
    return blocks * 512 if blocks is not None else st.st_size


class Denied:
    """Folders the scan couldn't read, split by what would fix it."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.no_permission: List[str] = []   # EACCES: sudo helps
        self.privacy: List[str] = []         # EPERM: macOS privacy protection; sudo doesn't help

    def note(self, path: str, err: OSError) -> None:
        if err.errno == errno.EACCES:
            self.no_permission.append(path)
        elif err.errno == errno.EPERM:
            self.privacy.append(path)

    def warnings(self) -> List[str]:
        out = []
        if self.no_permission:
            msg = (f"{len(self.no_permission)} folder(s) couldn't be read (permission denied), "
                   f"e.g. {short(self.no_permission[0])}")
            out.append(msg if IS_ROOT else msg + "; run with sudo to include them")
        if self.privacy:
            out.append(f"{len(self.privacy)} folder(s) are blocked by macOS privacy protection, "
                       f"e.g. {short(self.privacy[0])}; sudo doesn't help there: give your terminal "
                       "Full Disk Access (System Settings > Privacy & Security)")
        return out


DENIED = Denied()


def dir_usage(path: str) -> Tuple[int, float]:
    """Allocated bytes under path (like du) and the latest time anything inside was used.

    "Used" means file access or modify time, or folder modify time. Folder access times
    are ignored because listing a folder (this scan included) can update them.
    """
    try:
        st = os.lstat(path)
    except OSError:
        return 0, 0.0
    total, latest = _alloc(st), st.st_mtime
    seen: Set[Tuple[int, int]] = set()
    stack = [path]
    while stack:
        d = stack.pop()
        try:
            it = os.scandir(d)
        except OSError as err:
            DENIED.note(d, err)
            continue
        with it:
            for e in it:
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                is_dir = stat.S_ISDIR(st.st_mode)
                if not is_dir and st.st_nlink > 1:
                    key = (st.st_dev, st.st_ino)
                    if key in seen:
                        continue
                    seen.add(key)
                total += _alloc(st)
                if is_dir:
                    stack.append(e.path)
                    latest = max(latest, st.st_mtime)
                else:
                    latest = max(latest, st.st_mtime, st.st_atime)
    return total, latest


def find_tool(name: str) -> Optional[str]:
    """Absolute path of a tool. Also looks in the usual install folders, which sudo drops from PATH."""
    extra = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/local/go/bin",
             os.path.join(HOME, "go", "bin"), os.path.join(HOME, "bin")]
    return _which(name, path=os.pathsep.join([os.environ.get("PATH", "")] + extra))


def as_user(cmd: List[str]) -> List[str]:
    """Under sudo, run cmd as the invoking user (Homebrew, Go and npm caches are theirs)."""
    return ["sudo", "-u", SUDO_USER, "-H", "--"] + cmd if SUDO_USER else cmd


def _cmd_out(cmd: List[str], timeout: float = 30, any_rc: bool = False, user: bool = False) -> Optional[str]:
    """stdout of a command, or None when the tool is missing or fails."""
    tool = find_tool(cmd[0])
    if not tool:
        return None
    full = [tool] + cmd[1:]
    try:
        r = _run(as_user(full) if user else full, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0 and not (any_rc and r.stdout):
        return None
    return r.stdout


SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
BAR_WIDTH = 24


def bar_cells(fraction: Optional[float], frame: int, width: int = BAR_WIDTH, fancy: bool = True) -> str:
    """A progress bar. Without a fraction (total unknown) a block slides back and forth."""
    full, empty = ("█", "░") if fancy else ("#", "-")
    if fraction is None:
        block = width // 4
        span = width - block
        at = frame % (2 * span)
        at = at if at <= span else 2 * span - at
        return empty * at + full * block + empty * (span - at)
    done = int(max(0.0, min(1.0, fraction)) * width)
    return full * done + empty * (width - done)


def clock(seconds: float) -> str:
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


@dataclass
class LastRun:
    """What the previous size scan came to, to estimate how far this one is."""
    bytes: int = 0
    dirs: int = 0
    seconds: float = 0.0


class Progress:
    """One self-overwriting status line on stderr while scanning."""

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled
        encoding = getattr(sys.stderr, "encoding", "") or ""
        self.fancy = "utf" in encoding.lower()
        self.color = enabled and "NO_COLOR" not in os.environ
        self.hint = ""
        self.start("scanning")

    def start(self, label: str, last: Optional[LastRun] = None) -> None:
        """A new phase. last is the previous run of the same phase, if there was one."""
        self.label, self.last = label, last or LastRun()
        self.dirs = self.bytes = self.frame = 0
        self.began = time.monotonic()
        self._last = float("-inf")     # the clock can start near zero: always draw the first line

    def _due(self) -> bool:
        now = time.monotonic()
        if not self.enabled or now - self._last < 0.1:
            return False
        self._last = now
        self.frame += 1
        return True

    def tick(self, path: str) -> None:
        self.dirs += 1
        self._render(path)

    def update(self, dirs: int, size: int, path: str) -> None:
        """For scans that count in other threads; call from the main thread."""
        self.dirs, self.bytes = dirs, size
        self._render(path)

    def _render(self, path: str) -> None:
        if not self._due():
            return
        took = time.monotonic() - self.began
        fraction = self.fraction()
        eta = self.eta(fraction, took)
        done = human(self.bytes) if self.bytes else f"{self.dirs} folders"
        stats = f"{done}  {clock(took)}"
        self.draw(fraction, f"{eta}  {stats}" if eta else stats, short(path))

    def fraction(self) -> Optional[float]:
        """How far along, going by the last run. Folders track time far better than bytes do."""
        if self.last.dirs:
            return min(0.99, self.dirs / self.last.dirs)
        return min(0.99, self.bytes / self.last.bytes) if self.last.bytes else None

    def eta(self, fraction: Optional[float], took: float) -> str:
        """Time left: the last run's duration at first, this run's own pace more and more."""
        if not (fraction and self.last.dirs and self.last.seconds):
            return ""
        if fraction >= 0.99:
            return "almost done"
        return f"~{clock((1 - fraction) * (took + (1 - fraction) * self.last.seconds))} left"

    def step(self, n: int, total: int, path: str) -> None:
        self.frame += 1
        if self.enabled:
            self.draw(n / total, f"{n}/{total}", short(path))

    def show(self, text: str) -> None:
        if self.enabled:
            self.frame += 1
            self.emit(f"{self.spin()} {text}", "")

    def spin(self) -> str:
        frames = SPINNER if self.fancy else "|/-\\"
        return frames[self.frame % len(frames)]

    def draw(self, fraction: Optional[float], stats: str, detail: str) -> None:
        bar = bar_cells(fraction, self.frame, fancy=self.fancy)
        percent = "" if fraction is None else f"{int(fraction * 100)}%"
        hint = f"  ({self.hint})" if self.hint else ""
        self.emit(f"{self.spin()} {self.label:<9} {bar} {percent:>4}  {stats}{hint}  {detail}", bar)

    def emit(self, line: str, bar: str) -> None:
        w = max(20, shutil.get_terminal_size((80, 20)).columns - 1)
        line = line[:w].ljust(w)
        if self.color and bar and bar in line:
            line = line.replace(bar, f"\033[36m{bar}\033[0m", 1)
        sys.stderr.write("\r" + line)
        sys.stderr.flush()

    def done(self) -> None:
        if self.enabled:
            w = max(20, shutil.get_terminal_size((80, 20)).columns - 1)
            sys.stderr.write("\r" + " " * w + "\r")
            sys.stderr.flush()


# ---------------------------------------------------------------- project leftovers


@dataclass(frozen=True)
class Rule:
    category: str
    rebuild: str
    markers: Tuple[str, ...] = ()          # one of these must sit next to the folder
    inside: str = ""                        # this must exist inside the folder
    status: Optional[str] = None            # fixed status instead of the age rule


PROJECT_MARKERS = (
    "package.json", "pyproject.toml", "setup.py", "go.mod", "Cargo.toml", "pom.xml",
    "build.gradle", "build.gradle.kts", "CMakeLists.txt", "Makefile",
)
_VENV = Rule("python venvs", "recreate the venv", inside="pyvenv.cfg")
_BUILD = Rule("build / dist (review)", "re-run the project build", markers=PROJECT_MARKERS, status=REVIEW)

RULES: Dict[str, Rule] = {
    ".terraform": Rule(".terraform", "terraform init (+ workspace select)"),
    ".terragrunt-cache": Rule(".terragrunt-cache", "terragrunt init"),
    "node_modules": Rule("node_modules", "npm / yarn / pnpm install", markers=("package.json",)),
    ".venv": _VENV,
    "venv": _VENV,
    "target": Rule("target (rust / maven)", "cargo build / mvn package", markers=("Cargo.toml", "pom.xml")),
    ".next": Rule(".next", "next build", markers=("package.json",)),
    ".nuxt": Rule(".nuxt", "nuxt build", markers=("package.json",)),
    "__pycache__": Rule("__pycache__", "recreated automatically"),
    "build": _BUILD,
    "dist": _BUILD,
}

# Never walked into, anywhere.
SKIP_NAMES = frozenset({".git", ".hg", ".svn", "node_modules", "site-packages"})
# App bundles and media libraries: their insides are not yours to clean.
PACKAGE_RE = re.compile(
    r"\.(app|photoslibrary|musiclibrary|tvlibrary|fcpbundle|imovielibrary|lrlibrary|bundle|framework|xcarchive)$",
    re.IGNORECASE,
)
# Skipped directly under the home folder; hidden folders there are skipped too
# (tool state like ~/.nvm or ~/.vscode, where node_modules are installed tools).
HOME_SKIP = frozenset({"Library", "Applications"})


def _rule_applies(rule: Rule, path: str, sibling_names: Set[str]) -> bool:
    if rule.markers and not any(m in sibling_names for m in rule.markers):
        return False
    if rule.inside and not os.path.exists(os.path.join(path, rule.inside)):
        return False
    return True


def tool_dirs() -> List[str]:
    """Package stores under the home folder that the walk must never clean from inside."""
    dirs = {os.path.join(HOME, "go", "pkg")}
    for var in ("GOMODCACHE", "GOPATH"):
        out = (_cmd_out(["go", "env", var], user=True) or "").strip()
        if out:
            dirs.add(out if var == "GOMODCACHE" else os.path.join(out.split(os.pathsep)[0], "pkg"))
    return sorted(norm(d) for d in dirs)


Found = Tuple[Rule, str, str]          # rule, path, root
BigFile = Tuple[str, int, float, str]  # path, allocated bytes, last used, root


def walk_roots(cfg: Config, progress: Optional[Progress] = None,
               skip: Optional[List[str]] = None) -> Tuple[List[Found], List[BigFile]]:
    """Find project leftovers (and big files) under the roots. Folders in skip are never entered."""
    skip = list(skip or [])
    found: List[Found] = []
    big: List[BigFile] = []
    seen: Set[str] = set()
    for root in cfg.roots:
        if not os.path.isdir(root) or os.path.islink(root):
            continue
        root_dev = os.lstat(root).st_dev
        stack = [root]
        while stack:
            d = stack.pop()
            if d in seen:
                continue
            seen.add(d)
            if progress:
                progress.tick(d)
            try:
                with os.scandir(d) as it:
                    entries = list(it)
            except OSError as err:
                DENIED.note(d, err)
                continue
            names = {e.name for e in entries}
            home_top = d == HOME
            for e in entries:
                try:
                    if e.is_dir(follow_symlinks=False):
                        p = e.path
                        if is_under(p, skip):
                            continue
                        if home_top and (e.name.startswith(".") or e.name in HOME_SKIP):
                            continue
                        rule = RULES.get(e.name)
                        if rule and _rule_applies(rule, p, names):
                            if p not in seen:
                                seen.add(p)
                                found.append((rule, p, root))
                            continue
                        if e.name in SKIP_NAMES or PACKAGE_RE.search(e.name):
                            continue
                        if e.stat(follow_symlinks=False).st_dev != root_dev:
                            continue  # another file system
                        stack.append(p)
                    elif cfg.big_file and e.is_file(follow_symlinks=False):
                        st = e.stat(follow_symlinks=False)
                        if st.st_size >= cfg.big_file:
                            big.append((e.path, _alloc(st), max(st.st_mtime, st.st_atime), root))
                except OSError:
                    continue
    return found, big


def detect_artifacts(cfg: Config, found: List[Found], now: float,
                     progress: Optional[Progress] = None) -> List[Category]:
    cats: Dict[str, Category] = {}
    for n, (rule, path, root) in enumerate(found, 1):
        if progress:
            progress.step(n, len(found), path)
        size, last = dir_usage(path)
        if size < cfg.min_size:
            continue
        idle = (now - last) / DAY
        if rule.status:
            status, note = rule.status, "may hold real files"
        elif idle > cfg.older_than:
            status, note = PRESELECT, f"unused {int(idle)}d"
        else:
            status, note = OPTIONAL, "used recently"
        cat = cats.setdefault(rule.category, Category(
            key="artifact:" + rule.category, title=rule.category,
            hint=f"comes back with: {rule.rebuild}"))
        cat.items.append(Item(label=short(path), size=size, status=status, note=note,
                              last_used=last, path=path, guard=root,
                              expect_name=os.path.basename(path)))
    return list(cats.values())


def detect_big_files(big: List[BigFile]) -> Optional[Category]:
    if not big:
        return None
    cat = Category("big-files", "big files (review)", "only you know whether these still matter")
    for path, size, last, root in big:
        cat.items.append(Item(label=short(path), size=size, status=REVIEW, note="check before deleting",
                              last_used=last, path=path, guard=root,
                              expect_name=os.path.basename(path)))
    return cat


# ---------------------------------------------------------------- tool caches


def detect_caches() -> Category:
    cat = Category("caches", "tool caches", "downloaded or rebuilt again on next use")
    lib = os.path.join(HOME, "Library", "Caches") if IS_MAC else os.path.join(HOME, ".cache")

    def add(label: str, path: Optional[str], command: Optional[List[str]] = None, note: str = "") -> None:
        if not path:
            return
        path = norm(path)
        if not os.path.isdir(path):
            return
        size, last = dir_usage(path)
        if size < MiB:
            return
        where = short(path)
        cat.items.append(Item(
            label=label, size=size, status=OPTIONAL, note=f"{note}; {where}" if note else where,
            last_used=last, path=None if command else path,
            guard=None if command else os.path.dirname(path),
            expect_name=None if command else os.path.basename(path),
            command=command, as_user=bool(command), covers=path))

    def tool_cmd(name: str, *args: str) -> Optional[List[str]]:
        tool = find_tool(name)
        return [tool, *args] if tool else None

    gocache = (_cmd_out(["go", "env", "GOCACHE"], user=True) or "").strip() or os.path.join(lib, "go-build")
    add("go build cache", gocache, tool_cmd("go", "clean", "-cache"), "slower next build")
    gomod = (_cmd_out(["go", "env", "GOMODCACHE"], user=True) or "").strip() or os.path.join(HOME, "go", "pkg", "mod")
    add("go module cache", gomod, tool_cmd("go", "clean", "-modcache"), "modules download again")
    add("npm cache", os.path.join(HOME, ".npm", "_cacache"), tool_cmd("npm", "cache", "clean", "--force"))
    add("yarn cache", os.path.join(lib, "Yarn") if IS_MAC else os.path.join(lib, "yarn"))
    add("pip cache", os.path.join(lib, "pip"))
    brew = (_cmd_out(["brew", "--cache"], user=True) or "").strip()
    add("homebrew cache", brew or None, tool_cmd("brew", "cleanup", "-s"), "also removes old formula versions")
    add("playwright browsers", os.path.join(lib, "ms-playwright"), None, "npx playwright install brings them back")
    if IS_MAC:
        add("vs code updater leftovers", os.path.join(lib, "com.microsoft.VSCode.ShipIt"))
    return cat


TF_VERSION_KEEP_DAYS = 90


def detect_tf_versions(now: float, vdir: Optional[str] = None,
                       active_candidates: Optional[List[str]] = None) -> Optional[Category]:
    """Old terraform binaries downloaded by tfswitch. The one terraform points at is protected."""
    vdir = norm(vdir or os.path.join(HOME, ".terraform.versions"))
    if not os.path.isdir(vdir):
        return None
    if active_candidates is None:
        active_candidates = [c for c in (find_tool("terraform"), os.path.join(HOME, "bin", "terraform")) if c]
    active = {os.path.realpath(c) for c in active_candidates if os.path.lexists(c)}
    cat = Category("tf-versions", "terraform versions (tfswitch)",
                   "tfswitch downloads a version again when a project asks for it")
    with os.scandir(vdir) as it:
        for e in it:
            if not e.name.startswith("terraform_") or ".asc" in e.name or not e.is_file(follow_symlinks=False):
                continue
            st = e.stat(follow_symlinks=False)
            last = max(st.st_mtime, st.st_atime)
            idle = (now - last) / DAY
            if os.path.realpath(e.path) in active:
                status, note = PROTECTED, "active: terraform points here"
            elif idle > TF_VERSION_KEEP_DAYS:
                status, note = PRESELECT, f"unused {int(idle)}d"
            else:
                status, note = OPTIONAL, "used recently"
            cat.items.append(Item(label=e.name, size=_alloc(st), status=status, note=note, last_used=last,
                                  path=e.path, guard=vdir, expect_name=e.name))
    return cat


# ---------------------------------------------------------------- trash (macOS)


def detect_trash(tdir: Optional[str] = None) -> Optional[Category]:
    """What is already in the Trash, one row per entry. Emptying it is what gives the space back."""
    tdir = norm(tdir or os.path.join(HOME, ".Trash"))
    try:
        with os.scandir(tdir) as it:
            entries = list(it)
    except FileNotFoundError:
        return None
    except OSError as err:
        DENIED.note(tdir, err)
        return None
    cat = Category("trash", "trash", "gone for good once deleted here")
    for e in entries:
        if e.name == ".DS_Store" or e.is_symlink():
            continue
        size, last = dir_usage(e.path)
        cat.items.append(Item(label=e.name, size=size, status=OPTIONAL, note="in the Trash", last_used=last,
                              path=e.path, guard=tdir, expect_name=e.name))
    return cat


# ---------------------------------------------------------------- AI models


_MODELS_HINT = "download again if you still want it; check before deleting"
# `ollama list` rows: NAME  ID  SIZE  MODIFIED
_OLLAMA_RE = re.compile(r"^([A-Za-z0-9][\w./:-]*)\s+[0-9a-f]{12}\s+([\d.]+)\s*([KMGT]?B)\b")


def _subdirs(path: str) -> List[os.DirEntry]:
    try:
        with os.scandir(path) as it:
            return sorted((e for e in it if e.is_dir(follow_symlinks=False)), key=lambda e: e.name)
    except FileNotFoundError:
        return []
    except OSError as err:
        DENIED.note(path, err)
        return []


def lm_studio_dirs() -> List[str]:
    return [os.path.join(HOME, ".lmstudio", "models"), os.path.join(HOME, ".cache", "lm-studio", "models")]


def hf_hub_dir() -> str:
    hub = os.environ.get("HF_HUB_CACHE")
    if hub:
        return hub
    return os.path.join(os.environ.get("HF_HOME") or os.path.join(HOME, ".cache", "huggingface"), "hub")


def parse_ollama_list(out: str) -> List[Tuple[str, int]]:
    """(model, size) rows of `ollama list`. Cloud models have no size and are left out."""
    rows = []
    for line in out.splitlines():
        m = _OLLAMA_RE.match(line)
        if m:
            rows.append((m.group(1), int(float(m.group(2)) * _DOCKER_UNITS[m.group(3)])))
    return rows


def _model_folder(label: str, path: str, note: str) -> Item:
    size, last = dir_usage(path)
    return Item(label=label, size=size, status=REVIEW, note=note, last_used=last, path=path,
                guard=os.path.dirname(path), expect_name=os.path.basename(path))


def detect_models(lm_dirs: Optional[List[str]] = None, hf_dir: Optional[str] = None,
                  ollama_dir: Optional[str] = None) -> Optional[Category]:
    """Downloaded models, one row each. Always for review: only you know which ones you use."""
    cat = Category("ai-models", "AI models (review)", _MODELS_HINT)
    seen: Set[str] = set()
    for base in (lm_dirs if lm_dirs is not None else lm_studio_dirs()):
        base = norm(base)
        if base in seen:
            continue
        seen.add(base)
        for publisher in _subdirs(base):
            for model in _subdirs(publisher.path):
                upper = model.name.upper()
                fmt = next((f for f in ("GGUF", "MLX") if f in upper), "")
                cat.items.append(_model_folder(f"lm studio: {publisher.name}/{model.name}", model.path,
                                               f"LM Studio {fmt}".strip()))
    for repo in _subdirs(norm(hf_dir or hf_hub_dir())):
        kind, _, name = repo.name.partition("--")
        if kind in ("models", "datasets") and name:
            cat.items.append(_model_folder(f"hugging face: {name.replace('--', '/')}", repo.path,
                                           f"HF {kind[:-1]}"))
    _add_ollama(cat, norm(ollama_dir or os.path.join(HOME, ".ollama", "models")))
    cat.items.sort(key=lambda i: i.size, reverse=True)
    return cat


def _add_ollama(cat: Category, models_dir: str) -> None:
    """Ollama keeps models as shared blobs, so they are listed and removed through `ollama` itself."""
    if not os.path.isdir(models_dir):
        return
    ollama = find_tool("ollama")
    # `ollama list` can start the server, so only ask one that is already running
    if ollama and _cmd_out(["pgrep", "-x", "ollama"]) is not None:
        out = _cmd_out(["ollama", "list"], user=True)
        if out is not None:
            for name, size in parse_ollama_list(out):
                cat.items.append(Item(label=f"ollama: {name}", size=size, status=REVIEW,
                                      note="layers may be shared", command=[ollama, "rm", name], as_user=True,
                                      covers=models_dir))
            return
    size, last = dir_usage(models_dir)
    if size >= MiB:
        cat.items.append(Item(label="ollama: all models", size=size, status=PROTECTED,
                              note="start ollama to list", last_used=last, covers=models_dir))


# ---------------------------------------------------------------- browser code-sign clones (macOS)


_CLONE_RE = re.compile(r"\.code_sign_clone/([^/\n]+)")


def parse_lsof_clones(out: str) -> Set[str]:
    """Clone folder names held open by any process, from `lsof -Fn` output."""
    return {m.group(1) for line in out.splitlines() if line.startswith("n") for m in _CLONE_RE.finditer(line)}


def user_tmpdir() -> str:
    """The invoking user's per-user temp folder (…/T/)."""
    if not SUDO_USER and os.environ.get("TMPDIR"):
        return os.environ["TMPDIR"]
    return (_cmd_out(["getconf", "DARWIN_USER_TEMP_DIR"], user=True) or "").strip()


def detect_browser_clones(tmpdir: Optional[str] = None) -> Optional[Category]:
    """Chrome-family browsers clone their app bundle at launch and should delete it on exit.

    A crash, force-quit or restart with the browser open leaves the clone behind.
    """
    tmpdir = tmpdir if tmpdir is not None else user_tmpdir()
    if not tmpdir:
        return None
    base = os.path.join(os.path.dirname(norm(tmpdir).rstrip(os.sep)), "X")
    try:
        with os.scandir(base) as it:
            parents = sorted(e.path for e in it
                             if e.name.endswith(".code_sign_clone") and e.is_dir(follow_symlinks=False))
    except OSError:
        return None
    if not parents:
        return None
    out = _cmd_out(["lsof", "-nP", "-Fn"], timeout=120, any_rc=True)
    in_use = parse_lsof_clones(out) if out is not None else None
    cat = Category("browser-clones", "browser code-sign clones",
                   "the running browser keeps its own; the rest are leftovers from launches that didn't quit cleanly")
    for parent in parents:
        app = os.path.basename(parent)[: -len(".code_sign_clone")]
        with os.scandir(parent) as it:
            for e in it:
                if not e.is_dir(follow_symlinks=False):
                    continue
                size, _ = dir_usage(e.path)
                mtime = e.stat(follow_symlinks=False).st_mtime
                if in_use is None:
                    status, note = REVIEW, "couldn't check whether it's in use (lsof failed)"
                elif e.name in in_use:
                    status, note = PROTECTED, "in use"
                else:
                    status, note = PRESELECT, "orphaned"
                cat.items.append(Item(label=f"{app}/{e.name}", size=size, status=status, note=note,
                                      last_used=mtime, path=e.path, guard=parent, expect_name=e.name))
    return cat


# ---------------------------------------------------------------- docker


_DOCKER_UNITS = {"B": 1, "kB": 1e3, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12, "PB": 1e15}


def parse_docker_size(text: str) -> int:
    m = re.match(r"\s*([\d.]+)\s*([kKMGTP]?B)\b", text or "")
    return int(float(m.group(1)) * _DOCKER_UNITS[m.group(2)]) if m else 0


def parse_docker_df(out: str) -> Dict[str, Tuple[int, int]]:
    """{type: (size, reclaimable)} from `docker system df --format '{{json .}}'`."""
    res: Dict[str, Tuple[int, int]] = {}
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        res[str(row.get("Type", ""))] = (parse_docker_size(str(row.get("Size", ""))),
                                         parse_docker_size(str(row.get("Reclaimable", ""))))
    return res


def detect_docker() -> Optional[Category]:
    docker = find_tool("docker")
    if not docker:
        return None
    out = _cmd_out(["docker", "system", "df", "--format", "{{json .}}"], timeout=20, user=True)
    if out is None:
        return None  # the daemon isn't running
    df = parse_docker_df(out)
    cat = Category("docker", "docker", "Docker Desktop can take a while to shrink its disk image after a prune")

    def add(label: str, size: int, status: str, note: str, *args: str) -> None:
        cat.items.append(Item(label, size, status, note, command=[docker, *args] if args else None,
                              as_user=bool(args)))

    _, bc = df.get("Build Cache", (0, 0))
    if bc:
        add("build cache", bc, OPTIONAL, "rebuilt on the next docker build", "builder", "prune", "-f")
    _, cont = df.get("Containers", (0, 0))
    if cont:
        add("stopped containers", cont, OPTIONAL, "removes stopped containers", "container", "prune", "-f")
    img_size, img = df.get("Images", (0, 0))
    if img_size:
        add("dangling images", -1, OPTIONAL, "untagged layers only", "image", "prune", "-f")
    if img:
        add("unused images", img, REVIEW, "every image no container uses; you pull them again",
            "image", "prune", "-a", "-f")
    vol, _ = df.get("Local Volumes", (0, 0))
    if vol:
        add("volumes", vol, PROTECTED, "never touched: volumes hold data")
    return cat


# ---------------------------------------------------------------- time machine local snapshots (macOS)


_SNAP_FMT = "%Y-%m-%d-%H%M%S"


def _snap_ts(name: str) -> Optional[float]:
    try:
        return datetime.strptime(name, _SNAP_FMT).timestamp()
    except ValueError:
        return None


def parse_snapshots(out: str) -> List[str]:
    return sorted({m.group(1) for m in re.finditer(r"com\.apple\.TimeMachine\.(\d{4}-\d{2}-\d{2}-\d{6})", out)})


def parse_latest_backup(out: str) -> Optional[float]:
    found = re.findall(r"(\d{4}-\d{2}-\d{2}-\d{6})", out or "")
    return _snap_ts(found[-1]) if found else None


def detect_tm_snapshots() -> Optional[Category]:
    tmutil = find_tool("tmutil")
    if not tmutil:
        return None
    names = parse_snapshots(_cmd_out(["tmutil", "listlocalsnapshots", "/"]) or "")
    if not names:
        return None
    latest = parse_latest_backup(_cmd_out(["tmutil", "latestbackup"]) or "")
    running = bool(re.search(r"Running\s*=\s*1", _cmd_out(["tmutil", "status"]) or ""))
    when = datetime.fromtimestamp(latest).strftime("%m-%d %H:%M") if latest else ""
    cat = Category("tm-snapshots", "time machine local snapshots",
                   "they hold files deleted since they were taken; macOS also drops them after 24h "
                   "or when space runs low")
    for n in names:
        t = _snap_ts(n)
        if running and n == names[-1]:
            status, note = PROTECTED, "a backup is running"
        elif latest is None:
            status, note = REVIEW, "no completed backup found to compare with"
        elif t is not None and t <= latest:
            status, note = OPTIONAL, f"covered by backup {when}"
        else:
            status, note = PROTECTED, f"newer than the last completed backup ({when})"
        cat.items.append(Item(label=f"snapshot {n}", size=-1, status=status, note=note, last_used=t,
                              command=[tmutil, "deletelocalsnapshots", n]))
    return cat


# ---------------------------------------------------------------- where the space is (macOS)


SWAP_WARN = 0.25  # swap in use above this share of RAM: list the processes holding the most memory
TOP_MEMORY = 5
MACOS_ROLES = ("System", "Preboot", "Recovery", "Update", "xART", "Hardware", "Prelogin", "Installer")
# Free space of the volume holding argv[0], without and with what macOS can purge on demand.
PURGEABLE_JXA = ('ObjC.import("Foundation"); function run(argv) { '
                 'var a = $.NSURLVolumeAvailableCapacityKey, i = $.NSURLVolumeAvailableCapacityForImportantUsageKey; '
                 'var d = $.NSURL.fileURLWithPath(argv[0]).resourceValuesForKeysError($([a, i]), null); '
                 'return ObjC.unwrap(d.objectForKey(a)) + " " + ObjC.unwrap(d.objectForKey(i)); }')
_UNITS = {"B": 1, "K": 1024, "M": MiB, "G": GiB, "T": GiB * 1024}


@dataclass
class Space:
    total: int
    free: int
    groups: List[Tuple[str, int, str]] = field(default_factory=list)  # (label, bytes, detail)
    purgeable: Optional[int] = None        # macOS's estimate of what it can free on demand
    ram: int = 0
    swap_total: int = 0
    swap_used: int = 0
    boot: Optional[float] = None
    top_memory: List[Tuple[int, int, str]] = field(default_factory=list)  # (pid, bytes, command)

    @property
    def swap_high(self) -> bool:
        return self.ram > 0 and self.swap_used >= SWAP_WARN * self.ram


def _size(num: str, unit: str) -> int:
    return int(float(num) * _UNITS[unit])


def parse_df_device(text: str) -> Optional[str]:
    """Device of `df -P <path>` without /dev/, e.g. disk3s5."""
    fields = text.strip().splitlines()[-1].split() if text.strip() else []
    return fields[0][len("/dev/"):] if fields and fields[0].startswith("/dev/") else None


def parse_apfs_container(text: str, device: str) -> Optional[Tuple[int, int, List[Tuple[str, str, int]]]]:
    """(size, free, [(role, name, bytes in use)]) of the container holding a volume, from
    `diskutil apfs list -plist`."""
    for c in plistlib.loads(text.encode()).get("Containers", []):
        if any(v.get("DeviceIdentifier") == device for v in c.get("Volumes", [])):
            vols = [((v.get("Roles") or [""])[0], v.get("Name", "?"), int(v.get("CapacityInUse", 0)))
                    for v in c.get("Volumes", [])]
            return int(c["CapacityCeiling"]), int(c["CapacityFree"]), vols
    return None


def group_volumes(vols: List[Tuple[str, str, int]]) -> List[Tuple[str, int, str]]:
    """Data, swap and one row for macOS's own volumes; any other volume keeps its name."""
    groups: List[Tuple[str, int, str]] = []
    for role, name, size in vols:
        if role == "Data":
            groups.append(("data", size, "your files, apps and local snapshots"))
        elif role == "VM":
            groups.append(("swap", size, ""))
        elif role not in MACOS_ROLES:
            groups.append((name, size, f"{role or 'other'} volume"))
    system = [(role, size) for role, _, size in vols if role in MACOS_ROLES]
    if system:
        groups.append(("macOS", sum(s for _, s in system), ", ".join(f"{r} {human(s)}" for r, s in system)))
    return sorted(groups, key=lambda g: g[1], reverse=True)


def parse_sysctl(text: str) -> Tuple[int, int, int, Optional[float]]:
    """(RAM, swap total, swap used, boot time) from `sysctl -n hw.memsize vm.swapusage kern.boottime`."""
    ram = re.match(r"\s*(\d+)\s*$", text.splitlines()[0]) if text.strip() else None
    swap = re.search(r"total = ([\d.]+)([KMGT])\s+used = ([\d.]+)([KMGT])", text)
    boot = re.search(r"sec = (\d+)", text)
    return (int(ram.group(1)) if ram else 0,
            _size(swap.group(1), swap.group(2)) if swap else 0,
            _size(swap.group(3), swap.group(4)) if swap else 0,
            float(boot.group(1)) if boot else None)


_TOP_RE = re.compile(r"^\s*(\d+)\s+([\d.]+)([BKMGT])[+-]?\s+(.+?)\s*$")


def parse_top_memory(text: str) -> List[Tuple[int, int, str]]:
    """(pid, memory, command) rows of `top -l 1 -stats pid,mem,command`."""
    rows: List[Tuple[int, int, str]] = []
    table = False
    for line in text.splitlines():
        if line.lstrip().startswith("PID"):
            table = True
            continue
        m = _TOP_RE.match(line) if table else None
        if m:
            rows.append((int(m.group(1)), _size(m.group(2), m.group(3)), m.group(4)))
    return rows


def parse_purgeable(text: str) -> Optional[int]:
    nums = re.findall(r"\d+", text)
    return max(0, int(nums[1]) - int(nums[0])) if len(nums) >= 2 else None


def space_overview() -> Optional[Space]:
    """How the disk holding the home folder is used, volume by volume (macOS only)."""
    if not IS_MAC:
        return None
    du = shutil.disk_usage(HOME)
    sp = Space(total=du.total, free=du.free)
    # diskutil info wants a mount point or device, not a folder: take the home folder's device from df
    device = parse_df_device(_cmd_out(["df", "-P", HOME]) or "")
    listing = _cmd_out(["diskutil", "apfs", "list", "-plist"]) if device else None
    found = parse_apfs_container(listing, device) if listing else None
    if found:
        sp.total, sp.free, vols = found
        sp.groups = group_volumes(vols)
    sp.ram, sp.swap_total, sp.swap_used, sp.boot = parse_sysctl(
        _cmd_out(["sysctl", "-n", "hw.memsize", "vm.swapusage", "kern.boottime"]) or "")
    if sp.swap_high:
        sp.top_memory = parse_top_memory(_cmd_out(
            ["top", "-l", "1", "-o", "mem", "-n", str(TOP_MEMORY), "-stats", "pid,mem,command"]) or "")
    sp.purgeable = parse_purgeable(_cmd_out(["osascript", "-l", "JavaScript", "-e", PURGEABLE_JXA, HOME]) or "")
    return sp


def swap_detail(sp: Space, now: float) -> str:
    parts = [f"{human(sp.swap_used)} of {human(sp.swap_total)} in use"]
    if sp.ram:
        parts.append(f"RAM {human(sp.ram)}")
    if sp.boot:
        parts.append(f"up {int((now - sp.boot) // DAY)}d")
    return ", ".join(parts)


def space_lines(sp: Space, now: Optional[float] = None) -> List[str]:
    """Plain-text breakdown of the disk: what each part is and what frees it."""
    now = now or time.time()
    lines = [f"where the space is   disk {human(sp.total)}"]
    groups = list(sp.groups)
    if not any(g[0] == "swap" for g in groups) and sp.swap_total:
        groups.append(("swap", sp.swap_total, ""))
    for label, size, detail in groups:
        if label == "swap":
            detail = swap_detail(sp, now)
        lines.append(f"  {label:<8} {human(size):>8}   {detail}")
    extra = f"plus purgeable {human(sp.purgeable)} macOS frees on demand (snapshots, caches)" if sp.purgeable else ""
    lines.append(f"  {'free':<8} {human(sp.free):>8}   {extra}".rstrip())
    if sp.swap_high:
        who = ", ".join(f"{cmd} {human(size)} (pid {pid})" for pid, size, cmd in sp.top_memory[:3])
        lines.append("  swap is high: restarting what holds the memory, or a reboot, frees it")
        if who:
            lines.append(f"  most memory: {who}")
    return lines


# ---------------------------------------------------------------- scan


def scan(cfg: Config, progress: Optional[Progress] = None) -> Tuple[List[Category], List[str]]:
    now = time.time()
    cats: List[Category] = []
    warnings: List[str] = []
    DENIED.reset()

    def safe(name: str, fn: Callable[[], object]) -> object:
        try:
            return fn()
        except Exception as e:  # one broken detector must not end the whole scan
            warnings.append(f"{name}: {e}")
            return None

    def keep(result: object) -> None:
        for c in result if isinstance(result, list) else [result]:
            if isinstance(c, Category) and c.items:
                cats.append(c)

    walked = safe("walk", lambda: walk_roots(cfg, progress, skip=tool_dirs()))
    found, big = walked if isinstance(walked, tuple) else ([], [])
    keep(safe("project leftovers", lambda: detect_artifacts(cfg, found, now, progress)))
    keep(safe("big files", lambda: detect_big_files(big)))
    if progress:
        progress.show("checking tool caches")
    keep(safe("tool caches", detect_caches))
    if progress:
        progress.show("checking AI models")
    keep(safe("AI models", detect_models))
    keep(safe("terraform versions", lambda: detect_tf_versions(now)))
    if IS_MAC:
        if progress:
            progress.show("checking the Trash")
        keep(safe("trash", detect_trash))
        if progress:
            progress.show("checking browser leftovers")
        keep(safe("browser clones", detect_browser_clones))
        keep(safe("time machine", detect_tm_snapshots))
    if "docker" not in cfg.skip:
        if progress:
            progress.show("checking docker")
        keep(safe("docker", detect_docker))
    cats.sort(key=lambda c: c.total(), reverse=True)
    return cats, warnings + DENIED.warnings()


# ---------------------------------------------------------------- the whole disk (view only)


SKIPPABLE = {"apps": "apps and their data", "system": "macOS, system and other users",
             "docker": "asking Docker what can go", "sizes": "sizing the disk altogether"}
ROCK_MIN = 100 * MiB          # smaller files and folders are only counted in their parent
ROCK_SHOW = GiB               # smallest entry in the --rocks printout
ROCK_PRINT_DEPTH = 3
CHANGE_MIN = 500 * MiB        # smaller changes between reports are not listed
# Counted as one total: their contents are never listed or saved.
SENSITIVE = frozenset({".ssh", ".aws", ".gnupg", ".azure", ".kube", "gcloud"})
SF_DATALESS = 0x40000000      # macOS: a cloud folder that isn't downloaded; listing it would fetch it


@dataclass
class Rock:
    name: str
    size: int                                # allocated bytes, everything inside included
    is_dir: bool = True
    children: List["Rock"] = field(default_factory=list)
    change: int = 0                          # bytes grown or freed since the report compared with


WORKERS = 4                   # folders read at once; more was slower (contention), one is 3x slower


class _Walk:
    """State shared by the threads that size one tree. Threads only read; the caller draws."""

    def __init__(self, root_dev: int, keep: int, skip: Set[str]) -> None:
        self.dev, self.keep, self.skip = root_dev, keep, skip
        self.todo: "queue.LifoQueue" = queue.LifoQueue()
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.stop = False
        self.pending = self.dirs = self.bytes = 0
        self.path = ""
        self.linked: Set[Tuple[int, int]] = set()
        self.nodes: List[Tuple[Rock, Optional[Rock]]] = []   # (folder, its parent), parents first
        self.error: Optional[BaseException] = None

    def add(self, path: str, node: Rock, parent: Optional[Rock]) -> None:
        with self.lock:
            self.pending += 1
            self.nodes.append((node, parent))
        self.todo.put((path, node))

    def read(self, path: str, node: Rock) -> None:
        try:
            with os.scandir(path) as it:
                entries = list(it)
        except OSError as err:
            DENIED.note(path, err)
            return
        size = node.size
        for e in entries:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                if st.st_dev != self.dev or e.path in self.skip:
                    continue  # another file system, or left out on request
                if getattr(st, "st_flags", 0) & SF_DATALESS:
                    node.size += _alloc(st)
                    continue
                self.add(e.path, Rock(e.name, _alloc(st)), node)
                continue
            if st.st_nlink > 1:
                with self.lock:
                    key = (st.st_dev, st.st_ino)
                    if key in self.linked:
                        continue
                    self.linked.add(key)
            used = _alloc(st)
            node.size += used
            if used >= self.keep:
                node.children.append(Rock(e.name, used, False))
        with self.lock:
            self.dirs += 1
            self.bytes += node.size
            self.path = path

    def work(self) -> None:
        while True:
            item = self.todo.get()
            if item is None:
                return
            try:
                if not self.stop:
                    self.read(*item)
            except BaseException as e:  # hand it to the caller; a lost count would hang the scan
                self.error, self.stop = e, True
            finally:
                with self.lock:
                    self.pending -= 1
                    if not self.pending:
                        self.done.set()


def walk_sizes(root: str, progress: Optional[Progress] = None, keep: int = ROCK_MIN,
               skip: Optional[Set[str]] = None, workers: int = WORKERS) -> Rock:
    """Size every folder under root from file system metadata. No file is ever opened.

    Entries of at least keep bytes stay in the tree; smaller ones only add to their parent.
    Folders in skip are not entered.
    """
    st = os.lstat(root)
    walk = _Walk(st.st_dev, keep, skip or set())
    top = Rock(os.path.basename(root), _alloc(st))
    walk.add(root, top, None)
    threads = [threading.Thread(target=walk.work, daemon=True) for _ in range(max(1, workers))]
    for t in threads:
        t.start()
    try:
        while not walk.done.wait(0.1):
            if progress:
                progress.update(walk.dirs, walk.bytes, short(walk.path))
    finally:
        walk.stop = True      # on Ctrl-C the workers drain the queue without reading
        for _ in threads:
            walk.todo.put(None)
    for t in threads:
        t.join()
    if walk.error:
        raise walk.error
    if progress:
        progress.dirs, progress.bytes = walk.dirs, walk.bytes
    # children were added after their parents, so going backwards completes each folder before its parent
    for node, parent in reversed(walk.nodes):
        if node.name in SENSITIVE or PACKAGE_RE.search(node.name):
            node.children = []
        node.children.sort(key=lambda c: (-c.size, c.name))
        if parent is not None:
            parent.size += node.size
            if node.size >= keep:
                parent.children.append(node)
    return top


# -- saved size reports, to see what grew


REPORT_DAYS = 7               # days with a report that are kept
REPORT_PER_DAY = 3            # the first of the day and the most recent ones
REPORT_DEPTH = 8
REPORT_SCOPE = "disk"         # reports of another scope (the earlier home-only ones) aren't compared
_REPORT_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-\d{6}\.json$")


def report_dir() -> str:
    return os.path.join(HOME, ".local", "state", "reclaim", "reports")


def flatten(tree: Rock, depth: int = REPORT_DEPTH) -> Dict[str, int]:
    """{folder path relative to the tree: size}. Folders only, so no file names get saved."""
    out = {".": tree.size}

    def add(node: Rock, prefix: str, level: int) -> None:
        for c in node.children:
            if c.is_dir:
                out[prefix + c.name] = c.size
                if level < depth:
                    add(c, prefix + c.name + "/", level + 1)

    add(tree, "", 1)
    return out


def _owner() -> Optional[Tuple[int, int]]:
    """Under sudo, who the report files should belong to."""
    if not SUDO_USER:
        return None
    try:
        import pwd
        p = pwd.getpwnam(SUDO_USER)
    except (ImportError, KeyError):
        return None
    return p.pw_uid, p.pw_gid


def _make_private_dir(path: str, owner: Optional[Tuple[int, int]]) -> None:
    missing = []
    p = path
    while not os.path.lexists(p):
        missing.append(p)
        p = os.path.dirname(p)
    # as root, never write through a link someone else could have pointed elsewhere
    if owner and os.path.realpath(path) != path:
        raise OSError(f"{short(path)} goes through a symlink; not writing there as root")
    for d in reversed(missing):
        os.mkdir(d, 0o700)
        if owner:
            os.lchown(d, *owner)


def list_reports(rdir: str) -> List[str]:
    """Report file names, oldest first."""
    try:
        with os.scandir(rdir) as it:
            return sorted(e.name for e in it if _REPORT_RE.match(e.name) and e.is_file(follow_symlinks=False))
    except OSError:
        return []


def load_report(path: str) -> Optional[dict]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    ok = isinstance(data, dict) and isinstance(data.get("folders"), dict) and "time" in data
    return data if ok else None


def comparable(path: str) -> Optional[dict]:
    data = load_report(path)
    return data if data and data.get("scope") == REPORT_SCOPE else None


def last_run(rdir: str) -> LastRun:
    """Size, folder count and duration of the newest report's scan."""
    for name in reversed(list_reports(rdir)):
        data = comparable(os.path.join(rdir, name))
        if data:
            return LastRun(int(data["folders"].get(".", 0)), int(data.get("dirs", 0)),
                           float(data.get("seconds", 0)))
    return LastRun()


def baseline_report(rdir: str, now: float) -> Optional[dict]:
    """What to compare with: the newest report from an earlier day, else the newest one."""
    names = list_reports(rdir)
    today = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    earlier = [n for n in names if _REPORT_RE.match(n).group(1) < today]
    for name in list(reversed(earlier)) + list(reversed(names)):
        data = comparable(os.path.join(rdir, name))
        if data:
            return data
    return None


def prune_reports(rdir: str, days: int = REPORT_DAYS, per_day: int = REPORT_PER_DAY) -> None:
    """Keep the last `days` days that have a report; per day the first and the latest per_day - 1."""
    by_day: Dict[str, List[str]] = {}
    for name in list_reports(rdir):
        by_day.setdefault(_REPORT_RE.match(name).group(1), []).append(name)
    keep: Set[str] = set()
    for day in sorted(by_day)[-days:]:
        names = by_day[day]
        keep.update(names[:1] + names[1:][-(per_day - 1):])
    for names in by_day.values():
        for name in names:
            if name not in keep:
                os.remove(os.path.join(rdir, name))


def save_report(folders: Dict[str, int], unreadable: int, now: float, rdir: Optional[str] = None,
                dirs: int = 0, seconds: float = 0.0) -> str:
    rdir = rdir or report_dir()
    owner = _owner()
    _make_private_dir(rdir, owner)
    path = os.path.join(rdir, datetime.fromtimestamp(now).strftime("%Y-%m-%d-%H%M%S") + ".json")
    if os.path.lexists(path):
        os.remove(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        if owner:
            os.fchown(fh.fileno(), *owner)
        json.dump({"scope": REPORT_SCOPE, "time": now, "as_root": IS_ROOT, "unreadable": unreadable, "dirs": dirs,
                   "seconds": round(seconds, 1), "folders": folders}, fh)
    prune_reports(rdir)
    return path


def report_changes(old: Dict[str, int], new: Dict[str, int],
                   minimum: int = CHANGE_MIN) -> List[Tuple[str, int]]:
    """(folder, bytes grown or freed), largest first. A folder whose change is nearly all inside one
    listed subfolder is left out, so each change shows once, as deep as it goes."""
    delta = {k: new.get(k, 0) - old.get(k, 0) for k in set(old) | set(new)}
    big = [k for k, d in delta.items() if k != "." and abs(d) >= minimum]
    out = []
    for k in big:
        d = delta[k]
        if not any(c.startswith(k + "/") and delta[c] * d > 0 and abs(delta[c]) >= 0.8 * abs(d) for c in big):
            out.append((k, d))
    return sorted(out, key=lambda x: (-abs(x[1]), x[0]))


# -- the account: every used byte is in one row


# home folders that usually hold code
CODE_DIRS = ("git", "go", "src", "code", "projects", "dev", "Developer", "repos", "work", "workspace")
APP_DATA_DIRS = ("Application Support", "Caches", "Containers", "Group Containers", "Logs", "HTTPStorages",
                 "WebKit", "Saved Application State")
DOCKER_DATA = os.path.join("Library", "Containers", "com.docker.docker")
_BUNDLE_RE = re.compile(r"^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)+$")


def volume_root() -> Tuple[str, str]:
    """(folder to walk, what its paths are called). On macOS your files are all on the Data volume,
    which is mounted aside and linked into / folder by folder."""
    data = "/System/Volumes/Data"
    if IS_MAC and os.path.isdir(data):
        return data, os.sep
    return os.sep, os.sep


@dataclass
class Row:
    """A part of the disk that reclaim shows and never deletes from."""
    section: str                       # "view" or "not counted"
    label: str
    size: int                          # allocated bytes; -1 = not sized
    note: str = ""
    tree: Optional[Rock] = None        # what → opens


@dataclass
class Disk:
    used: int                                              # bytes in use on the data volume
    rows: List[Row] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)
    since: Optional[float] = None                          # time of the report compared with
    changes: List[Tuple[str, int]] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


def read_app_info(app: str) -> Tuple[str, str]:
    """(bundle id, name) from an app's Info.plist: the only file reclaim opens during a scan.

    Nothing else in it is kept, and a plist that is a link to somewhere else is left alone.
    """
    plist = os.path.join(app, "Contents", "Info.plist")
    try:
        st = os.lstat(plist)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MiB:
            return "", ""
        if os.path.realpath(plist) != os.path.join(os.path.realpath(app), "Contents", "Info.plist"):
            return "", ""
        fd = os.open(plist, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as fh:
            data = plistlib.load(fh)
        bundle, name = data.get("CFBundleIdentifier"), data.get("CFBundleName")
    except Exception:  # unreadable or malformed: the app just isn't matched
        return "", ""
    bundle = bundle if isinstance(bundle, str) and _BUNDLE_RE.match(bundle) else ""
    return bundle, name if isinstance(name, str) else ""


def installed_apps(folders: List[str]) -> List[Tuple[str, str]]:
    """(folder name without .app, path) of apps in the folders, one level of subfolders included."""
    apps = []
    for folder in folders:
        for e in _subdirs(folder):
            if e.name.endswith(".app"):
                apps.append((e.name[:-4], e.path))
            else:
                apps += [(x.name[:-4], x.path) for x in _subdirs(e.path) if x.name.endswith(".app")]
    return apps


def _chain(tree: Rock, rel: str) -> List[Rock]:
    """The nodes from tree down towards rel, as far as the tree goes."""
    chain = [tree]
    for part in rel.split(os.sep):
        node = next((c for c in chain[-1].children if c.name == part), None)
        if node is None:
            break
        chain.append(node)
    return chain


def detach(tree: Rock, rel: str) -> Optional[Rock]:
    """Take the node at rel out of the tree, sizes of the folders above included."""
    chain = _chain(tree, rel)
    if len(chain) != len(rel.split(os.sep)) + 1:
        return None
    node = chain[-1]
    chain[-2].children = [c for c in chain[-2].children if c is not node]
    for parent in chain[:-1]:
        parent.size -= node.size
    return node


def carve(tree: Rock, rel: str, size: int) -> None:
    """Take out what reclaim already lists at rel, so it isn't counted twice."""
    if detach(tree, rel) is None:  # too small to be in the tree: only the folders above shrink
        for node in _chain(tree, rel):
            node.size = max(0, node.size - size)


def prune(node: Rock, keep: int) -> None:
    """Drop entries that became too small to show; their bytes stay counted in the folder."""
    node.children = sorted((c for c in node.children if c.size >= keep), key=lambda c: (-c.size, c.name))
    for c in node.children:
        prune(c, keep)


def _group(name: str, nodes: List[Rock]) -> Rock:
    nodes = sorted(nodes, key=lambda n: (-n.size, n.name))
    return Rock(name, sum(n.size for n in nodes), children=nodes)


def group_apps(tree: Rock, apps: List[Tuple[str, str]], library: str,
               roots: List[Tuple[str, str]]) -> Rock:
    """Each app with its bundle and data folders in one entry; the rest of roots as they are.

    Data is matched by bundle id. A folder that only shares the app's name is a guess and says so.
    """
    data = []                                              # (folder name, path in tree)
    for kind in APP_DATA_DIRS:
        chain = _chain(tree, os.path.join(library, kind))
        if len(chain) == len(os.path.join(library, kind).split(os.sep)) + 1:
            data += [(c.name, os.path.join(library, kind, c.name)) for c in chain[-1].children if c.is_dir]
    info = [(stem, path, *read_app_info(path)) for stem, path in apps]
    owner: Dict[str, Tuple[int, bool]] = {}                # data path -> (app, guessed)
    for name, rel in data:
        low = name.lower()
        ids = [(len(b), n) for n, (_, _, b, _) in enumerate(info)
               if b and (low == b.lower() or low.startswith(b.lower() + ".") or low.endswith("." + b.lower()))]
        if ids:
            owner[rel] = (max(ids)[1], False)
            continue
        named = [n for n, (stem, _, _, title) in enumerate(info) if low in (stem.lower(), title.lower())]
        if named:
            owner[rel] = (named[0], True)
    entries = []
    for n, (stem, path, _, _) in enumerate(info):
        parts = []
        bundle = next((b for b in (detach(tree, os.path.join(base_rel, os.path.relpath(path, base)))
                                   for base_rel, base in roots
                                   if path.startswith(base + os.sep)) if b), None)
        if bundle:
            bundle.name = "the app itself"
            parts.append(bundle)
        guessed = False
        for rel, (app, guess) in owner.items():
            node = detach(tree, rel) if app == n else None
            if node:
                node.name, guessed = os.path.relpath(rel, library), guessed or guess
                parts.append(node)
        if parts:
            entries.append(_group(stem + (" (by name)" if guessed else ""), parts))
    for base_rel, base in roots:
        rest = detach(tree, base_rel)
        if rest and rest.size > 0:
            rest.name = f"other in {short(base)}"
            entries.append(rest)
    return _group("apps and their data", entries)


def _partial(denied: List[Tuple[str, bool]]) -> str:
    """Note for a row with folders that couldn't be read. denied: (path, blocked by privacy)."""
    sudo = sum(1 for _, privacy in denied if not privacy)
    blocked = len(denied) - sudo
    parts = []
    if sudo:
        parts.append(f"{sudo} folder(s) " + ("unreadable" if IS_ROOT else "need sudo"))
    if blocked:
        parts.append(f"{blocked} blocked by macOS privacy")
    return "partial: " + ", ".join(parts) if parts else ""


def unseen_row(disk: Disk, cats: List[Category]) -> Row:
    """What no other row holds, so that the rows add up to what is used."""
    rest = disk.used - listed_size(cats) - sum(r.size for r in disk.rows if r.size > 0)
    why = "snapshots, folders that couldn't be read"
    if disk.skipped:
        why += ", skipped parts"
    if rest < 0:
        why = "APFS clones are counted more than once, so rows add up to more than is used"
    return Row("not counted", "not visible", max(0, rest), why)


def listed_size(cats: List[Category]) -> int:
    """What the clean-up categories hold. Docker's share is inside its disk image, counted on its own."""
    return sum(c.total() for c in cats if c.key != "docker")


def disk_rows(disk: Disk, cats: List[Category]) -> List[Row]:
    return disk.rows + [unseen_row(disk, cats)]


def _set_changes(node: Rock, before: Dict[str, int], prefix: str = "", level: int = 1) -> None:
    for c in node.children:
        if c.is_dir and level <= REPORT_DEPTH:
            c.change = c.size - before.get(prefix + c.name, 0)
            _set_changes(c, before, prefix + c.name + "/", level + 1)


def scan_disk(cats: List[Category], cfg: Config, progress: Optional[Progress] = None, used: int = 0,
              rdir: Optional[str] = None, now: Optional[float] = None) -> Disk:
    """Size the whole data volume, save a report, and split what reclaim can't clean into rows."""
    DENIED.reset()
    root, logical = volume_root()
    rdir = rdir or report_dir()

    def rel(path: str) -> str:
        return os.path.relpath(path, logical)

    def physical(path: str) -> str:
        return os.path.join(root, rel(path))

    apps_dir = os.path.join(logical, "Applications")
    home_apps = os.path.join(HOME, "Applications")
    home_library = os.path.join(HOME, "Library")
    shared = os.path.join(logical, "Library", "Application Support")
    app_roots = [apps_dir, home_apps, home_library, shared]
    skip: Set[str] = set()
    if "apps" in cfg.skip:
        skip.update(physical(p) for p in app_roots)
    if "system" in cfg.skip:
        users = os.path.dirname(HOME)
        for folder, keep_names in ((logical, {rel(users).split(os.sep)[0], "Applications"}),
                                   (users, {os.path.basename(HOME)})):
            base = os.path.join(root, rel(folder)) if folder != logical else root
            skip.update(e.path for e in _subdirs(base) if e.name not in keep_names)
    if progress:
        progress.start("sizing", last_run(rdir))
    began = time.monotonic()
    tree = walk_sizes(root, progress, keep=ROCK_MIN, skip=skip)
    tree.name = logical
    denied = [(logical if p == root else os.path.join(logical, os.path.relpath(p, root)), privacy)
              for paths, privacy in ((DENIED.no_permission, False), (DENIED.privacy, True)) for p in paths]

    disk = Disk(used or shutil.disk_usage(HOME).total - shutil.disk_usage(HOME).free,
                skipped=sorted(cfg.skip), warnings=DENIED.warnings())
    now = now or time.time()
    folders = flatten(tree)
    old = baseline_report(rdir, now)
    if old:
        disk.since = old["time"]
        disk.changes = report_changes(old["folders"], folders)
        _set_changes(tree, old["folders"])
        if (old.get("as_root"), old.get("unreadable")) != (IS_ROOT, len(denied)):
            disk.warnings.append("the earlier report could read a different set of folders (sudo or "
                                 "privacy settings), so some changes may not be real")
    if cfg.skip & {"apps", "system"}:
        disk.changes, disk.since = [], None               # a skipped part would look like it was freed
    else:
        try:
            save_report(folders, len(denied), now, rdir, progress.dirs if progress else 0,
                        time.monotonic() - began)
        except OSError as e:
            disk.warnings.append(f"size report not saved: {e}")

    # take what the categories list out of the tree, deepest first
    places: Dict[str, int] = {}
    for c in cats:
        if c.key == "docker":
            continue
        for i in c.items:
            place = i.covers or i.path
            if place and i.size > 0 and is_under(place, [logical]) and not is_under(physical(place), list(skip)):
                places[place] = places.get(place, 0) + i.size
    for place in sorted(places, key=lambda p: -p.count(os.sep)):
        carve(tree, rel(place), places[place])
    prune(tree, ROCK_MIN)

    docker = detach(tree, rel(os.path.join(HOME, DOCKER_DATA)))
    home_rel = rel(HOME)
    if "apps" in cfg.skip:
        apps = None
    else:
        apps = group_apps(tree, installed_apps([apps_dir, home_apps]), rel(home_library),
                          [(rel(p), p) for p in app_roots])
    code = []
    for name in CODE_DIRS:
        node = detach(tree, os.path.join(home_rel, name))
        if node:
            node.name = "~/" + name
            code.append(node)
    home = detach(tree, home_rel)

    def inside(path: str, dirs: List[str]) -> bool:
        return is_under(path, dirs)

    areas = {
        "docker": [os.path.join(HOME, DOCKER_DATA)],
        "apps": app_roots,
        "code": [os.path.join(HOME, n) for n in CODE_DIRS],
        "home": [HOME],
    }
    notes: Dict[str, List[Tuple[str, bool]]] = {}
    for path, privacy in denied:
        area = next((a for a, dirs in areas.items() if inside(path, dirs)), "system")
        notes.setdefault(area, []).append((path, privacy))

    def view(area: str, label: str, node: Optional[Rock]) -> None:
        if area in cfg.skip:
            disk.rows.append(Row("view", label, -1, f"skipped: --skip {area}"))
        elif node is not None and node.size > 0:
            disk.rows.append(Row("view", label, node.size, _partial(notes.get(area, [])), node))

    view("apps", "apps and their data", apps)
    view("code", "code", _group("code", code) if code else None)
    view("home", "other files in home", home)
    view("system", "macOS, system and other users", tree)
    if docker is not None:
        running = any(c.key == "docker" for c in cats)
        if running:
            disk.rows.append(Row("view", "docker", docker.size,
                                 "disk image; clean what's unused in the docker category", docker))
        else:
            why = "--skip docker" if "docker" in cfg.skip else "Docker is not running"
            disk.rows.append(Row("not counted", "docker", docker.size,
                                 f"skipped: {why} (size of its disk image)", docker))
    return disk


def signed(n: int) -> str:
    return ("+" if n >= 0 else "-") + human(abs(n))


def disk_lines(disk: Disk, cats: List[Category], limit: int = 10, depth: int = ROCK_PRINT_DEPTH) -> List[str]:
    lines = [f"the whole disk   {human(disk.used)} used   (sizes from metadata)"]
    if cats:
        lines.append(f"  {human(listed_size(cats)):>8}  can be cleaned or reviewed (the categories)")

    def add(node: Rock, level: int) -> None:
        big = [c for c in node.children if c.size >= ROCK_SHOW]
        shown = big if limit == 0 else big[:limit]
        for c in shown:
            lines.append(f"  {human(c.size):>8}  {'  ' * level}{c.name}{'/' if c.is_dir else ''}")
            if level + 1 < depth:
                add(c, level + 1)
        if len(big) > len(shown):
            lines.append(f"  {'':>8}  {'  ' * level}... {len(big) - len(shown)} more")

    section = ""
    for row in disk_rows(disk, cats):
        if row.section != section:
            section = row.section
            lines.append("view only" if section == "view" else "not counted above")
        size = human(row.size) if row.size >= 0 else "n/a"
        lines.append(f"  {size:>8}  {row.label}" + (f"   ({row.note})" if row.note else ""))
        if row.tree and row.section == "view":
            add(row.tree, 1)
    if disk.since:
        lines += ["", f"changed since {datetime.fromtimestamp(disk.since).strftime('%Y-%m-%d %H:%M')}"]
        shown_changes = disk.changes if limit == 0 else disk.changes[:limit * 2]
        lines += [f"  {signed(d):>9}  {short(os.path.join(volume_root()[1], name))}/" for name, d in shown_changes]
        if not disk.changes:
            lines.append(f"  nothing by {human(CHANGE_MIN)} or more")
        elif len(disk.changes) > len(shown_changes):
            lines.append(f"  ... {len(disk.changes) - len(shown_changes)} more")
    return lines


def disk_note(disk: Disk) -> str:
    """One line for the picker: what changed most."""
    if not disk.since:
        return ""
    when = datetime.fromtimestamp(disk.since).strftime("%m-%d %H:%M")
    if not disk.changes:
        return f"nothing changed by {human(CHANGE_MIN)} or more since {when}"
    name, d = disk.changes[0]
    more = f", {len(disk.changes) - 1} more" if len(disk.changes) > 1 else ""
    return f"since {when}: {signed(d)} {short(os.path.join(volume_root()[1], name))}/{more}"


def disk_json(disk: Disk, cats: List[Category]) -> dict:
    return {
        "used": disk.used,
        "listed": listed_size(cats),
        "rows": [asdict(row) for row in disk_rows(disk, cats)],
        "skipped": disk.skipped,
        "since": disk.since,
        "changes": [{"folder": name, "bytes": d} for name, d in disk.changes],
        "warnings": disk.warnings,
    }


# ---------------------------------------------------------------- delete


class Refused(Exception):
    pass


FORBIDDEN = frozenset({os.sep, HOME, "/Users", "/home", "/private", "/var", "/System", "/Library",
                       "/Applications", "/usr", "/opt", "/etc"})


def check_path(item: Item, cfg: Config) -> str:
    """Re-check an rm target right before deleting it. Returns the path or raises Refused."""
    p = item.path
    if not p or not os.path.isabs(p):
        raise Refused("not an absolute path")
    if not os.path.lexists(p):
        raise Refused("no longer exists")
    if os.path.islink(p):
        raise Refused("is a symlink now")
    if os.path.realpath(p) != p:
        raise Refused("path now goes through a symlink")
    if p in FORBIDDEN or p in cfg.roots or p.count(os.sep) < 3:
        raise Refused("too close to the top of the disk")
    if item.guard and not p.startswith(item.guard.rstrip(os.sep) + os.sep):
        raise Refused("outside the folder it was found in")
    if item.expect_name and os.path.basename(p) != item.expect_name:
        raise Refused("name changed")
    return p


def _rm(path: str) -> None:
    if not os.path.isdir(path) or os.path.islink(path):
        os.remove(path)
        return

    def retry(func: Callable[[str], object], p: str) -> None:
        # Read-only folders (e.g. a Go module cache): make writable, try once more.
        os.chmod(os.path.dirname(p), stat.S_IRWXU)
        if os.path.isdir(p) and not os.path.islink(p):
            os.chmod(p, stat.S_IRWXU)
        func(p)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=lambda f, p, e: retry(f, p))
    else:
        shutil.rmtree(path, onerror=lambda f, p, e: retry(f, p))


@dataclass
class Result:
    item: Item
    ok: bool
    message: str


def execute(items: List[Item], cfg: Config,
            on_progress: Optional[Callable[[int, int, Item], None]] = None) -> List[Result]:
    results: List[Result] = []
    for n, it in enumerate(items, 1):
        if on_progress:
            on_progress(n, len(items), it)
        if not it.selectable:
            results.append(Result(it, False, "protected"))
            continue
        try:
            if it.command:
                cmd = as_user(it.command) if it.as_user else it.command
                r = _run(cmd, capture_output=True, text=True, timeout=1800)
                if r.returncode == 0:
                    results.append(Result(it, True, "done"))
                else:
                    lines = (r.stderr or r.stdout or "").strip().splitlines()
                    results.append(Result(it, False, lines[-1] if lines else f"exit {r.returncode}"))
            elif it.path:
                _rm(check_path(it, cfg))
                results.append(Result(it, True, "deleted"))
            else:
                results.append(Result(it, False, "nothing to do"))
        except Refused as e:
            results.append(Result(it, False, f"refused: {e}"))
        except Exception as e:
            results.append(Result(it, False, str(e)))
    return results


# ---------------------------------------------------------------- report


def headline() -> str:
    du = shutil.disk_usage(HOME)
    who = f"   (as root for {SUDO_USER})" if SUDO_USER else ""
    return f"disk-reclaim {__version__}   {human(du.free)} free of {human(du.total)}{who}"


def print_report(cats: List[Category], limit: int, out=None, space: Optional[Space] = None,
                 disk: Optional[Disk] = None) -> None:
    out = out or sys.stdout
    now = time.time()
    print(headline() + "\n", file=out)
    if space:
        print("\n".join(space_lines(space, now)) + "\n", file=out)
    if disk:
        print("\n".join(disk_lines(disk, cats, limit, depth=2)) + "\n", file=out)
    if not cats:
        print("nothing found to reclaim", file=out)
        return
    for c in cats:
        total = human(c.total()) if c.size_known() else "?"
        print(f"{c.title}   {total} in {len(c.items)} item(s), selected by default {human(c.selected_size())}",
              file=out)
        print(f"  {c.hint}", file=out)
        items = sorted(c.items, key=lambda i: i.size, reverse=True)
        shown = items if limit == 0 else items[:limit]
        for i in shown:
            mark = "x" if i.selected else ("-" if i.status == PROTECTED else " ")
            print(f"  [{mark}] {human(i.size):>8} {age(i.last_used, now):>6}  {i.status:<9}  {i.label}"
                  + (f"  ({i.note})" if i.note else ""), file=out)
        if len(items) > len(shown):
            print(f"  ... {len(items) - len(shown)} more", file=out)
        print(file=out)
    sel = selected_items(cats)
    print(f"selected by default: {human(sum_size(sel))} in {len(sel)} item(s). "
          "Run reclaim without --dry-run to choose and clean.", file=out)


def report_json(cats: List[Category], warnings: List[str], space: Optional[Space] = None,
                disk: Optional[Disk] = None) -> dict:
    du = shutil.disk_usage(HOME)
    return {
        "version": __version__,
        "disk": {"total": du.total, "free": du.free},
        "space": asdict(space) if space else None,
        "disk_account": disk_json(disk, cats) if disk else None,
        "categories": [{
            "key": c.key, "title": c.title, "hint": c.hint, "total": c.total(),
            "items": [{
                "label": i.label, "size": i.size, "status": i.status, "note": i.note,
                "last_used": i.last_used, "path": i.path, "command": i.command, "selected": i.selected,
            } for i in c.items],
        } for c in cats],
        "warnings": warnings,
    }


# ---------------------------------------------------------------- picker (curses)


KEYS_MAIN = "space pick  a all  → open  c clean  i disk  q quit"
KEYS_CAT = "↑↓ move  space toggle  a all  s sort  ← back  c clean  q quit"
KEYS_VIEW = "↑↓ move  → open  ← back  q close   (view only)"
SORTS = ("size", "age", "name")


def toggle_items(items: List[Item], include_review: bool) -> None:
    """Select every candidate, or clear all items if every candidate is already selected.

    Candidates are selectable items; review items count only when include_review is set.
    """
    cands = [i for i in items if i.selectable and (include_review or i.status != REVIEW)]
    if cands and not all(i.selected for i in cands):
        for i in cands:
            i.selected = True
    else:
        for i in items:
            i.selected = False


def toggle_category(c: Category) -> str:
    """Space on a category: toggles its safe items. Returns a message when there is nothing to toggle."""
    if not any(i.selectable and i.status != REVIEW for i in c.items):
        if any(i.status == REVIEW for i in c.items):
            return "review items: open the category and pick them one by one"
        return "nothing selectable here"
    toggle_items(c.items, include_review=False)
    return ""


def fit(text: str, width: int) -> str:
    """Shorten text to width, keeping the end (paths are most telling at the end)."""
    if width <= 1:
        return ""
    return text if len(text) <= width else "…" + text[-(width - 1):]


class Tui:
    def __init__(self, scr, cats: List[Category], cfg: Config, space: Optional[Space] = None,
                 disk: Optional[Disk] = None) -> None:
        self.scr, self.cats, self.cfg, self.space = scr, cats, cfg, space
        self.cat: Optional[Category] = None
        self.main_pos = self.item_pos = self.top = 0
        self.sort = "size"
        self.msg = (f"swap {human(space.swap_used)} in use, a reboot frees it  (i: where the space is)"
                    if space and space.swap_high else "")
        if disk:
            self.msg = " · ".join(x for x in (disk_note(disk), self.msg) if x)
        self.log: List[Result] = []
        self.disk = disk
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        scr.keypad(True)
        self.a_sel, self.a_review, self.a_prot = curses.A_BOLD, curses.A_NORMAL, curses.A_DIM
        if curses.has_colors():
            curses.start_color()
            bg = -1
            try:
                curses.use_default_colors()
            except curses.error:
                bg = curses.COLOR_BLACK
            curses.init_pair(1, curses.COLOR_GREEN, bg)
            curses.init_pair(2, curses.COLOR_YELLOW, bg)
            curses.init_pair(3, curses.COLOR_RED, bg)
            self.a_sel = curses.color_pair(1) | curses.A_BOLD
            self.a_review = curses.color_pair(2)
            self.a_prot = curses.color_pair(3)

    # -- state

    def rows(self) -> list:
        if self.cat:
            return self.cat.items
        return self.cats + (disk_rows(self.disk, self.cats) if self.disk else [])

    def get_pos(self) -> int:
        return self.item_pos if self.cat else self.main_pos

    def set_pos(self, v: int) -> None:
        n = len(self.rows())
        v = max(0, min(v, n - 1)) if n else 0
        if self.cat:
            self.item_pos = v
        else:
            self.main_pos = v

    def list_height(self) -> int:
        return max(1, self.scr.getmaxyx()[0] - 6)

    # -- drawing

    def put(self, y: int, x: int, text: str, attr: int = 0) -> None:
        h, w = self.scr.getmaxyx()
        if 0 <= y < h and 0 <= x < w:
            try:
                self.scr.addnstr(y, x, text, w - x - (1 if y == h - 1 else 0), attr)
            except curses.error:
                pass

    def cat_line(self, c: Category) -> Tuple[str, int]:
        sel = [i for i in c.items if i.selected]
        selectable = [i for i in c.items if i.selectable]
        box = "[x]" if sel and len(sel) == len(selectable) else "[-]" if sel else "[ ]"
        n_prot = len(c.items) - len(selectable)
        n_rev = sum(1 for i in c.items if i.status == REVIEW)
        flags = ", ".join(f for f in (f"{n_prot} protected" if n_prot else "",
                                      f"{n_rev} to review" if n_rev else "") if f)
        total = human(c.total()) if c.size_known() else "?"
        text = (f" {box} {c.title:<30.30} {len(c.items):>5}  {total:>8}"
                f"   sel {human(c.selected_size()):>8}   {flags}")
        attr = self.a_sel if sel else (self.a_review if n_rev and n_rev == len(c.items) else 0)
        return text, attr

    def item_line(self, i: Item, w: int, now: float) -> Tuple[str, int]:
        box = "[x]" if i.selected else "[ ]"
        head = f" {box} {human(i.size):>8} {age(i.last_used, now):>6}  {i.note[:24]:<24}  "
        text = head + fit(i.label, max(1, w - len(head) - 1))
        if i.selected:
            attr = self.a_sel
        elif i.status == REVIEW:
            attr = self.a_review
        elif i.status == PROTECTED:
            attr = self.a_prot
        else:
            attr = 0
        return text, attr

    def detail(self) -> str:
        rows = self.rows()
        if not rows:
            return ""
        row = rows[self.get_pos()]
        if self.cat:
            return f"{row.status}: {row.note}  ·  {row.action()}" if row.note else f"{row.status}: {row.action()}"
        if isinstance(row, Row):
            return ("→ opens it; view only" if row.tree else row.note) or "view only"
        return row.hint

    def view_line(self, row: Row) -> Tuple[str, int]:
        size = human(row.size) if row.size >= 0 else "n/a"
        return f"     {row.label:<30.30} {'':>5}  {size:>8}   {row.note}", 0

    def lines(self, rows: list) -> List[Tuple[Optional[int], str]]:
        """Screen lines of the list: rows by number, with headings on the main screen."""
        if self.cat or not self.disk:
            return [(n, "") for n in range(len(rows))]
        out: List[Tuple[Optional[int], str]] = []
        section = ""
        for n, row in enumerate(rows):
            kind = row.section if isinstance(row, Row) else "clean"
            if kind != section:
                section = kind
                out.append((None, {"clean": "CAN CLEAN", "view": "VIEW ONLY",
                                   "not counted": "NOT COUNTED ABOVE"}[kind]))
            out.append((n, ""))
        return out

    def draw(self) -> None:
        scr = self.scr
        scr.erase()
        h, w = scr.getmaxyx()
        if h < 10 or w < 60:
            self.put(0, 0, "terminal too small (need 60x10)")
            scr.refresh()
            return
        sel = selected_items(self.cats)
        self.put(0, 0, f" {headline()}   selected {human(sum_size(sel))} in {len(sel)} item(s)".ljust(w),
                 curses.A_REVERSE | curses.A_BOLD)
        if self.cat:
            self.put(1, 1, f"{self.cat.title}   sorted by {self.sort}", curses.A_BOLD)
            self.put(2, 1, fit(self.cat.hint, w - 2), curses.A_DIM)
        else:
            used = f"{human(self.disk.used)} used on this disk" if self.disk else "what can go"
            self.put(1, 1, used, curses.A_BOLD)
            self.put(2, 1, fit("space on a category selects its safe items; review items are picked inside it",
                               w - 2), curses.A_DIM)
        rows, lh, pos = self.rows(), self.list_height(), self.get_pos()
        lines = self.lines(rows)                           # (row number or None, text)
        at = next((n for n, (i, _) in enumerate(lines) if i == pos), 0)
        if at < self.top:
            self.top = at
        elif at >= self.top + lh:
            self.top = at - lh + 1
        if pos == 0:
            self.top = 0                                   # keep the first heading in view
        self.top = max(0, min(self.top, max(0, len(lines) - lh)))
        if len(lines) > lh:
            span = f"{pos + 1} of {len(rows)}"
            self.put(1, max(1, w - len(span) - 2), span, curses.A_DIM)
        if not rows:
            self.put(3, 2, "nothing left here", curses.A_DIM)
        now = time.time()
        for n, (i, title) in enumerate(lines[self.top:self.top + lh]):
            if i is None:
                self.put(3 + n, 1, title, curses.A_BOLD | curses.A_DIM)
                continue
            row = rows[i]
            if self.cat:
                text, attr = self.item_line(row, w, now)
            else:
                text, attr = self.view_line(row) if isinstance(row, Row) else self.cat_line(row)
            if i == pos:
                attr |= curses.A_REVERSE
            self.put(3 + n, 0, text.ljust(w), attr)
        self.put(h - 3, 0, "─" * w, curses.A_DIM)
        self.put(h - 2, 1, fit(self.msg or self.detail(), w - 2), curses.A_BOLD if self.msg else 0)
        self.put(h - 1, 1, KEYS_CAT if self.cat else KEYS_MAIN, curses.A_DIM)
        scr.refresh()

    def dialog(self, title: str, lines: List[str], prompt: str) -> int:
        h, w = self.scr.getmaxyx()
        bw = max(10, min(w - 2, max([len(title) + 6, len(prompt) + 4] + [len(x) + 4 for x in lines])))
        body = max(1, min(len(lines), h - 7))
        bh = body + 5
        win = curses.newwin(bh, bw, max(0, (h - bh) // 2), max(0, (w - bw) // 2))
        win.keypad(True)
        shown = lines if len(lines) <= body else lines[:body - 1] + [f"… {len(lines) - body + 1} more"]
        try:
            win.box()
            win.addnstr(0, 2, f" {title} ", bw - 4, curses.A_BOLD)
            for n, line in enumerate(shown):
                win.addnstr(2 + n, 2, line, bw - 4)
            win.addnstr(bh - 2, 2, prompt, bw - 4, curses.A_BOLD)
        except curses.error:
            pass
        win.refresh()
        key = win.getch()
        del win
        self.scr.touchwin()
        return key

    def progress(self, n: int, total: int, item: Item) -> None:
        h, w = self.scr.getmaxyx()
        self.put(h - 2, 0, " " * (w - 1))
        self.put(h - 2, 1, fit(f"cleaning {n}/{total}: {item.label}", w - 2), curses.A_BOLD)
        self.scr.refresh()

    # -- actions

    def toggle(self) -> None:
        rows = self.rows()
        if not rows:
            return
        row = rows[self.get_pos()]
        if isinstance(row, Row):
            self.msg = "view only: reclaim never deletes anything here"
            return
        if not self.cat:
            self.toggle_category(row)
            return
        if not row.selectable:
            self.msg = f"protected: {row.note}"
            return
        row.selected = not row.selected
        self.set_pos(self.get_pos() + 1)

    def toggle_category(self, c: Category) -> None:
        self.msg = toggle_category(c)

    def toggle_all(self) -> None:
        if self.cat:
            toggle_items(self.cat.items, include_review=True)
        else:
            toggle_items([i for c in self.cats for i in c.items], include_review=False)

    def apply_sort(self) -> None:
        if not self.cat:
            return
        if self.sort == "size":
            self.cat.items.sort(key=lambda i: i.size, reverse=True)
        elif self.sort == "age":
            self.cat.items.sort(key=lambda i: i.last_used or float("inf"))
        else:
            self.cat.items.sort(key=lambda i: i.label.lower())

    def cycle_sort(self) -> None:
        rows = self.rows()
        cur = rows[self.get_pos()] if rows else None
        self.sort = SORTS[(SORTS.index(self.sort) + 1) % len(SORTS)]
        self.apply_sort()
        if cur is not None and self.cat:
            self.set_pos(next(n for n, i in enumerate(self.cat.items) if i is cur))

    def open(self) -> None:
        rows = self.rows()
        if self.cat or not rows:
            return
        row = rows[self.main_pos]
        if isinstance(row, Row):
            if row.tree:
                self.browse(row)
            else:
                self.msg = row.note
            return
        self.cat = row
        self.item_pos = self.top = 0
        self.apply_sort()

    def back(self) -> None:
        if not self.cat:
            return
        prev, self.cat, self.top = self.cat, None, 0
        self.set_pos(next((n for n, c in enumerate(self.cats) if c is prev), self.main_pos))

    def clean(self) -> None:
        sel = selected_items(self.cats)
        if not sel:
            self.msg = "nothing selected"
            return
        lines = []
        for c in self.cats:
            s = [i for i in c.items if i.selected and i.selectable]
            if s:
                lines.append(f"{c.title}: {len(s)} item(s), {human(sum_size(s))}")
        cmds = sorted({i.action() for i in sel if i.command})
        if cmds:
            lines += ["", "runs:"] + [f"  {x}" for x in cmds[:8]]
            if len(cmds) > 8:
                lines.append(f"  … {len(cmds) - 8} more")
        n_rm = sum(1 for i in sel if not i.command)
        if n_rm:
            lines += ["", f"deletes {n_rm} folder(s)/file(s) for good (not to the Trash)"]
        key = self.dialog("clean up", lines,
                          f"clean {len(sel)} item(s), {human(sum_size(sel))}?  y = yes, any other key = no")
        if key not in (ord("y"), ord("Y")):
            self.msg = "cancelled, nothing deleted"
            return
        before = shutil.disk_usage(HOME).free
        results = execute(sel, self.cfg, self.progress)
        if self.disk:  # keep the account adding up: what was listed is now gone from the disk
            gone = {id(x.item) for x in results if x.ok}
            self.disk.used -= sum(sum_size([i for i in c.items if id(i) in gone])
                                  for c in self.cats if c.key != "docker")
        after = shutil.disk_usage(HOME).free
        self.log += results
        done = {id(x.item) for x in results if x.ok}
        for c in self.cats:
            c.items = [i for i in c.items if id(i) not in done]
        self.cats = [c for c in self.cats if c.items]
        if self.cat is not None and not any(c is self.cat for c in self.cats):
            self.cat = None
        self.set_pos(self.get_pos())
        ok = [x for x in results if x.ok]
        bad = [x for x in results if not x.ok]
        est = sum_size([x.item for x in ok])
        self.msg = f"cleaned {len(ok)}/{len(results)} (~{human(est)}); free space {human(before)} → {human(after)}"
        if est and after - before < est // 2 and any(c.key == "tm-snapshots" for c in self.cats):
            self.msg += "; local snapshots still hold the rest"
        if bad:
            lines = [f"{x.item.label}: {x.message}" for x in bad]
            self.dialog(f"{len(bad)} item(s) not cleaned", lines, "any key to continue")

    def show_space(self) -> None:
        if not self.space:
            self.msg = "no disk details on this system"
            return
        lines = space_lines(self.space)
        self.dialog(lines[0], [x[2:] for x in lines[1:]], "any key to continue")

    def draw_tree(self, path: List[Rock], title: str, pos: int, top: int) -> int:
        """One folder of a view-only tree. Returns the first visible row."""
        scr, node = self.scr, path[-1]
        scr.erase()
        h, w = scr.getmaxyx()
        lh = self.list_height()
        if pos < top:
            top = pos
        elif pos >= top + lh:
            top = pos - lh + 1
        self.put(0, 0, f" {title}   {human(node.size)}".ljust(w), curses.A_REVERSE | curses.A_BOLD)
        self.put(1, 1, fit(" › ".join([title] + [n.name for n in path[1:]]), w - 2), curses.A_BOLD)
        since = self.disk.since if self.disk else None
        note = (f"change since {datetime.fromtimestamp(since).strftime('%m-%d %H:%M')}" if since
                else "changes show from the next saved report on")
        self.put(2, 1, fit(note, w - 2), curses.A_DIM)
        if not node.children:
            self.put(3, 2, f"nothing inside of {human(ROCK_MIN)} or more (or contents not listed)", curses.A_DIM)
        for n, c in enumerate(node.children[top:top + lh]):
            change = signed(c.change) if abs(c.change) >= CHANGE_MIN else ""
            text = f" {human(c.size):>8} {change:>9}  " + c.name + ("/" if c.is_dir else "")
            self.put(3 + n, 0, text.ljust(w), curses.A_REVERSE if top + n == pos else 0)
        rest = node.size - sum(c.size for c in node.children)
        self.put(h - 3, 0, "─" * w, curses.A_DIM)
        self.put(h - 2, 1, fit(f"{human(max(0, rest))} here in smaller files and folders", w - 2))
        self.put(h - 1, 1, KEYS_VIEW, curses.A_DIM)
        scr.refresh()
        return top

    def browse(self, row: Row) -> None:
        path, stack, pos, top = [row.tree], [], 0, 0
        while True:
            top = self.draw_tree(path, row.label, pos, top)
            k = self.scr.getch()
            n = len(path[-1].children)
            if k in (ord("q"), ord("Q")):
                return
            elif k in (curses.KEY_UP, ord("k")):
                pos -= 1
            elif k in (curses.KEY_DOWN, ord("j")):
                pos += 1
            elif k == curses.KEY_PPAGE:
                pos -= self.list_height()
            elif k == curses.KEY_NPAGE:
                pos += self.list_height()
            elif k in (curses.KEY_RIGHT, curses.KEY_ENTER, 10, 13, ord("l")):
                if n and path[-1].children[pos].is_dir:
                    stack.append((pos, top))
                    path.append(path[-1].children[pos])
                    pos = top = 0
                    continue
            elif k in (curses.KEY_LEFT, curses.KEY_BACKSPACE, 127, 27, ord("h")):
                if not stack:
                    return
                path.pop()
                pos, top = stack.pop()
                continue
            pos = max(0, min(pos, len(path[-1].children) - 1))

    def loop(self) -> None:
        while True:
            self.draw()
            k = self.scr.getch()
            self.msg = ""
            lh = self.list_height()
            if k in (ord("q"), ord("Q")):
                return
            elif k in (curses.KEY_UP, ord("k")):
                self.set_pos(self.get_pos() - 1)
            elif k in (curses.KEY_DOWN, ord("j")):
                self.set_pos(self.get_pos() + 1)
            elif k == curses.KEY_PPAGE:
                self.set_pos(self.get_pos() - lh)
            elif k == curses.KEY_NPAGE:
                self.set_pos(self.get_pos() + lh)
            elif k in (curses.KEY_HOME, ord("g")):
                self.set_pos(0)
            elif k in (curses.KEY_END, ord("G")):
                self.set_pos(len(self.rows()) - 1)
            elif k == ord(" "):
                self.toggle()
            elif k == ord("a"):
                self.toggle_all()
            elif k in (curses.KEY_RIGHT, curses.KEY_ENTER, 10, 13, ord("l")):
                self.open()
            elif k in (curses.KEY_LEFT, curses.KEY_BACKSPACE, 127, 27, ord("h")):
                self.back()
            elif k == ord("s") and self.cat:
                self.cycle_sort()
            elif k == ord("c"):
                self.clean()
            elif k == ord("i"):
                self.show_space()


def run_tui(cats: List[Category], cfg: Config, space: Optional[Space] = None,
            disk: Optional[Disk] = None) -> List[Result]:
    os.environ.setdefault("ESCDELAY", "25")  # Esc goes back without a 1 s pause
    locale.setlocale(locale.LC_ALL, "")
    log: List[Result] = []

    def body(scr) -> None:
        tui = Tui(scr, cats, cfg, space, disk)
        try:
            tui.loop()
        finally:
            log.extend(tui.log)

    curses.wrapper(body)
    return log


def print_log(log: List[Result], out=None) -> None:
    out = out or sys.stdout
    ok = [x for x in log if x.ok]
    print(f"cleaned {len(ok)} of {len(log)} item(s), about {human(sum_size([x.item for x in ok]))}", file=out)
    for x in ok[:50]:
        print(f"  ok   {x.item.action()}", file=out)
    if len(ok) > 50:
        print(f"  ... {len(ok) - 50} more", file=out)
    for x in log:
        if not x.ok:
            print(f"  FAIL {x.item.label}: {x.message}", file=out)


def ask(question: str) -> bool:
    try:
        return input(question).strip().lower() in ("y", "yes")
    except EOFError:
        return False


# ---------------------------------------------------------------- cli


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="reclaim",
        description="Find disk space you can safely get back, then choose what to clean.")
    p.add_argument("--root", action="append", metavar="DIR",
                   help="where to look for project leftovers and big files (repeatable; default: home folder)")
    p.add_argument("--older-than", type=float, default=7, metavar="DAYS",
                   help="preselect project leftovers unused for longer than this (default 7)")
    p.add_argument("--big-file-gb", type=float, default=1, metavar="GB",
                   help="list files at least this big for review (default 1)")
    p.add_argument("--no-big-files", action="store_true", help="skip the big-file listing")
    p.add_argument("--dry-run", action="store_true", help="scan and print a report; never deletes")
    p.add_argument("--rocks", action="store_true",
                   help="only size the disk and show what changed since the last report; never deletes")
    p.add_argument("--skip", action="append", default=[], metavar="PARTS",
                   help="leave parts out, comma separated: " + ", ".join(SKIPPABLE))
    p.add_argument("--json", action="store_true", help="with --dry-run or --rocks: print JSON")
    p.add_argument("--limit", type=int, default=10, metavar="N",
                   help="with --dry-run or --rocks: rows per category or folder (0 = all, default 10)")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = p.parse_args(argv)
    if args.json and not (args.dry_run or args.rocks):
        p.error("--json needs --dry-run or --rocks")
    args.skip = {x for value in args.skip for x in value.split(",") if x}
    if args.skip - set(SKIPPABLE):
        p.error(f"--skip takes {', '.join(SKIPPABLE)}")
    if args.rocks and "sizes" in args.skip:
        p.error("--rocks is the sizes; it can't skip them")
    if args.limit < 0:
        p.error("--limit must be >= 0")
    if args.older_than < 0:
        p.error("--older-than must be >= 0")
    if args.big_file_gb <= 0:
        p.error("--big-file-gb must be > 0")
    return args


def make_config(args: argparse.Namespace) -> Config:
    return Config(
        roots=[norm(r) for r in (args.root or [HOME])],
        older_than=float(args.older_than),
        big_file=0 if args.no_big_files else int(args.big_file_gb * GiB),
        skip=set(args.skip),
    )


def data_used(space: Optional[Space]) -> int:
    """Bytes in use on the volume with your files; 0 when unknown."""
    return next((size for label, size, _ in space.groups if label == "data"), 0) if space else 0


def run_rocks(args: argparse.Namespace, cfg: Config) -> int:
    progress = Progress(enabled=sys.stderr.isatty() and not args.json)
    try:
        try:
            space = space_overview()
        except Exception:
            space = None
        disk = scan_disk([], cfg, progress, used=data_used(space))
    except KeyboardInterrupt:
        progress.done()
        return 130
    progress.done()
    if args.json:
        json.dump(disk_json(disk, []), sys.stdout, indent=2)
        print()
        return 0
    print(headline() + "\n")
    print("\n".join(disk_lines(disk, [], args.limit)))
    for w in disk.warnings:
        print(f"warning: {w}", file=sys.stderr)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    cfg = make_config(args)
    if args.rocks:
        return run_rocks(args, cfg)
    if not args.dry_run and (curses is None or not sys.stdin.isatty() or not sys.stdout.isatty()):
        print("reclaim: the picker needs a terminal; use --dry-run for a report", file=sys.stderr)
        return 2
    progress = Progress(enabled=sys.stderr.isatty() and not args.json)
    try:
        cats, warnings = scan(cfg, progress)
        progress.show("checking disk volumes")
        try:
            space = space_overview()
        except Exception as e:  # the overview is extra; it must not end the run
            space = None
            warnings.append(f"disk overview: {e}")
    except KeyboardInterrupt:
        progress.done()
        return 130
    progress.done()

    # ask before the long size scan, so a re-run doesn't pay for it twice
    if not args.dry_run and DENIED.no_permission and not IS_ROOT:
        for w in warnings:
            print(f"warning: {w}", file=sys.stderr)
        if ask("Re-run with sudo to include them? [y/N] "):
            rest = sys.argv[1:] if argv is None else list(argv)
            os.execvp("sudo", ["sudo", sys.executable, os.path.realpath(__file__)] + rest)

    disk = None
    if "sizes" not in cfg.skip:
        progress.hint = "Ctrl-C skips"
        try:
            disk = scan_disk(cats, cfg, progress, used=data_used(space))
            warnings += [f"sizes: {w}" for w in disk.warnings if w not in warnings]
        except KeyboardInterrupt:
            warnings.append("size scan skipped; no report saved")
        except Exception as e:  # sizes are extra too
            warnings.append(f"sizes: {e}")
        progress.done()

    if args.json:
        json.dump(report_json(cats, warnings, space, disk), sys.stdout, indent=2)
        print()
        return 0
    if args.dry_run:
        print_report(cats, args.limit, space=space, disk=disk)
        for w in warnings:
            print(f"warning: {w}", file=sys.stderr)
        return 0

    if not cats:
        if space:
            print("\n".join(space_lines(space)) + "\n")
        if disk:
            print("\n".join(disk_lines(disk, cats, args.limit)) + "\n")
        print("nothing found to reclaim")
        return 0
    try:
        log = run_tui(cats, cfg, space, disk)
    except KeyboardInterrupt:
        return 130
    if log:
        print_log(log)
    for w in warnings:
        print(f"warning: {w}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
