# Copyright 2026 md2k
# SPDX-License-Identifier: Apache-2.0
"""Unit tests. Fixtures live under build/test-tmp in the repo; no real tool is ever run."""
import io
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import reclaim as r  # noqa: E402

TMP_BASE = os.path.join(REPO, "build", "test-tmp")
DAY = 86400


def mkfile(path, size=0):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"x" * size)
    return path


def age_tree(top, days, atime_days=None):
    """Backdate every file and folder under top (bottom-up, so parents keep the old time)."""
    m = time.time() - days * DAY
    a = time.time() - (days if atime_days is None else atime_days) * DAY
    for dp, _, files in os.walk(top, topdown=False):
        for f in files:
            os.utime(os.path.join(dp, f), (a, m))
        os.utime(dp, (m, m))


def fake_run(outputs):
    """A stand-in for subprocess.run: outputs maps a command's args (after the tool) to (rc, stdout)."""
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        key = " ".join(cmd[1:])
        rc, out = outputs.get(key, (1, ""))
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="" if rc == 0 else "boom\nlast line")

    run.calls = calls
    return run


class Base(unittest.TestCase):
    def setUp(self):
        os.makedirs(TMP_BASE, exist_ok=True)
        self.root = os.path.realpath(tempfile.mkdtemp(dir=TMP_BASE))
        r.DENIED.reset()
        # no test may size the real disk or touch the real size reports
        for name, value in (("volume_root", lambda: (self.root, self.root)),
                            ("report_dir", lambda: self.p("_reports"))):
            patch = mock.patch.object(r, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self):
        for dp, dirs, _ in os.walk(self.root):
            for d in dirs:
                try:
                    os.chmod(os.path.join(dp, d), 0o755)
                except OSError:
                    pass
        shutil.rmtree(self.root, ignore_errors=True)

    def p(self, *parts):
        return os.path.join(self.root, *parts)

    def cfg(self, **kw):
        kw.setdefault("min_size", 0)
        kw.setdefault("big_file", 0)
        return r.Config(roots=[self.root], **kw)

    def found_paths(self, cfg=None, skip=None):
        found, _ = r.walk_roots(cfg or self.cfg(), skip=skip)
        return sorted(os.path.relpath(p, self.root) for _, p, _ in found)


class WalkTests(Base):
    def test_rules_need_their_markers(self):
        mkfile(self.p("a", ".terraform", "providers", "p"), 10)
        mkfile(self.p("b", "node_modules", "x", "index.js"))            # no package.json: not a project
        mkfile(self.p("c", "package.json"))
        mkfile(self.p("c", "node_modules", "x", "index.js"))
        mkfile(self.p("d", ".venv", "pyvenv.cfg"))
        mkfile(self.p("e", "venv", "notes.txt"))                        # no pyvenv.cfg: someone's folder
        mkfile(self.p("f", "Makefile"))
        mkfile(self.p("f", "build", "out.o"))
        mkfile(self.p("g", "build", "photo.jpg"))                       # no project marker
        self.assertEqual(self.found_paths(),
                         ["a/.terraform", "c/node_modules", "d/.venv", "f/build"])

    def test_nested_node_modules_found_once(self):
        mkfile(self.p("app", "package.json"))
        mkfile(self.p("app", "node_modules", "pkg", "package.json"))
        mkfile(self.p("app", "node_modules", "pkg", "node_modules", "dep", "f.js"))
        self.assertEqual(self.found_paths(), ["app/node_modules"])

    def test_skip_dirs_are_never_entered(self):
        mkfile(self.p("skipme", "proj", ".terraform", "f"))
        mkfile(self.p("keep", ".terraform", "f"))
        seen = []
        real_scandir = os.scandir

        def recording(path="."):
            seen.append(str(path))
            return real_scandir(path)

        with mock.patch.object(r.os, "scandir", recording):
            found = self.found_paths(skip=[self.p("skipme")])
        self.assertEqual(found, ["keep/.terraform"])
        self.assertFalse([s for s in seen if s.startswith(self.p("skipme"))])

    def test_git_and_bundles_are_not_walked(self):
        mkfile(self.p("repo", ".git", "x", ".terraform", "f"))
        mkfile(self.p("Tool.app", "Contents", "package.json"))
        mkfile(self.p("Tool.app", "Contents", "node_modules", "f"))
        self.assertEqual(self.found_paths(), [])

    def test_big_files_listed_for_review(self):
        mkfile(self.p("dl", "image.iso"), 2 * r.MiB)
        mkfile(self.p("dl", "small.txt"), 10)
        _, big = r.walk_roots(self.cfg(big_file=r.MiB))
        cat = r.detect_big_files(big)
        self.assertEqual([i.label.endswith("image.iso") for i in cat.items], [True])
        self.assertEqual(cat.items[0].status, r.REVIEW)
        self.assertFalse(cat.items[0].selected)

    @unittest.skipIf(os.geteuid() == 0, "root can read everything")
    def test_unreadable_folders_are_reported(self):
        locked = self.p("locked")
        os.makedirs(locked)
        os.chmod(locked, 0)
        r.walk_roots(self.cfg())
        self.assertEqual(r.DENIED.no_permission, [locked])
        with mock.patch.object(r, "IS_ROOT", False):
            self.assertIn("run with sudo", r.DENIED.warnings()[0])


