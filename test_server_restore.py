#!/usr/bin/env python3
"""Tests of server-restore.py with fake docker, restic, systemd and server-rebuild, in a temporary folder.
Touches nothing else on the computer. Run: python3 test_server_restore.py (needs git)"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
OLD, NEW, NEWER = ("sha256:" + c * 64 for c in "abc")

FAKE = r'''#!%s
import json, os, shutil, sys
T = os.environ["T"]; name = os.path.basename(sys.argv[0]); a = sys.argv[1:]
S = json.load(open(T + "/state")); 
def done(): json.dump(S, open(T + "/state", "w")); sys.exit(0)
line = " ".join([name] + a)
open(T + "/log", "a").write(line + "\n")
fail = os.environ.get("FAIL")
if fail and fail in line:
    if not os.path.exists(T + "/failed") or os.environ.get("FAIL_ALWAYS"): open(T + "/failed", "w"); sys.exit("fake failure: " + line)
kill = os.environ.get("KILL")
if kill and kill in line: os.kill(os.getppid(), 9); sys.exit(1)
if name == "docker":
    if a[0] == "inspect":
        r = S["running"].get(a[-1])
        if not r: sys.exit("no such container")
        print("t0 true none" if "StartedAt" in a[2] else r["image"] + " " + r["id"]); done()
    if a[:2] == ["image", "inspect"]:
        i = a[2] if a[2].startswith("sha256:") else S["local"].get(a[2])
        if not i or i not in S["local"].values(): sys.exit("no such image")
        print(json.dumps([{"Id": i, "Created": "2026-01-01T0", "Config": {"Labels": {"org.opencontainers.image.version": S["names"][i]}}}])); done()
    if a[0] == "pull":
        r = a[-1]; S["local"][r] = r.split("@")[1] if "@" in r else S["registry"][r]; done()
    if a[0] == "tag": S["local"][a[2]] = S["local"][a[1]]; done()
if name == "server-rebuild":
    if a[0] == "switch":
        pins = json.load(open(T + "/repo/container-versions.json")); S["conf"] = {k: pins.get(k, v) for k, v in S["normal"].items()}
    done()
if name == "systemctl":
    if a[0] == "is-active": print(S.get("active", {}).get(a[1], "inactive"))
    app = a[1][7:-8]
    if a[0] == "stop": S["running"].pop(app, None)
    if a[0] == "start":
        img = S["conf"][app]; S["running"][app] = {"image": img, "id": S["local"][img]}
        f = T + "/appdata/app/db"
        if app == "App": open(f, "a").write("|run by " + S["names"][S["local"][img]])   # an app changes its data when it starts
    done()
if name == "nix": print("same"); done()
if name == "restic-r2":
    if a[0] == "snapshots": print(json.dumps([{"id": "1" * 64, "time": "2027-01-02T04:00:00.123456789+01:00"}, {"id": "2" * 64, "time": "2027-01-03T04:00:00.1+01:00"}])); done()
    if a[0] == "dump":
        if a[1][0] == "1": sys.exit("not in snapshot")
        print(json.dumps({"App": {"image": "reg/app:latest", "exact": "reg/app@%s", "version": "1.0"}, "Nodata": {"image": "reg/nodata:latest", "exact": "reg/nodata@%s", "version": "1.0"}})); done()
    if a[0] == "restore":
        to = a[a.index("--target") + 1] + "/app"; os.makedirs(to); open(to + "/db", "w").write("backup " + a[1][0]); done()
sys.exit("fake: unknown " + line)
'''


class Restore(unittest.TestCase):
    def setUp(self):
        self.t = t = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, t)
        for d in ("bin", "appdata/app/cache", "appdata/big", "repo", "aside"):
            os.makedirs(f"{t}/{d}")
        for n in ("docker", "restic-r2", "systemctl", "server-rebuild", "nix"):
            open(f"{t}/bin/{n}", "w").write(FAKE % (sys.executable, OLD, OLD))
            os.chmod(f"{t}/bin/{n}", 0o755)
        open(f"{t}/appdata/app/db", "w").write("live")
        open(f"{t}/appdata/big/db", "w").write("big")
        open(f"{t}/repo/container-versions.json", "w").write("{}\n")
        self.env = {**os.environ, "PATH": f"{t}/bin:{os.environ['PATH']}", "T": t, "GIT_CONFIG_GLOBAL": "/dev/null",
                    **{f"GIT_{w}_{k}": "t@example.org" for w in ("AUTHOR", "COMMITTER") for k in ("NAME", "EMAIL")}}
        for c in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"]):
            subprocess.run(["git", "-C", f"{t}/repo", *c], check=True, env=self.env)
        normal = {"App": "reg/app:latest", "Nodata": "reg/nodata:latest", "Big": "reg/big:latest"}
        self.write_state({"normal": normal, "conf": normal, "names": {OLD: "1.0", NEW: "2.0", NEWER: "3.0"},
                          "local": {i: NEW for i in normal.values()}, "registry": {i: NEW for i in normal.values()},
                          "running": {a: {"image": i, "id": NEW} for a, i in normal.items()}})
        json.dump({"apps": {"App": {"image": normal["App"], "folders": ["app"]}, "Nodata": {"image": normal["Nodata"], "folders": []},
                            "Big": {"image": normal["Big"], "folders": ["big"]}},
                   "appdata": f"{t}/appdata", "repo": f"{t}/repo", "aside": f"{t}/aside", "files": f"{t}/files", "history": f"{t}/history",
                   "versions": "/v.json", "excludes": [f"{t}/appdata/big", f"{t}/appdata/app/cache"], "git": ["git"], "root": False,
                   "system": "flake", "cache": f"{t}/cache", "busy_units": ["server-backup", "container-update"],
                   "health_seconds": 2, "steady_seconds": 0, "test": True}, open(f"{t}/cfg", "w"))

    def write_state(self, s):
        json.dump(s, open(f"{self.t}/state", "w"))

    def state(self):
        return json.load(open(f"{self.t}/state"))

    def go(self, *args, code=0, stdin="", **env):
        p = subprocess.run([sys.executable, "-I", f"{HERE}/server-restore.py", f"{self.t}/cfg", *args], input=stdin,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env={**self.env, **env})
        self.assertEqual(p.returncode, code, p.stdout)
        return p.stdout

    def db(self):
        return open(f"{self.t}/appdata/app/db").read()

    def pins(self):
        return json.load(open(f"{self.t}/repo/container-versions.json"))

    def runs(self, app="App"):
        return self.state()["running"][app]

    def aside(self):
        return [x for x in os.listdir(f"{self.t}/aside") if x != ".lock"]

    def assertOriginal(self):
        self.assertEqual(self.db().split("|")[0], "live")
        self.assertNotIn("1.0", self.db())
        self.assertEqual(self.pins(), {})
        self.assertEqual(self.runs(), {"image": "reg/app:latest", "id": NEW})
        self.assertEqual(subprocess.run(["git", "-C", f"{self.t}/repo", "status", "--porcelain"], stdout=subprocess.PIPE, env=self.env).stdout, b"")

    def test_restore_and_revert(self):
        self.go("restore", "App", "both", "--yes")
        self.assertEqual(self.db(), "backup 2|run by 1.0")
        self.assertEqual(self.pins(), {"App": f"reg/app@{OLD}"})
        self.assertEqual(self.runs()["id"], OLD)
        self.assertTrue(os.path.isdir(f"{self.t}/appdata/app/cache"))
        self.assertIn("App", self.go("status"))
        self.go("revert", "App", "--yes")
        self.assertOriginal()
        self.assertEqual(self.db(), "live|run by 2.0")
        self.assertEqual(self.aside(), [])
        self.assertIn("reverted", self.go("list", "App"))

    def test_data_only(self):
        self.go("restore", "App", "data", "--backup", "2027-01-02", "--yes")
        self.assertEqual(self.db(), "backup 1|run by 2.0")
        self.assertNotIn("server-rebuild", open(f"{self.t}/log").read())
        self.go("revert", "--yes")
        self.assertOriginal()

    def test_version_only(self):
        self.go("restore", "App", "version", "--yes")
        self.assertEqual(self.db(), "live|run by 1.0")
        self.go("revert", "App", "--yes")   # what was saved in between stays
        self.assertEqual((self.db(), self.pins(), self.runs()["id"]), ("live|run by 1.0|run by 2.0", {}, NEW))
        self.assertEqual(self.aside(), [])

    def test_version_only_revert_with_data(self):
        self.go("restore", "App", "version", "--yes")
        self.go("revert", "App", "--data-too", "--yes")
        self.assertOriginal()

    def test_revert_one_half_at_a_time(self):
        for first, second in (("data", "version"), ("version", "data")):
            with self.subTest(first):
                self.go("restore", "App", "both", "--yes")
                self.go("revert", "App", first, "--yes")
                self.assertEqual(self.db().split("|")[0], "live" if first == "data" else "backup 2")
                self.assertEqual(self.runs()["id"], OLD if first == "data" else NEW)
                self.go("revert", "App", first, "--yes", code=1)
                self.go("revert", "App", second, "--yes")
                self.assertEqual((self.db().split("|")[0], self.pins(), self.runs()["id"]), ("live", {}, NEW))
                self.assertEqual(self.aside(), [])

    def test_data_and_version_restored_separately(self):
        """The older of the two can be reverted without touching the newer one."""
        self.go("restore", "App", "data", "--yes")
        self.go("restore", "App", "version", "--yes")
        self.go("revert", "App", "data", "--yes")
        self.assertEqual((self.db().split("|")[0], self.runs()["id"]), ("live", OLD))
        self.go("revert", "App", "version", "--yes")
        self.assertEqual((self.db().split("|")[0], self.pins(), self.runs()["id"]), ("live", {}, NEW))

    def test_half_revert_killed_and_repeated(self):
        for half in ("data", "version"):
            for step in ("systemctl stop docker-App", "systemctl start"):
                with self.subTest(half + " " + step):
                    self.go("restore", "App", "both", "--yes")
                    self.go("revert", "App", half, "--yes", code=-9, KILL=step)
                    self.go("revert", "App", "--yes")   # finishes the same half
                    self.assertEqual((self.db().split("|")[0], self.runs()["id"]), ("live", OLD) if half == "data" else ("backup 2", NEW))
                    self.go("revert", "App", "--yes")
                    self.assertEqual((self.db().split("|")[0], self.pins(), self.runs()["id"]), ("live", {}, NEW))

    def test_old_backup_without_versions(self):
        self.assertIn("isn't changed", self.go("restore", "App", "both", "--backup", "1111", "--yes"))
        self.assertEqual(self.pins(), {})

    def test_list_shows_which_backup_is_from_before_the_update(self):
        for _ in range(2):  # the second time from the cache
            lines = self.go("list", "App").splitlines()
            newest, older = [x for x in lines if x.startswith(("  2222", "  1111"))]
            self.assertIn("1.0 (aaaaaaaa)", newest)
            self.assertIn("<- last before the change to 2.0 (bbbbbbbb)", newest)
            self.assertIn("version not recorded", older)
            self.assertIn("  server-restore restore App version --backup 22222222   (or: data, both)", lines)
        self.assertEqual(open(f"{self.t}/log").read().count("dump " + "2" * 64), 1)
        self.go("restore", "App", "both", "--backup", "22222222", "--yes")
        self.assertEqual(self.runs()["id"], OLD)
        self.assertIn("same version", self.go("restore", "App", "both", "--yes"))

    def test_app_without_data(self):
        self.assertIn("isn't in the backup", self.go("restore", "Nodata", "data", "--yes", code=1))
        self.go("restore", "Nodata", "version", "--yes")
        self.assertEqual(self.runs("Nodata")["id"], OLD)
        self.go("revert", "Nodata", "--yes")
        self.assertEqual(self.runs("Nodata")["id"], NEW)

    def test_excluded_app_is_never_restored_from_backup(self):
        self.go("restore", "Big", "both", "--yes", code=1)
        self.go("restore", "Big", "--image", f"reg/big@{OLD}", "--yes")
        self.assertEqual(open(f"{self.t}/appdata/big/db").read(), "big")

    def test_two_restores_revert_one_at_a_time(self):
        self.go("restore", "App", "both", "--yes")
        self.go("restore", "App", "data", "--backup", "1111", "--yes")
        self.go("revert", "App", "--yes")
        self.assertEqual((self.db().split("|")[0], self.runs()["id"]), ("backup 2", OLD))
        self.go("revert", "App", "--yes")
        self.assertOriginal()

    def test_latest_moved_meanwhile(self):
        """Revert brings back the image from before, not whatever :latest is now (as after a reinstall)."""
        self.go("restore", "App", "both", "--yes")
        s = self.state()
        s["local"]["reg/app:latest"] = NEWER
        self.write_state(s)
        self.go("revert", "App", "--yes")
        self.assertOriginal()

    def test_unpin_and_revert_it(self):
        self.go("restore", "App", "both", "--yes")
        s = self.state()
        s["registry"]["reg/app:latest"] = NEWER
        self.write_state(s)
        self.go("unpin", "App", "--yes")
        self.assertEqual((self.pins(), self.runs()["id"]), ({}, NEWER))
        self.go("revert", "App", "--yes")
        self.assertEqual((self.pins(), self.runs()["id"]), ({"App": f"reg/app@{OLD}"}, OLD))

    def test_every_failing_step_puts_it_back(self):
        for step in ("restic-r2 restore", "docker pull", "server-rebuild build", "systemctl stop docker-App", "server-rebuild switch", "systemctl start"):
            with self.subTest(step):
                if os.path.exists(f"{self.t}/failed"):
                    os.remove(f"{self.t}/failed")
                self.assertIn("as it was before", self.go("restore", "App", "both", "--yes", code=1, FAIL=step))
                self.assertOriginal()
                self.assertEqual(self.aside(), [])

    def test_killed_restore_can_be_reverted(self):
        """As in a power cut, at every step."""
        for step in ("restic-r2 restore", "server-rebuild build", "systemctl stop docker-App", "server-rebuild switch", "systemctl start"):
            with self.subTest(step):
                self.go("restore", "App", "both", "--yes", code=-9, KILL=step)
                self.assertIn("UNFINISHED", self.go("status"))
                self.go("revert", "App", "--yes")
                self.assertOriginal()
                self.assertEqual(self.aside(), [])

    def test_failed_or_killed_revert_can_be_repeated(self):
        for how, code in (("FAIL", 1), ("KILL", -9)):
            for step in ("server-rebuild build", "systemctl stop docker-App", "server-rebuild switch", "systemctl start"):
                with self.subTest(how + " " + step):
                    if os.path.exists(f"{self.t}/failed"):
                        os.remove(f"{self.t}/failed")
                    self.go("restore", "App", "both", "--yes")
                    self.go("revert", "App", "--yes", code=code, **{how: step})
                    self.go("revert", "App", "--yes")
                    self.assertOriginal()
                    self.assertEqual(self.aside(), [])

    def test_refuses(self):
        self.assertIn("nothing changed", self.go("restore", "App", "both", code=1, stdin="no\n"))
        self.assertIn("data, version or both", self.go("restore", "App", "--yes", code=1))
        self.go("restore", "Nope", "--yes", code=1)
        self.go("restore", "App", "both", "--backup", "2020-01-01", "--yes", code=1)
        self.go("restore", "App", "--image", f"other/app@{OLD}", "--yes", code=1)
        self.go("revert", "App", "--yes", code=1)
        s = self.state()
        s["active"] = {"server-backup.service": "activating"}
        self.write_state(s)
        self.assertIn("server-backup is running", self.go("restore", "App", "both", "--yes", code=1))
        s["active"] = {}
        self.write_state(s)
        open(f"{self.t}/repo/other", "w").write("x")
        self.assertIn("uncommitted", self.go("restore", "App", "both", "--yes", code=1))
        self.assertEqual(self.db(), "live")
        self.assertEqual(self.aside(), [])

    def test_menu(self):
        self.assertIn("<- last before the change to 2.0", self.go(stdin="1\n\n3\nyes\n"))   # App, the newest backup, data and version
        self.assertEqual(self.db(), "backup 2|run by 1.0")

    def test_files_and_clean(self):
        self.go("files", "App")
        self.assertOriginal()
        self.assertEqual(len(os.listdir(f"{self.t}/files")), 1)
        self.go("restore", "App", "both", "--yes")
        self.go("clean", "App", "--yes")
        self.assertEqual(self.aside(), [])
        self.assertEqual(json.loads(self.go("versions"))["App"]["exact"], f"reg/app@{OLD}")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        unittest.main(warnings="ignore")
    # Each test in its own process, a few at a time.
    names = [f"Restore.{n}" for n in unittest.TestLoader().getTestCaseNames(Restore)]
    with ThreadPoolExecutor(4) as pool:
        done = list(pool.map(lambda n: subprocess.run([sys.executable, __file__, n], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True), names))
    for n, p in zip(names, done):
        print("ok   " if p.returncode == 0 else "FAIL ", n, "" if p.returncode == 0 else "\n" + p.stdout)
    sys.exit(any(p.returncode for p in done))