class StatusTests(Base):
    def artifacts(self, cfg=None):
        found, _ = r.walk_roots(cfg or self.cfg())
        cats = r.detect_artifacts(cfg or self.cfg(), found, time.time())
        return {os.path.relpath(i.path, self.root): i for c in cats for i in c.items}

    def test_stale_preselected_recent_optional(self):
        mkfile(self.p("old", ".terraform", "f"), 10)
        mkfile(self.p("new", ".terraform", "f"), 10)
        age_tree(self.p("old", ".terraform"), 30)
        items = self.artifacts(self.cfg(older_than=7))
        self.assertEqual(items["old/.terraform"].status, r.PRESELECT)
        self.assertTrue(items["old/.terraform"].selected)
        self.assertEqual(items["new/.terraform"].status, r.OPTIONAL)
        self.assertFalse(items["new/.terraform"].selected)

    def test_recent_file_access_counts_as_use(self):
        mkfile(self.p("p", ".terraform", "providers", "bin"), 10)
        age_tree(self.p("p", ".terraform"), 60, atime_days=1)  # init long ago, plan ran yesterday
        self.assertEqual(self.artifacts()["p/.terraform"].status, r.OPTIONAL)

    def test_min_size_hides_tiny_leftovers(self):
        mkfile(self.p("p", "__pycache__", "m.pyc"), 10)
        self.assertEqual(self.artifacts(self.cfg(min_size=r.MiB)), {})

    def test_hardlinks_counted_once(self):
        a = mkfile(self.p("one", "f"), 256 * 1024)
        os.makedirs(self.p("two"))
        mkfile(self.p("two", "f"), 256 * 1024)
        os.link(a, self.p("one", "g"))
        linked, _ = r.dir_usage(self.p("one"))
        plain, _ = r.dir_usage(self.p("two"))
        self.assertLess(abs(linked - plain), 64 * 1024)


class ToolDetectorTests(Base):
    def tool(self, name):
        return "/fake/" + name

    def test_tf_versions_protects_active(self):
        vdir = self.p("versions")
        for v in ("1.0.0", "1.1.0", "1.2.0"):
            mkfile(os.path.join(vdir, "terraform_" + v), 10)
        mkfile(os.path.join(vdir, "terraform_72D7468F.asc"))
        old = time.time() - 200 * DAY
        for v in ("1.0.0", "1.2.0"):
            os.utime(os.path.join(vdir, "terraform_" + v), (old, old))
        link = self.p("bin", "terraform")
        os.makedirs(os.path.dirname(link))
        os.symlink(os.path.join(vdir, "terraform_1.2.0"), link)
        cat = r.detect_tf_versions(time.time(), vdir=vdir, active_candidates=[link])
        got = {i.label: i.status for i in cat.items}
        self.assertEqual(got, {"terraform_1.0.0": r.PRESELECT, "terraform_1.1.0": r.OPTIONAL,
                               "terraform_1.2.0": r.PROTECTED})

    def test_browser_clones_in_use_protected(self):
        parent = self.p("X", "com.google.Chrome.code_sign_clone")
        mkfile(os.path.join(parent, "code_sign_clone.AAA", "Chrome.app", "bin"), 10)
        mkfile(os.path.join(parent, "code_sign_clone.BBB", "Chrome.app", "bin"), 10)
        lsof = f"p123\nn{parent}/code_sign_clone.AAA/Chrome.app/bin\n"
        with mock.patch.object(r, "find_tool", self.tool), \
                mock.patch.object(r, "_run", fake_run({"-nP -Fn": (1, lsof)})):
            cat = r.detect_browser_clones(tmpdir=self.p("T") + "/")
        got = {i.label.split("/")[-1]: i.status for i in cat.items}
        self.assertEqual(got, {"code_sign_clone.AAA": r.PROTECTED, "code_sign_clone.BBB": r.PRESELECT})

    def test_browser_clones_review_when_lsof_missing(self):
        mkfile(self.p("X", "com.google.Chrome.code_sign_clone", "code_sign_clone.AAA", "f"))
        with mock.patch.object(r, "find_tool", lambda n: None):
            cat = r.detect_browser_clones(tmpdir=self.p("T"))
        self.assertEqual([i.status for i in cat.items], [r.REVIEW])

    def snapshots(self, latest, running="0"):
        out = {
            "listlocalsnapshots /": (0, "Snapshots for disk /:\n"
                                        "com.apple.TimeMachine.2026-11-12-102906.local\n"
                                        "com.apple.TimeMachine.2026-11-12-133613.local\n"
                                        "com.apple.TimeMachine.2026-11-12-143621.local\n"),
            "status": (0, f"{{\n    Running = {running};\n}}\n"),
        }
        if latest:
            out["latestbackup"] = (0, f"/Volumes/.timemachine/X/{latest}.backup/{latest}.backup\n")
        with mock.patch.object(r, "find_tool", self.tool), mock.patch.object(r, "_run", fake_run(out)):
            return [(i.label[-17:], i.status) for i in r.detect_tm_snapshots().items]

    def test_snapshots_covered_by_backup_are_deletable(self):
        self.assertEqual(self.snapshots("2026-11-12-135120"), [
            ("2026-11-12-102906", r.OPTIONAL),
            ("2026-11-12-133613", r.OPTIONAL),
            ("2026-11-12-143621", r.PROTECTED),
        ])

    def test_snapshot_in_use_by_running_backup(self):
        self.assertEqual(self.snapshots("2026-11-12-150000", running="1")[-1],
                         ("2026-11-12-143621", r.PROTECTED))

    def test_snapshots_need_review_without_backup(self):
        self.assertEqual({s for _, s in self.snapshots(None)}, {r.REVIEW})

    def test_docker(self):
        self.assertEqual(r.parse_docker_size("11.58GB (45%)"), 11_580_000_000)
        self.assertEqual(r.parse_docker_size("856.1kB"), 856_100)
        self.assertEqual(r.parse_docker_size("0B"), 0)
        df = "\n".join(json.dumps(x) for x in [
            {"Type": "Images", "Size": "25.34GB", "Reclaimable": "11.58GB (45%)"},
            {"Type": "Containers", "Size": "15.76MB", "Reclaimable": "856.1kB (5%)"},
            {"Type": "Local Volumes", "Size": "1.672GB", "Reclaimable": "0B (0%)"},
            {"Type": "Build Cache", "Size": "1.277GB", "Reclaimable": "327.8MB"},
        ])
        with mock.patch.object(r, "find_tool", self.tool), \
                mock.patch.object(r, "_run", fake_run({"system df --format {{json .}}": (0, df)})):
            cat = r.detect_docker()
        got = {i.label: i.status for i in cat.items}
        self.assertEqual(got, {"build cache": r.OPTIONAL, "stopped containers": r.OPTIONAL,
                               "dangling images": r.OPTIONAL, "unused images": r.REVIEW,
                               "volumes": r.PROTECTED})
        vol = [i for i in cat.items if i.label == "volumes"][0]
        self.assertIsNone(vol.command)

    def test_lsof_parser(self):
        out = "p1\nn/x/com.google.Chrome.code_sign_clone/code_sign_clone.Q1/A\nn/other\nfcwd\n"
        self.assertEqual(r.parse_lsof_clones(out), {"code_sign_clone.Q1"})


class TrashAndModelTests(Base):
    def models(self, outputs=None, **kw):
        kw.setdefault("lm_dirs", [self.p("lm")])
        kw.setdefault("hf_dir", self.p("hub"))
        kw.setdefault("ollama_dir", self.p("ollama"))
        run = fake_run(outputs or {})
        with mock.patch.object(r, "find_tool", lambda n: "/fake/" + n), mock.patch.object(r, "_run", run), \
                mock.patch.object(r, "SUDO_USER", None):
            return r.detect_models(**kw), run

    def test_trash_lists_entries_without_preselecting(self):
        mkfile(self.p("trash", "old-model", "weights"), 2 * r.MiB)
        mkfile(self.p("trash", "note.txt"), 10)
        mkfile(self.p("trash", ".DS_Store"), 10)
        os.symlink(self.p("elsewhere"), self.p("trash", "link"))
        cat = r.detect_trash(self.p("trash"))
        self.assertEqual(sorted(i.label for i in cat.items), ["note.txt", "old-model"])
        self.assertEqual({(i.status, i.selected) for i in cat.items}, {(r.OPTIONAL, False)})
        self.assertEqual(r.toggle_category(cat), "")          # space on the category empties it all
        res = r.execute(r.selected_items([cat]), self.cfg())
        self.assertTrue(all(x.ok for x in res), [x.message for x in res])
        self.assertEqual(sorted(os.listdir(self.p("trash"))), [".DS_Store", "link"])

    def test_no_trash_folder(self):
        self.assertIsNone(r.detect_trash(self.p("missing")))

    def test_model_folders_are_review_only(self):
        mkfile(self.p("lm", "pub", "Thing-7B-GGUF", "w.gguf"), 3 * r.MiB)
        mkfile(self.p("lm", "pub", "Thing-7B-MLX-4bit", "w"), r.MiB)
        mkfile(self.p("hub", "models--org--name", "blobs", "b"), 2 * r.MiB)
        mkfile(self.p("hub", "version.txt"), 1)
        cat, _ = self.models()
        self.assertEqual([(i.label, i.note) for i in cat.items], [
            ("lm studio: pub/Thing-7B-GGUF", "LM Studio GGUF"),
            ("hugging face: org/name", "HF model"),
            ("lm studio: pub/Thing-7B-MLX-4bit", "LM Studio MLX"),
        ])
        self.assertEqual({(i.status, i.selected) for i in cat.items}, {(r.REVIEW, False)})
        self.assertEqual(r.check_path(cat.items[0], self.cfg()), self.p("lm", "pub", "Thing-7B-GGUF"))

    def test_linked_model_folder_counted_once(self):
        mkfile(self.p("lm", "pub", "m", "w"), r.MiB)
        os.symlink(self.p("lm"), self.p("lm-link"))
        cat, _ = self.models(lm_dirs=[self.p("lm"), self.p("lm-link")])
        self.assertEqual(len(cat.items), 1)

    OLLAMA = ("NAME                ID              SIZE      MODIFIED\n"
              "llama3:latest       365c0bd3c000    4.7 GB    2 weeks ago\n"
              "hf.co/a/b:Q4_K_M    0123456789ab    815 MB    3 days ago\n"
              "big:cloud           abcdefabcdef    -         1 day ago\n")

    def test_ollama_models_removed_through_ollama(self):
        os.makedirs(self.p("ollama"))
        cat, _ = self.models({"-x ollama": (0, "123\n"), "list": (0, self.OLLAMA)})
        self.assertEqual([(i.label, i.size, i.command) for i in cat.items], [
            ("ollama: llama3:latest", 4_700_000_000, ["/fake/ollama", "rm", "llama3:latest"]),
            ("ollama: hf.co/a/b:Q4_K_M", 815_000_000, ["/fake/ollama", "rm", "hf.co/a/b:Q4_K_M"]),
        ])

    def test_stopped_ollama_is_not_started(self):
        mkfile(self.p("ollama", "blobs", "sha256-x"), 2 * r.MiB)
        cat, run = self.models()
        self.assertEqual([(i.label, i.status, i.command) for i in cat.items],
                         [("ollama: all models", r.PROTECTED, None)])
        self.assertNotIn(["/fake/ollama", "list"], run.calls)


class RockTests(Base):
    def sizes(self, keep=r.MiB):
        return r.walk_sizes(self.p("home"), keep=keep)

    def test_tree_sizes_and_small_entries(self):
        mkfile(self.p("home", ".cache", "models", "w"), 3 * r.MiB)
        mkfile(self.p("home", "Library", "x", "small"), 10)
        mkfile(self.p("home", "disk.img"), 2 * r.MiB)
        os.symlink(self.p("home", ".cache"), self.p("home", "link"))
        tree = self.sizes()
        self.assertEqual([(c.name, c.is_dir) for c in tree.children], [(".cache", True), ("disk.img", False)])
        self.assertEqual(r.dir_usage(self.p("home"))[0], tree.size)
        self.assertEqual(sorted(r.flatten(tree)), [".", ".cache", ".cache/models"])  # no file names

    def test_parallel_walk_matches_a_single_worker(self):
        for a in range(6):
            for b in range(6):
                mkfile(self.p("home", f"a{a}", f"b{b}", "c", "f"), (a + b) * 4096)
        one = r.walk_sizes(self.p("home"), keep=1, workers=1)
        many = r.walk_sizes(self.p("home"), keep=1, workers=8)
        self.assertEqual(one, many)
        self.assertEqual(many.size, r.dir_usage(self.p("home"))[0])

    def test_skipped_folders_are_not_entered(self):
        mkfile(self.p("home", "in", "f"), 2 * r.MiB)
        mkfile(self.p("home", "out", "f"), 2 * r.MiB)
        tree = r.walk_sizes(self.p("home"), keep=r.MiB, skip={self.p("home", "out")})
        self.assertEqual([c.name for c in tree.children], ["in"])

    def test_ctrl_c_stops_the_workers(self):
        for n in range(200):
            mkfile(self.p("home", f"d{n}", "f"), 1)

        class Interrupt:
            def update(self, *a):
                raise KeyboardInterrupt

        real = r.os.scandir

        def slow(path="."):
            time.sleep(0.02)
            return real(path)

        before = r.threading.active_count()
        with mock.patch.object(r.os, "scandir", slow), self.assertRaises(KeyboardInterrupt):
            r.walk_sizes(self.p("home"), Interrupt(), workers=2)
        for _ in range(100):
            if r.threading.active_count() == before:
                break
            time.sleep(0.02)
        self.assertEqual(r.threading.active_count(), before)

    def test_sensitive_and_package_folders_are_one_total(self):
        for d in (".ssh", ".aws", "Some.app", "gcloud"):
            mkfile(self.p("home", d, "inner", "secret-name"), 2 * r.MiB)
        tree = self.sizes()
        self.assertEqual({c.name: c.children for c in tree.children},
                         {".ssh": [], ".aws": [], "Some.app": [], "gcloud": []})
        self.assertTrue(all(c.size >= 2 * r.MiB for c in tree.children))

    def test_changes_show_once_at_the_deepest_folder(self):
        old = {".": 10, "a": 5 * r.GiB, "a/b": 4 * r.GiB, "gone": 2 * r.GiB, "same": r.GiB}
        new = {".": 20, "a": 8 * r.GiB, "a/b": 7 * r.GiB, "same": r.GiB + r.MiB, "new": r.GiB}
        self.assertEqual(r.report_changes(old, new),
                         [("a/b", 3 * r.GiB), ("gone", -2 * r.GiB), ("new", r.GiB)])

    def stamp(self, day, hour):
        return time.mktime((2026, 12, day, hour, 0, 0, 0, 0, -1))

    def test_keeps_seven_days_of_first_and_two_latest(self):
        rdir = self.p("reports")
        for day in range(1, 10):
            r.save_report({".": day}, 0, self.stamp(day, 9), rdir)
        for hour in (10, 11, 12, 13):
            r.save_report({".": hour}, 0, self.stamp(9, hour), rdir)
        names = r.list_reports(rdir)
        self.assertEqual([n[8:10] for n in names], ["03", "04", "05", "06", "07", "08", "09", "09", "09"])
        self.assertEqual([n[11:13] for n in names[-3:]], ["09", "12", "13"])
        self.assertEqual(os.stat(os.path.join(rdir, names[0])).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(rdir).st_mode & 0o777, 0o700)

    def test_prune_leaves_other_files_alone(self):
        rdir = self.p("reports")
        mkfile(os.path.join(rdir, "notes.json"), 1)
        for day in range(1, 10):
            r.save_report({".": day}, 0, self.stamp(day, 9), rdir)
        self.assertIn("notes.json", os.listdir(rdir))

    def test_baseline_prefers_an_earlier_day(self):
        rdir = self.p("reports")
        self.assertIsNone(r.baseline_report(rdir, self.stamp(2, 12)))
        r.save_report({".": 1}, 0, self.stamp(2, 9), rdir)
        self.assertEqual(r.baseline_report(rdir, self.stamp(2, 12))["folders"], {".": 1})
        r.save_report({".": 2}, 0, self.stamp(1, 9), rdir)
        mkfile(os.path.join(rdir, "2026-12-01-230000.json"), 3)          # broken: skipped
        self.assertEqual(r.baseline_report(rdir, self.stamp(2, 12))["folders"], {".": 2})



class DiskTests(Base):
    def setUp(self):
        super().setUp()
        self.home = self.p("Users", "me")
        for name, value in (("HOME", self.home), ("ROCK_MIN", r.MiB), ("ROCK_SHOW", r.MiB)):
            patch = mock.patch.object(r, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.app("Thing", "com.example.thing")
        self.app("Other", "org.other.app")
        self.data("com.example.thing", "Containers")
        self.data("Other", "Application Support")          # only the name matches
        self.data("Nobody", "Application Support")
        mkfile(self.p("Users", "me", "git", "proj", "f"), 2 * r.MiB)
        mkfile(self.p("Users", "me", "stuff", "f"), 3 * r.MiB)
        mkfile(self.p("Users", "me", ".Trash", "old", "f"), 4 * r.MiB)
        mkfile(self.p("Users", "me", r.DOCKER_DATA, "Data", "disk.raw"), 5 * r.MiB)
        mkfile(self.p("private", "var", "f"), 2 * r.MiB)

    def app(self, name, bundle):
        mkfile(self.p("Applications", name + ".app", "Contents", "MacOS", "bin"), 2 * r.MiB)
        with open(self.p("Applications", name + ".app", "Contents", "Info.plist"), "wb") as fh:
            plistlib.dump({"CFBundleIdentifier": bundle, "CFBundleName": name, "SomeKey": "not kept"}, fh)

    def data(self, name, kind):
        mkfile(os.path.join(self.home, "Library", kind, name, "f"), 2 * r.MiB)

    def trash(self):
        return [r.detect_trash(os.path.join(self.home, ".Trash"))]

    def scan(self, cats=(), skip=(), used=r.GiB, **kw):
        return r.scan_disk(list(cats), r.Config(roots=[self.home], skip=set(skip)), used=used, **kw)

    def rows(self, disk, cats=()):
        return {row.label: row for row in r.disk_rows(disk, list(cats))}

    def test_every_used_byte_is_in_one_row(self):
        cats = self.trash()
        disk = self.scan(cats)
        rows = self.rows(disk, cats)
        self.assertEqual(sum(row.size for row in rows.values()) + r.listed_size(cats), r.GiB)
        self.assertEqual(list(rows), ["apps and their data", "code", "other files in home",
                                      "macOS, system and other users", "docker", "not visible"])
        self.assertLess(rows["other files in home"].size, 4 * r.MiB)    # the Trash is listed, not repeated
        self.assertEqual([c.name for c in rows["code"].tree.children], ["~/git"])
        self.assertNotIn(".Trash", [c.name for c in rows["other files in home"].tree.children])

    def test_apps_with_their_data(self):
        apps = {c.name: c for c in self.rows(self.scan())["apps and their data"].tree.children}
        self.assertEqual({c.name for c in apps["Thing"].children},
                         {"the app itself", os.path.join("Containers", "com.example.thing")})
        self.assertEqual({c.name for c in apps["Other (by name)"].children},
                         {"the app itself", os.path.join("Application Support", "Other")})
        rest = apps["other in " + r.short(os.path.join(self.home, "Library"))]
        self.assertIn("Application Support", [c.name for c in rest.children])

    def test_docker_stopped_or_running(self):
        row = self.rows(self.scan())["docker"]
        self.assertEqual(row.section, "not counted")
        self.assertIn("not running", row.note)
        running = r.Category("docker", "docker", "", [r.Item("build cache", r.MiB, r.OPTIONAL)])
        disk = self.scan([running])
        self.assertEqual(self.rows(disk, [running])["docker"].section, "view")
        self.assertEqual(r.listed_size([running]), 0)
        self.assertIn("--skip docker", self.rows(self.scan(skip=["docker"]))["docker"].note)

    def test_skipped_parts_are_marked_and_save_no_report(self):
        with mock.patch.object(r, "read_app_info", side_effect=AssertionError("read")):
            rows = self.rows(self.scan(skip=["apps", "system"]))
        for label in ("apps and their data", "macOS, system and other users"):
            self.assertEqual(rows[label].size, -1)
            self.assertIn("skipped: --skip", rows[label].note)
        self.assertEqual(r.list_reports(r.report_dir()), [])
        self.assertIn("skipped parts", rows["not visible"].note)

    def test_folders_that_cannot_be_read_are_marked(self):
        note = r._partial([("/a", False), ("/b", False), ("/c", True)])
        with mock.patch.object(r, "IS_ROOT", False):
            note = r._partial([("/a", False), ("/b", False), ("/c", True)])
        self.assertEqual(note, "partial: 2 folder(s) need sudo, 1 blocked by macOS privacy")
        self.assertEqual(r._partial([]), "")

    def test_report_compares_with_the_last_one(self):
        stamp = lambda day: time.mktime((2026, 12, day, 9, 0, 0, 0, 0, -1))
        first = self.scan(now=stamp(1))
        mkfile(self.p("Users", "me", "stuff", "g"), 3 * r.MiB)
        with mock.patch.object(r.report_changes, "__defaults__", (r.MiB,)):
            second = self.scan(now=stamp(2))
        self.assertIsNone(first.since)
        self.assertEqual([name for name, _ in second.changes], [os.path.join("Users", "me", "stuff")])
        self.assertIn("~/stuff", r.disk_note(second))
        text = "\n".join(r.disk_lines(second, []))
        for want in ("changed since 2026-12-01 09:00", "~/stuff/", "view only", "not counted above"):
            self.assertIn(want, text)
        json.dumps(r.disk_json(second, []))

    def test_home_only_reports_are_not_compared(self):
        rdir = r.report_dir()
        os.makedirs(rdir)
        with open(os.path.join(rdir, "2026-12-01-090000.json"), "w") as fh:
            json.dump({"time": 1, "dirs": 5, "seconds": 9, "folders": {".": 1}}, fh)
        self.assertEqual(r.last_run(rdir), r.LastRun())
        self.assertIsNone(self.scan().since)

    def test_bad_or_linked_info_plist_is_left_alone(self):
        mkfile(self.p("Bad.app", "Contents", "Info.plist"), 20)
        os.makedirs(self.p("Linked.app", "Contents"))
        os.symlink(self.p("Applications", "Thing.app", "Contents", "Info.plist"),
                   self.p("Linked.app", "Contents", "Info.plist"))
        self.assertEqual(r.read_app_info(self.p("Bad.app")), ("", ""))
        self.assertEqual(r.read_app_info(self.p("Linked.app")), ("", ""))
        self.assertEqual(r.read_app_info(self.p("Applications", "Thing.app")), ("com.example.thing", "Thing"))

    def test_the_only_files_opened_are_info_plists(self):
        opened = []
        real = os.open

        def recording(path, *a, **kw):
            opened.append(str(path))
            return real(path, *a, **kw)

        def refuse(*a, **kw):
            raise AssertionError(f"a scan opened {a[0]}")

        with mock.patch("os.open", recording), mock.patch("builtins.open", refuse), \
                mock.patch.object(r, "save_report", lambda *a, **kw: None):
            self.scan(self.trash())
        self.assertEqual(sorted(os.path.relpath(p, self.root) for p in opened),
                         ["Applications/Other.app/Contents/Info.plist",
                          "Applications/Thing.app/Contents/Info.plist"])


class DefaultSizingTests(Base):
    def run_main(self, argv, scan_disk=None):
        out, err = io.StringIO(), io.StringIO()
        patches = [mock.patch.object(r, "scan", lambda cfg, progress=None: ([], [])),
                   mock.patch.object(r, "space_overview", lambda: None),
                   mock.patch("sys.stdout", out), mock.patch("sys.stderr", err)]
        if scan_disk:
            patches.append(mock.patch.object(r, "scan_disk", scan_disk))
        for p in patches:
            p.start()
        try:
            code = r.main(argv + ["--root", self.root])
        finally:
            for p in reversed(patches):
                p.stop()
        return code, out.getvalue(), err.getvalue()

    def test_sizes_are_part_of_a_normal_run(self):
        code, out, _ = self.run_main(["--dry-run"])
        self.assertEqual(code, 0)
        self.assertIn("the whole disk", out)
        _, out, _ = self.run_main(["--dry-run", "--json"])
        self.assertIsNotNone(json.loads(out)["disk_account"])

    def test_sizing_can_be_skipped(self):
        def never(*a, **kw):
            raise AssertionError("sized anyway")
        code, out, _ = self.run_main(["--dry-run", "--skip", "sizes"], never)
        self.assertEqual(code, 0)
        self.assertNotIn("the whole disk", out)

    def test_ctrl_c_skips_sizing_and_goes_on(self):
        def interrupted(*a, **kw):
            raise KeyboardInterrupt
        code, out, err = self.run_main(["--dry-run"], interrupted)
        self.assertEqual(code, 0)
        self.assertIn("nothing found", out)
        self.assertIn("size scan skipped", err)

    def test_bar(self):
        self.assertEqual(r.bar_cells(0.5, 0, width=8, fancy=False), "####----")
        self.assertEqual(r.bar_cells(7, 0, width=4, fancy=False), "####")
        slide = [r.bar_cells(None, n, width=8, fancy=False) for n in range(13)]
        self.assertEqual({(len(s), s.count("#")) for s in slide}, {(8, 2)})
        self.assertEqual(slide[0], slide[12])

    def progress_line(self, last, dirs=0, size=0):
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            progress = r.Progress(enabled=True)
            progress.start("sizing", last)
            progress.dirs, progress.bytes = dirs, size
            progress.tick("/x/y")
        return err.getvalue()

    def test_eta_comes_from_the_last_run(self):
        line = self.progress_line(r.LastRun(bytes=4 * r.GiB, dirs=100, seconds=80), dirs=24, size=3 * r.GiB)
        self.assertIn("25%", line)                       # folders, not bytes
        self.assertIn("~0:45 left", line)                # three quarters of three quarters of 80 s
        self.assertIn("almost done", self.progress_line(r.LastRun(dirs=10, seconds=80), dirs=50))

    def test_no_eta_without_a_timed_last_run(self):
        line = self.progress_line(r.LastRun(bytes=4 * r.GiB), size=r.GiB)
        self.assertIn("25%", line)
        self.assertNotIn("left", line)
        self.assertNotIn("%", self.progress_line(None))

    def test_report_remembers_folders_and_duration(self):
        rdir = self.p("state")
        self.assertEqual(r.last_run(rdir), r.LastRun())
        mkfile(self.p("home", "a", "b", "f"), 10)
        with mock.patch.object(r, "HOME", self.p("home")), \
                mock.patch.object(r, "volume_root", lambda: (self.p("home"), self.p("home"))):
            r.scan_disk([], r.Config(roots=[self.p("home")]), r.Progress(enabled=False), rdir=rdir)
        last = r.last_run(rdir)
        self.assertEqual(last.dirs, 3)                   # home, a, b
        self.assertGreater(last.bytes, 0)

    def test_picker_note(self):
        self.assertEqual(r.disk_note(r.Disk(0)), "")
        self.assertIn("nothing changed", r.disk_note(r.Disk(0, since=time.time())))
        note = r.disk_note(r.Disk(0, since=time.time(), changes=[("a/b", r.GiB), ("c", -r.GiB)]))
        self.assertIn("+1.0G ", note)
        self.assertIn("a/b/, 1 more", note)


class PrivacyTests(Base):
    def test_scans_never_open_a_file(self):
        for parts in (("proj", ".terraform", "f"), ("lm", "pub", "m", "w"), ("hub", "models--a--b", "w"),
                      ("trash", "x"), (".aws", "credentials"), ("proj", "package.json")):
            mkfile(self.p(*parts), 2 * r.MiB)

        def refuse(*a, **kw):
            raise AssertionError(f"a scan opened {a[0]}")

        with mock.patch("builtins.open", refuse), mock.patch("io.open", refuse), mock.patch("os.open", refuse), \
                mock.patch.object(r, "find_tool", lambda n: None):
            found, _ = r.walk_roots(self.cfg(big_file=r.MiB))
            r.detect_artifacts(self.cfg(), found, time.time())
            r.detect_trash(self.p("trash"))
            r.detect_models([self.p("lm")], self.p("hub"), self.p("none"))
            r.walk_sizes(self.root, keep=1)

    def test_no_command_that_prints_environments(self):
        run = fake_run({"-x ollama": (0, "1\n"), "system df --format {{json .}}": (0, "")})
        os.makedirs(self.p("ollama"))
        with mock.patch.object(r, "_run", run), mock.patch.object(r, "find_tool", lambda n: "/fake/" + n), \
                mock.patch.object(r, "HOME", self.root), mock.patch.object(r, "IS_MAC", True):
            r.scan(self.cfg())
            r.space_overview()
            r.detect_models([], self.p("none"), self.p("ollama"))
        self.assertTrue(run.calls)
        for cmd in run.calls:
            self.assertNotEqual(os.path.basename(cmd[0]), "ps")
            self.assertNotIn("inspect", cmd)


class DeleteTests(Base):
    def item(self, path, guard=None, name=None):
        return r.Item("x", 1, r.PRESELECT, path=path, guard=guard or self.root,
                      expect_name=name or os.path.basename(path))

    def refused(self, item, cfg=None):
        with self.assertRaises(r.Refused) as cm:
            r.check_path(item, cfg or self.cfg())
        return str(cm.exception)

    def test_check_path_accepts_normal_target(self):
        target = os.path.dirname(mkfile(self.p("proj", ".terraform", "f")))
        self.assertEqual(r.check_path(self.item(target), self.cfg()), target)

    def test_check_path_refusals(self):
        target = os.path.dirname(mkfile(self.p("proj", ".terraform", "f")))
        os.symlink(target, self.p("link"))
        os.symlink(self.p("proj"), self.p("proj-link"))
        self.assertIn("symlink", self.refused(self.item(self.p("link"))))
        self.assertIn("through a symlink", self.refused(self.item(self.p("proj-link", ".terraform"))))
        self.assertIn("no longer exists", self.refused(self.item(self.p("gone"))))
        self.assertIn("outside", self.refused(self.item(target, guard=self.p("elsewhere"))))
        self.assertIn("name changed", self.refused(self.item(target, name=".venv")))
        self.assertIn("top of the disk", self.refused(self.item(self.root, guard=os.path.dirname(self.root))))

    def test_rm_handles_read_only_trees(self):
        mkfile(self.p("ro", "sub", "f"), 10)
        os.chmod(self.p("ro", "sub"), 0o555)
        os.chmod(self.p("ro"), 0o555)
        r._rm(self.p("ro"))
        self.assertFalse(os.path.exists(self.p("ro")))

    def test_execute_rm_command_and_protected(self):
        target = os.path.dirname(mkfile(self.p("proj", ".terraform", "f")))
        ok = self.item(target)
        cmd = r.Item("cache", 5, r.OPTIONAL, command=["/fake/go", "clean", "-cache"], as_user=True)
        prot = r.Item("vol", 5, r.PROTECTED, command=["/fake/docker", "volume", "rm"])
        run = fake_run({})  # every command fails
        with mock.patch.object(r, "_run", run), mock.patch.object(r, "SUDO_USER", "alice"):
            res = r.execute([ok, cmd, prot], self.cfg())
        self.assertEqual([(x.ok, x.message) for x in res],
                         [(True, "deleted"), (False, "last line"), (False, "protected")])
        self.assertFalse(os.path.exists(target))
        self.assertEqual(run.calls, [["sudo", "-u", "alice", "-H", "--", "/fake/go", "clean", "-cache"]])


class SelectionTests(unittest.TestCase):
    def items(self):
        return [r.Item("stale", 1, r.PRESELECT), r.Item("recent", 1, r.OPTIONAL),
                r.Item("check", 1, r.REVIEW), r.Item("busy", 1, r.PROTECTED)]

    def picked(self, items):
        return [i.label for i in items if i.selected]

    def test_category_toggle_skips_review_and_protected(self):
        cat = r.Category("c", "t", "h", self.items())
        self.assertEqual(r.toggle_category(cat), "")
        self.assertEqual(self.picked(cat.items), ["stale", "recent"])
        cat.items[2].selected = True              # picked by hand inside the category
        r.toggle_category(cat)                    # all safe ones on -> clears everything
        self.assertEqual(self.picked(cat.items), [])

    def test_category_of_only_review_items_explains(self):
        cat = r.Category("c", "t", "h", [r.Item("check", 1, r.REVIEW)])
        self.assertIn("one by one", r.toggle_category(cat))
        self.assertEqual(self.picked(cat.items), [])

    def test_select_all_inside_category_includes_review(self):
        items = self.items()
        r.toggle_items(items, include_review=True)
        self.assertEqual(self.picked(items), ["stale", "recent", "check"])
        r.toggle_items(items, include_review=True)
        self.assertEqual(self.picked(items), [])

    def test_fit_keeps_the_end(self):
        self.assertEqual(r.fit("/a/very/long/path/.terraform", 12), "…/.terraform")
        self.assertEqual(r.fit("short", 12), "short")


class SpaceTests(Base):
    BOOT = 1791801117
    AVAIL, IMPORTANT = 119286214656, 178640724393
    TOP = ("Processes: 812 total, 4 running\nPhysMem: 35G used\n\n"
           "PID    MEM    COMMAND         \n"
           "571    63G    fseventsd       \n"
           "87717  6046M+ com.apple.Virtua\n"
           "66139  1772M- Microsoft Teams \n"
           "4242   512K   tiny\n")

    def apfs(self):
        def vol(dev, name, role, size):
            return {"DeviceIdentifier": dev, "Name": name, "Roles": [role] if role else [], "CapacityInUse": size}
        other = {"ContainerReference": "disk5", "CapacityCeiling": 950 * r.GiB, "CapacityFree": 300 * r.GiB,
                 "Volumes": [vol("disk5s1", "SSD", None, 600 * r.GiB)]}
        main = {"ContainerReference": "disk3", "CapacityCeiling": 460 * r.GiB, "CapacityFree": 111 * r.GiB,
                "Volumes": [vol("disk3s1", "Macintosh HD", "System", 12 * r.GiB),
                            vol("disk3s2", "Preboot", "Preboot", 10 * r.GiB),
                            vol("disk3s3", "Recovery", "Recovery", r.GiB),
                            vol("disk3s4", "Update", "Update", 85 * r.MiB),
                            vol("disk3s5", "Data", "Data", 265 * r.GiB), vol("disk3s6", "VM", "VM", 60 * r.GiB)]}
        return plistlib.dumps({"Containers": [other, main]}).decode()

    def outputs(self, swap_used="59850.12M"):
        sysctl = (f"{36 * r.GiB}\ntotal = 61440.00M  used = {swap_used}  free = 1589.88M  (encrypted)\n"
                  f"{{ sec = {self.BOOT}, usec = 976501 }} Mon Oct 12 12:31:57 2026\n")
        # diskutil info takes a mount point or device, not a folder, so the home folder's device comes from df
        df = ("Filesystem   512-blocks      Used Available Capacity  Mounted on\n"
              "/dev/disk3s5  965595304 623598904 162670600    80%    /System/Volumes/Data\n")
        return {
            f"-P {r.HOME}": (0, df),
            "apfs list -plist": (0, self.apfs()),
            "-n hw.memsize vm.swapusage kern.boottime": (0, sysctl),
            "-l 1 -o mem -n 5 -stats pid,mem,command": (0, self.TOP),
            f"-l JavaScript -e {r.PURGEABLE_JXA} {r.HOME}": (0, f"{self.AVAIL} {self.IMPORTANT}\n"),
        }

    def overview(self, outputs):
        run = fake_run(outputs)
        with mock.patch.object(r, "IS_MAC", True), mock.patch.object(r, "find_tool", lambda n: "/fake/" + n), \
                mock.patch.object(r, "_run", run):
            return r.space_overview(), run

    def test_overview_splits_the_container_by_volume_role(self):
        sp, _ = self.overview(self.outputs())
        self.assertEqual((sp.total, sp.free), (460 * r.GiB, 111 * r.GiB))
        got = {label: size for label, size, _ in sp.groups}
        self.assertEqual(got, {"data": 265 * r.GiB, "swap": 60 * r.GiB, "macOS": 23 * r.GiB + 85 * r.MiB})
        self.assertEqual(sp.purgeable, self.IMPORTANT - self.AVAIL)

    def test_high_swap_lists_the_biggest_memory_users(self):
        sp, _ = self.overview(self.outputs())
        self.assertTrue(sp.swap_high)
        self.assertEqual(sp.top_memory, [(571, 63 * r.GiB, "fseventsd"), (87717, 6046 * r.MiB, "com.apple.Virtua"),
                                         (66139, 1772 * r.MiB, "Microsoft Teams"), (4242, 512 * 1024, "tiny")])

    def test_low_swap_skips_top(self):
        sp, run = self.overview(self.outputs(swap_used="512.00M"))
        self.assertFalse(sp.swap_high)
        self.assertEqual(sp.top_memory, [])
        self.assertFalse(any(c[0].endswith("/top") for c in run.calls))

    def test_overview_falls_back_without_diskutil(self):
        out = self.outputs()
        del out["apfs list -plist"]
        sp, _ = self.overview(out)
        self.assertEqual(sp.groups, [])
        self.assertEqual(sp.total, shutil.disk_usage(r.HOME).total)

    def test_no_overview_off_mac(self):
        with mock.patch.object(r, "IS_MAC", False):
            self.assertIsNone(r.space_overview())

    def test_lines_explain_where_the_space_went(self):
        sp, _ = self.overview(self.outputs())
        text = "\n".join(r.space_lines(sp, now=self.BOOT + 66.5 * DAY))
        for want in ("460.0G", "data", "265.0G", "swap", "60.0G", "RAM 36.0G", "up 66d", "System 12.0G",
                     "111.0G", "purgeable 55.3G", "reboot", "fseventsd 63.0G (pid 571)"):
            self.assertIn(want, text)

    def test_report_and_json_include_the_overview(self):
        sp, _ = self.overview(self.outputs())
        out = io.StringIO()
        r.print_report([], limit=10, out=out, space=sp)
        self.assertIn("where the space is", out.getvalue())
        data = json.loads(json.dumps(r.report_json([], [], space=sp)))
        self.assertEqual(data["space"]["swap_used"], sp.swap_used)

    def run_main(self, overview):
        out = io.StringIO()
        with mock.patch.object(r, "scan", lambda cfg, progress=None: ([], [])), \
                mock.patch.object(r, "space_overview", overview), mock.patch("sys.stdout", out):
            self.assertEqual(r.main(["--dry-run", "--json", "--root", self.root]), 0)
        return json.loads(out.getvalue())

    def test_main_reports_the_overview(self):
        data = self.run_main(lambda: r.Space(total=10, free=4, swap_used=3))
        self.assertEqual((data["space"]["free"], data["space"]["swap_used"]), (4, 3))

    def test_broken_overview_is_only_a_warning(self):
        def boom():
            raise ValueError("bad plist")
        data = self.run_main(boom)
        self.assertIsNone(data["space"])
        self.assertIn("disk overview: bad plist", data["warnings"])


class CliTests(Base):
    def test_arg_validation(self):
        self.assertTrue(r.parse_args(["--rocks", "--json"]).rocks)
        self.assertEqual(r.parse_args(["--skip", "apps,system", "--skip", "docker"]).skip,
                         {"apps", "system", "docker"})
        for argv in (["--json"], ["--dry-run", "--limit", "-1"], ["--big-file-gb", "0"],
                     ["--skip", "everything"], ["--rocks", "--skip", "sizes"]):
            with self.assertRaises(SystemExit), mock.patch("sys.stderr", io.StringIO()):
                r.parse_args(argv)

    def test_report_and_json(self):
        cat = r.Category("c", "things", "hint")
        cat.items = [r.Item("a", 3 * r.GiB, r.PRESELECT, note="unused 9d"),
                     r.Item("b", -1, r.PROTECTED, note="in use")]
        out = io.StringIO()
        r.print_report([cat], limit=10, out=out)
        text = out.getvalue()
        self.assertIn("things   3.0G in 2 item(s), selected by default 3.0G", text)
        self.assertIn("[-]        ?", text)
        json.dumps(r.report_json([cat], ["w"]))

    def test_privacy_warning_points_at_full_disk_access(self):
        import errno
        r.DENIED.note("/x", OSError(errno.EPERM, "nope"))
        self.assertIn("Full Disk Access", r.DENIED.warnings()[0])


if __name__ == "__main__":
    unittest.main()
