"""server-restore: put an app back to an earlier backup and/or version, or any file or folder in the backup, and undo that again.
Usage: server-restore.py <config.json> [command]. See README.md; tests in test_server_restore.py.

How a restore works (nothing is changed until everything needed is downloaded and built):
  1. fetch the app's folders from the backup and the older image, and build the configuration
  2. stop the container, move its current folders to <aside>/<id>/before, move the fetched ones in place
  3. write the version in container-versions.json, switch to it, start the container, commit
If a step fails, everything is put back. `revert` does the same backwards from <aside>/<id>.
A file or folder given by its path (/...) goes the same way, but is copied instead of moved: it may be on another disk.
"""
import argparse
import datetime
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

CFG = json.load(open(sys.argv[1]))
APPS, APPDATA, ASIDE = CFG["apps"], CFG["appdata"], CFG["aside"]
FILES, REPO, HISTORY = CFG["files"], CFG["repo"], CFG["history"]
PINS = os.path.join(REPO, "container-versions.json")
VERSIONS_IN_BACKUP = CFG["versions"]


class Stop(Exception):
    """Something the user must know; nothing (more) is done."""


def say(text=""):
    try:
        print(text, flush=True)
    except OSError:
        pass  # the terminal is gone: go on anyway, a half-done restore is worse


def run(*cmd, check=True):
    p = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if check and p.returncode:
        tail = "\n".join((p.stderr or p.stdout).strip().splitlines()[-15:])
        raise Stop(f"{' '.join(cmd[:4])} failed:\n{tail}")
    return p.stdout.strip() if check else p


def ask(question):
    try:
        return input(question).strip()
    except EOFError:
        raise Stop("no answer (without a terminal, use the full command with --yes)")


def confirm(args):
    if not args.yes and ask("\nGo ahead? Type yes: ").lower() != "yes":
        raise Stop("nothing changed")


# --- versions

def exact(image, image_id):
    """name@sha256:..., usable as `image`. The image id is the registry's digest (containerd image store)."""
    repo = image.split("@")[0]
    if ":" in repo.rsplit("/", 1)[-1]:
        repo = repo.rsplit(":", 1)[0]
    return f"{repo}@{image_id}"


def image_info(image, ref=None):
    """The local image `ref` (default: what the name `image` means now)."""
    p = run("docker", "image", "inspect", ref or image, check=False)
    if p.returncode:
        return None
    d = json.loads(p.stdout)[0]
    label = ((d.get("Config") or {}).get("Labels") or {}).get("org.opencontainers.image.version") or ""
    if label in ("", "latest", "stable"):
        label = "built " + d.get("Created", "?")[:10]
    return {"image": image, "exact": exact(image, d["Id"]), "version": label}


def running(app):
    """What the app runs now: {image, exact, version}, or None if it isn't running."""
    p = run("docker", "inspect", "-f", "{{.Config.Image}} {{.Image}}", app, check=False)
    if p.returncode or not p.stdout.strip():
        return None
    image, image_id = p.stdout.split()
    return image_info(image, image_id) or {"image": image, "exact": exact(image, image_id), "version": "unknown"}


def pins():
    return json.load(open(PINS))


def write_pin(app, image):
    d = pins()
    d.pop(app, None)
    if image:
        d[app] = image
    with open(PINS, "w") as f:  # written in place, so it keeps its owner
        f.write(json.dumps(d, indent=2, sort_keys=True) + "\n")


def history(app, frm, to, why):
    os.makedirs(os.path.dirname(HISTORY), exist_ok=True)
    with open(HISTORY, "a") as f:
        f.write(f"{datetime.datetime.now():%F %H:%M}  {app} ({why})\n"
                f"    from  {frm['version']}  {frm['exact']}\n    to    {to['version']}  {to['exact']}\n")


# --- backups and restores made

def snapshots():
    s = json.loads(run("restic-r2", "snapshots", "--tag", "nightly", "--json") or "[]")
    for x in s:
        x["when"] = datetime.datetime.fromisoformat(re.sub(r"(\.\d{1,6})\d*", r"\1", x["time"])).astimezone()
    return sorted(s, key=lambda x: x["when"], reverse=True)


def pick_snapshot(wanted):
    """An id, a date (the last backup that day), or latest."""
    all_ = snapshots()
    for s in all_:
        if wanted == "latest" or s["id"].startswith(wanted) or f"{s['when']:%F}" == wanted:
            return s
    raise Stop(f"no backup '{wanted}'. See: server-restore list")


def version_in(snapshot, app):
    """What the app ran when that backup was made, or None if the backup doesn't say."""
    cached = os.path.join(CFG["cache"], snapshot["id"] + ".json")  # a backup never changes
    try:
        return json.load(open(cached)).get(app)
    except (OSError, ValueError):
        pass
    p = run("restic-r2", "dump", snapshot["id"], VERSIONS_IN_BACKUP, check=False)
    if p.returncode:
        return None  # the backup was made without the list
    found = json.loads(p.stdout)
    try:
        os.makedirs(CFG["cache"], exist_ok=True)
        with open(cached + ".new", "w") as f:
            json.dump(found, f)
        os.replace(cached + ".new", cached)
    except OSError:
        pass  # only slower next time
    return found.get(app)


def label(v):
    return f"{v['version']} ({v['exact'].split('sha256:')[-1][:8]})" if v else "version not recorded"


def backups_of(app, now):
    """[(backup, version then, the version it changed to after this backup or None)], newest first."""
    all_ = snapshots()
    with ThreadPoolExecutor(6) as pool:
        versions = list(pool.map(lambda s: version_in(s, app), all_))
    out, later = [], now
    for s, v in zip(all_, versions):
        out.append((s, v, later if v and later and v["exact"] != later["exact"] else None))
        later = v or later
    return out


def backup_lines(rows):
    width = max([len(label(v)) for _, v, _ in rows] or [0])
    return [f"{s['when']:%F %H:%M %a}  {label(v):{width}}" + (f"  <- last before the change to {label(to)}" if to else "") for s, v, to in rows]


def entries(app=None):
    out = []
    for name in sorted(os.listdir(ASIDE)) if os.path.isdir(ASIDE) else []:
        try:
            m = json.load(open(os.path.join(ASIDE, name, "restore.json")))
        except (OSError, ValueError):
            continue
        if app in (None, m["app"]):
            out.append(m)
    return out


def save(m):
    path = os.path.join(ASIDE, m["id"], "restore.json")
    with open(path + ".new", "w") as f:
        json.dump(m, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(path + ".new", path)


def folders(app):
    return APPS[app]["folders"]


def in_backup(app):
    return bool(folders(app)) and not any(f"{APPDATA}/{f}" in CFG["excludes"] for f in folders(app))


def no_app(app):
    return f"no app '{app}'. The apps: {', '.join(sorted(APPS))}. For a file or folder, give its whole path, from /"


# --- checks before anything is changed

def preflight(app, version_changes, args):
    if CFG["root"] and os.geteuid() != 0:
        raise Stop("run it as root")
    if not is_path(app) and app not in APPS:
        raise Stop(no_app(app))
    for unit in CFG["busy_units"]:
        if run("systemctl", "is-active", unit + ".service", check=False).stdout.strip() in ("active", "activating"):
            raise Stop(f"{unit} is running. Wait until it's done.")
        nxt = run("systemctl", "show", unit + ".timer", "-p", "NextElapseUSecRealtime", "--value", "--timestamp=unix", check=False).stdout.strip()
        if re.fullmatch(r"@\d+", nxt) and 0 <= int(nxt[1:]) - time.time() < 900:
            raise Stop(f"{unit} starts within 15 minutes. Wait until it's done.")
    if version_changes:
        if run(*CFG["git"], "-C", REPO, "status", "--porcelain"):
            raise Stop(f"{REPO} has uncommitted changes. Commit or undo them first: they'd be applied too.")
        want = run("nix", "eval", "--raw", f"{CFG['system']}.config.system.build.toplevel.outPath")
        if want != os.path.realpath("/run/current-system") and not CFG.get("test"):
            text = "The configuration has changes that aren't applied yet. They'll be applied too."
            if args.yes and not args.apply_all:
                raise Stop(text + " Run server-rebuild first, or add --apply-all.")
            say("NOTE: " + text)


def lock():
    os.makedirs(ASIDE, mode=0o700, exist_ok=True)
    f = open(os.path.join(ASIDE, ".lock"), "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise Stop("another server-restore is running")
    return f


# --- the steps

def unit(app):
    return f"docker-{app}.service"


def set_version(app, pin, action):
    write_pin(app, pin)
    run("server-rebuild", action)


def commit(message):
    git = [*CFG["git"], "-C", REPO]
    if run(*git, "status", "--porcelain", "--", PINS):
        p = run(*git, "commit", "-q", "-m", message, "--", PINS, check=False)
        if p.returncode:
            say(f"WARNING: couldn't commit container-versions.json, do it by hand:\n{p.stderr.strip()}")
        elif run(*git, "push", "-q", check=False).returncode:
            say("WARNING: git push failed. The version is set and committed; push it later.")


def healthy(app):
    """Running for 20 seconds without a restart, and healthy if the image has a health check."""
    since, deadline = None, time.time() + CFG["health_seconds"]
    while time.time() < deadline:
        p = run("docker", "inspect", "-f", "{{.State.StartedAt}} {{.State.Running}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}", app, check=False)
        part = p.stdout.split()
        if len(part) == 3 and part[1] == "true":
            if since is None or since[0] != part[0]:
                since = (part[0], time.time())
            if time.time() - since[1] >= CFG["steady_seconds"] and part[2] in ("none", "healthy"):
                return True
        else:
            since = None
        time.sleep(1)
    return False


def put_back(m):
    """The folders as they were before the restore. Can be repeated if it was interrupted."""
    d = os.path.join(ASIDE, m["id"])
    for f in m["folders"]:
        before, live = f"{d}/before/{f}", f"{APPDATA}/{f}"
        if os.path.exists(before):
            if os.path.exists(live):
                os.makedirs(f"{d}/discard", exist_ok=True)
                os.rename(live, f"{d}/discard/{f}")
            os.rename(before, live)


def critical():
    """From here on, closing the terminal or Ctrl-C must not leave things half-done."""
    for s in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(s, signal.SIG_IGN)


def change(app, snapshot, target, pin, why, args):
    """Restore the data (if snapshot) and/or set the version (if target)."""
    if any(m["state"] != "done" for m in entries(app)):
        raise Stop(f"an earlier restore of {app} isn't finished. First run: server-restore revert {app}")
    for m in entries():
        if is_path(m["app"]) and m["state"] != "done" and overlap(places(m), [f"{APPDATA}/{f}" for f in folders(app)]):
            raise Stop(f"an earlier restore of {m['app']} isn't finished. First run: server-restore revert {m['app']}")
    now = running(app)
    if not now:
        if target or not image_info(APPS[app]["image"]):
            raise Stop(f"{app} isn't running, so its current version is unknown. Start it first: systemctl start {unit(app)}")
        now = image_info(APPS[app]["image"])
    old_pin = pins().get(app)
    id_ = f"{datetime.datetime.now():%Y%m%d-%H%M%S}-{app}"
    while os.path.exists(os.path.join(ASIDE, id_)):
        id_ += "-2"
    d = os.path.join(ASIDE, id_)
    m = {"id": id_, "app": app, "parts": (["data"] if snapshot else []) + (["version"] if target else []), "time": f"{datetime.datetime.now():%F %H:%M}", "why": why, "state": "preparing",
         "data_from": f"{snapshot['when']:%F %H:%M}" if snapshot else None, "folders": folders(app),
         "before": now, "after": target or now, "pin_before": old_pin, "pin_after": pin if target else old_pin}
    os.makedirs(d, mode=0o700)
    save(m)
    stopped = switched = False
    try:
        if snapshot:
            say("Fetching the data from the backup (the app keeps running) ...")
            inc = [x for f in folders(app) for x in ("--include", "/" + f)]
            run("restic-r2", "restore", f"{snapshot['id']}:{APPDATA}", "--target", f"{d}/incoming", "--verify", *inc)
            for f in folders(app):
                if not os.path.isdir(f"{d}/incoming/{f}") or not os.listdir(f"{d}/incoming/{f}"):
                    raise Stop(f"that backup has no data for {f}")
                make_excluded(f"{APPDATA}/{f}", f"{d}/incoming/{f}")
        if target:
            say(f"Fetching {target['version']} and building the configuration ...")
            run("docker", "pull", "-q", target["exact"])
            set_version(app, pin, "build")
        critical()
        m["state"] = "applying"
        save(m)
        say(f"Stopping {app} ...")
        stopped = True
        run("systemctl", "stop", unit(app))
        if snapshot:
            os.makedirs(f"{d}/before")
            for f in folders(app):
                if os.path.exists(f"{APPDATA}/{f}"):
                    os.rename(f"{APPDATA}/{f}", f"{d}/before/{f}")
                os.rename(f"{d}/incoming/{f}", f"{APPDATA}/{f}")
        elif folders(app):  # only the version: keep a copy, the other version may change the data
            os.makedirs(f"{d}/copying")
            for f in folders(app):
                run("cp", "-a", f"{APPDATA}/{f}", f"{d}/copying/{f}")
            os.rename(f"{d}/copying", f"{d}/before")
        if target:
            say("Switching version ...")
            switched = True
            set_version(app, pin, "switch")
        say(f"Starting {app} ...")
        run("systemctl", "start", unit(app))
    except BaseException as e:
        critical()
        say("FAILED, putting everything back ...")
        try:
            if stopped:
                run("systemctl", "stop", unit(app))
                put_back(m)
            if target:
                write_pin(app, old_pin)
                if switched:
                    run("server-rebuild", "switch")
            if stopped:
                run("systemctl", "start", unit(app))
            shutil.rmtree(d)
        except BaseException as e2:
            raise Stop(f"{e}\n\nPUTTING IT BACK ALSO FAILED: {e2}\nThe old data is in {d}/before. Try: server-restore revert {app}")
        if isinstance(e, KeyboardInterrupt):
            raise Stop("interrupted, nothing changed")
        raise Stop(f"{e}\n\n{app} is as it was before.")
    shutil.rmtree(f"{d}/incoming", ignore_errors=True)
    m["state"] = "done"
    save(m)
    if target:
        history(app, now, target, why)
        commit(f"{app}: {why}, version {target['version']}")
    return m


def make_excluded(live, path):
    """Folders the backup leaves out (caches, logs): empty ones, with the same owner as now."""
    for e in CFG["excludes"]:
        if e.startswith(live + "/") and os.path.isdir(e):
            new, st = os.path.join(path, os.path.relpath(e, live)), os.stat(e)
            if not os.path.exists(new):
                os.makedirs(new)
                os.chown(new, st.st_uid, st.st_gid)
                os.chmod(new, st.st_mode & 0o7777)


def report(app, ok_text):
    if healthy(app):
        say(f"\nOK: {app} is running. {ok_text}")
        return 0
    say(f"\nWARNING: {app} doesn't run properly. {ok_text}\nLog: journalctl -u {unit(app)} -n 50")
    return 1


# --- a file or folder, by its path

def is_path(app):
    return bool(app) and app.startswith("/")


def inside(path, folder):
    return path == folder or path.startswith(folder.rstrip("/") + "/")


def overlap(a, b):
    return any(inside(x, y) or inside(y, x) for x in a for y in b)


def places(m):
    """What a restore replaced."""
    return [m["app"]] if is_path(m["app"]) else [f"{APPDATA}/{f}" for f in m["folders"]]


def newer_overlapping(m, data):
    """A later restore that touched the same files must be undone first."""
    later = [x for x in entries() if data and x["id"] > m["id"] and x["app"] != m["app"] and (is_path(x["app"]) or is_path(m["app"]))]
    for x in reversed(later):
        if "data" in x["parts"] and overlap(places(m), places(x)):
            raise Stop(f"{x['app']} was restored after that ({x['time']}), with some of the same files. First run: server-restore revert {x['app']}")


def check_path(path, snap):
    """Only what a backup holds completely. Restoring /var/lib, say, would remove what the backup leaves out."""
    if inside(path, ASIDE) or inside(ASIDE, path):
        raise Stop(f"{ASIDE} is where this tool keeps what it replaced")
    if path == APPDATA:
        raise Stop("that's every app at once. Restore one app: server-restore restore <app>")
    for a in APPS:
        if in_backup(a) and path in [f"{APPDATA}/{f}" for f in folders(a)]:
            raise Stop(f"that's all of {a}'s data. Use its name: server-restore restore {a} data")
    if not any(inside(path, p) for p in snap["paths"]):
        raise Stop(f"{path} isn't in the backup as a whole. In it: {', '.join(sorted(snap['paths']))}")


def nodes(snap, path):
    """What the backup has at that path: [itself, what's directly in it], or [] if it isn't there."""
    p = run("restic-r2", "ls", "--json", snap["id"], path)
    found = [x for x in map(json.loads, p.splitlines()) if x.get("path") and inside(x["path"], path)]
    return sorted(found, key=lambda x: x["path"]) if any(x["path"] == path for x in found) else []


def size(n):
    for unit_ in ("B", "KB", "MB"):
        if n < 1000:
            break
        n /= 1000
    else:
        unit_ = "GB"
    return f"{n:.0f} B" if unit_ == "B" else f"{n:.1f} {unit_}"


def describe(node):
    if not node:
        return "not in it"
    return f"{'folder' if node['type'] == 'dir' else size(node.get('size', 0))}, changed {node['mtime'][:16].replace('T', ' ')}"


def path_rows(path):
    """[(backup, line)], newest first: what each backup has there."""
    all_ = snapshots()
    with ThreadPoolExecutor(6) as pool:
        found = list(pool.map(lambda s: (nodes(s, path) or [None])[0], all_))
    return [(s, f"{s['when']:%F %H:%M %a}  {describe(n)}") for s, n in zip(all_, found)]


def units_for(path):
    """The services that must stand still while it's replaced, and start again to read it."""
    out = [unit(a) for a in sorted(APPS) if any(inside(path, f"{APPDATA}/{f}") for f in folders(a))]
    out += [u for p, units in sorted(CFG.get("units", {}).items()) if inside(path, p) for u in units]
    return [u for u in dict.fromkeys(out) if run("systemctl", "is-active", u, check=False).stdout.strip() in ("active", "activating")]


def delete(path):
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.remove(path)


def replace(src, path):
    """A copy of src in path's place (src None: nothing there). Can be repeated if it was interrupted, as src stays."""
    folder, name = os.path.split(path)
    new, old = (f"{folder}/.{name}.server-restore-{x}" for x in ("new", "old"))
    delete(new)
    if src:
        run("cp", "-a", "-T", src, new)
    if os.path.lexists(path):
        if src and not os.path.isdir(src) and not os.path.isdir(path):
            os.replace(new, path)
            return
        delete(old)
        os.rename(path, old)
    if src:
        os.rename(new, path)
    delete(old)


def put_back_path(m):
    before = os.path.join(ASIDE, m["id"], "before")
    if os.path.isdir(before):  # complete, or it wouldn't have this name. Without it, nothing was replaced yet
        src = os.path.join(before, os.path.basename(m["app"]))
        replace(src if os.path.lexists(src) else None, m["app"])


def fetch_path(snap, path, to):
    folder, name = os.path.split(path)
    pattern = re.sub(r"([\\*?\[])", r"\\\1", name)
    run("restic-r2", "restore", f"{snap['id']}:{folder}", "--target", to, "--verify", "--include", "/" + pattern)
    if not os.path.lexists(f"{to}/{name}"):
        raise Stop(f"{path} didn't come out of the backup")
    return f"{to}/{name}"


def start_units(units):
    for u in units:
        run("systemctl", "start", u)


def report_path(units, text):
    bad = [u for u in units if not (healthy(u[7:-8]) if u[7:-8] in APPS and u == unit(u[7:-8])
                                    else run("systemctl", "is-active", u, check=False).stdout.strip() == "active")]
    if bad:
        say(f"\nWARNING: not running properly: {', '.join(bad)}. {text}\nLog: journalctl -u {bad[0]} -n 50")
        return 1
    say(f"\nOK. {text}")
    if not units:
        say("No service was restarted. If one uses it, restart that one yourself.")
    return 0


def restore_path(args):
    path = args.app = os.path.normpath(args.app)
    if args.image or args.what not in (None, "data"):
        raise Stop("a file or folder has no version")
    preflight(path, False, args)
    snap = pick_snapshot(args.backup)
    check_path(path, snap)
    found = nodes(snap, path)
    if not found:
        raise Stop(f"{path} isn't in the backup of {snap['when']:%F %H:%M}. Which ones have it: server-restore list {path}")
    if not os.path.isdir(os.path.dirname(path)):
        raise Stop(f"{os.path.dirname(path)} doesn't exist. Restore that folder instead")
    for m in entries():
        if m["state"] != "done" and overlap([path], places(m)):
            raise Stop(f"an earlier restore of {m['app']} isn't finished. First run: server-restore revert {m['app']}")
    units, existed = units_for(path), os.path.lexists(path)
    say(f"\nRestore {path}:")
    say(f"  from      the backup of {snap['when']:%A %F %H:%M} ({describe(found[0])})")
    say("  now       " + ("what's there is set aside, not deleted" + (". Anything newer in the folder goes away" if found[0]["type"] == "dir" else "") if existed else "there's nothing there"))
    say(f"  restarts  {', '.join(units) or 'nothing'}")
    say(f"  undo      server-restore revert {path}")
    confirm(args)
    id_ = f"{datetime.datetime.now():%Y%m%d-%H%M%S}-{re.sub(r'[^A-Za-z0-9.-]+', '_', path.strip('/'))[-60:]}"
    while os.path.exists(os.path.join(ASIDE, id_)):
        id_ += "-2"
    d = os.path.join(ASIDE, id_)
    m = {"id": id_, "app": path, "parts": ["data"], "time": f"{datetime.datetime.now():%F %H:%M}", "why": f"restored from the backup of {snap['when']:%F}",
         "state": "preparing", "folders": [], "units": units}
    os.makedirs(d, mode=0o700)
    save(m)
    try:
        say("Fetching it from the backup ...")
        new = fetch_path(snap, path, f"{d}/incoming")
        if os.path.isdir(new) and not os.path.islink(new):
            make_excluded(path, new)
        critical()
        m["state"] = "applying"
        save(m)
        for u in units:
            run("systemctl", "stop", u)
        os.makedirs(f"{d}/copying")
        if os.path.lexists(path):
            run("cp", "-a", path, f"{d}/copying/")
        os.rename(f"{d}/copying", f"{d}/before")
        replace(new, path)
        start_units(units)
    except BaseException as e:
        critical()
        say("FAILED, putting everything back ...")
        try:
            if m["state"] == "applying":
                put_back_path(m)
                start_units(units)
            shutil.rmtree(d)
        except BaseException as e2:
            raise Stop(f"{e}\n\nPUTTING IT BACK ALSO FAILED: {e2}\nWhat was there is in {d}/before. Try: server-restore revert {path}")
        raise Stop(f"{e if str(e) else 'interrupted'}\n\n{path} is as it was before.")
    shutil.rmtree(f"{d}/incoming", ignore_errors=True)
    m["state"] = "done"
    save(m)
    return report_path(units, f"To undo: server-restore revert {path}")


def revert_path(m, args):
    path, d = m["app"], os.path.join(ASIDE, m["id"])
    if m["state"] == "done":
        newer_overlapping(m, True)
        if not os.path.isdir(f"{d}/before"):
            raise Stop("what was there before that restore isn't set aside any more")
        m["units"] = units_for(path)
    preflight(path, False, args)
    had = not os.path.isdir(f"{d}/before") or bool(os.listdir(f"{d}/before"))
    say(f"\nRevert {path} to how it was before {m['time']} ({m['why']}):")
    say("  " + ("what was set aside then comes back. What's there now is deleted, with every change since." if had
                else "there was nothing there then, so what's there now is deleted."))
    say(f"  restarts  {', '.join(m['units']) or 'nothing'}")
    confirm(args)
    critical()
    m["state"] = "reverting"
    save(m)
    try:
        for u in m["units"]:
            run("systemctl", "stop", u)
        put_back_path(m)
        start_units(m["units"])
    except (Stop, OSError) as e:
        raise Stop(f"{e}\n\nThe revert stopped halfway. What was set aside is still in {d}. Fix the problem and run it again: server-restore revert {path}")
    shutil.rmtree(d)
    return report_path(m["units"], f"{path} is as it was before {m['time']}.")


# --- commands

def cmd_restore(args):
    if not args.app:
        return interactive(args)
    if is_path(args.app):
        return restore_path(args)
    app = args.app
    preflight(app, False, args)
    now, snap, target, pin = running(app), None, None, None
    if args.image and args.what not in (None, "version"):
        raise Stop("--image is only for: restore <app> version")
    what = args.what or ("version" if args.image else None)
    if not what:
        if args.yes:
            raise Stop("say what to restore: data, version or both")
        what = ask_what(app)
    want_data = what != "version"
    if want_data and not in_backup(app):
        raise Stop(f"{app}'s data isn't in the backup. Only the version can be changed: restore {app} version")
    if args.image:
        if not re.fullmatch(r"[\w./:-]+@sha256:[0-9a-f]{64}", args.image):
            raise Stop("--image must be the exact image, name@sha256:..., see: server-restore list " + app)
        if exact(args.image, "") != exact(APPS[app]["image"], ""):
            raise Stop(f"--image is another image than {app}'s: {APPS[app]['image']}")
        target = {"image": args.image, "exact": args.image, "version": args.image.split("@")[1][:19]}
    else:
        snap = pick_snapshot(args.backup)
        if what != "data":
            target = version_in(snap, app)
            if not target:
                if what == "version":
                    raise Stop("that backup doesn't say which version ran. Use --image, see: server-restore list " + app)
                say("NOTE: that backup doesn't say which version ran, so the version isn't changed.")
    if target and now and target["exact"] == now["exact"]:
        say(f"NOTE: {app} ran the same version then as now. The backups from before an update: server-restore list {app}")
        target = None
        if not want_data:
            raise Stop(f"{app} already runs that version")
    if target:
        pin = target["exact"]
        preflight(app, True, args)
    say(f"\nRestore {app}:")
    if want_data:
        say(f"  data      from the backup of {snap['when']:%A %F %H:%M}. Anything saved in {app} since then goes away.")
        say(f"            The current data ({', '.join(f'{APPDATA}/{f}' for f in folders(app))}) is set aside, not deleted.")
    else:
        say("  data      stays as it is now (a copy is set aside)")
        if folders(app):
            say("            If the newer version has changed the data, the older one may not be able to read it. Then restore both.")
    if target:
        say(f"  version   {now['version'] if now else '?'} -> {target['version']}, and it stays there (no updates) until: server-restore unpin {app}")
    else:
        say(f"  version   stays: {now['version'] if now else '?'}")
    say(f"  undo      server-restore revert {app}")
    confirm(args)
    keep = snap if want_data else None
    why = f"restored the data of {snap['when']:%F}" if keep else "went back to an earlier version"
    m = change(app, keep, target, pin, why, args)
    return report(app, f"To undo: server-restore revert {app}")


def cmd_revert(args):
    """Undo the last restore of the app or path, or only the app's data or its version."""
    if is_path(args.app):
        args.app = os.path.normpath(args.app)
    left = [m for m in entries(args.app) if not args.what or m["state"] != "done" or args.what in m["parts"]]
    if not left:
        raise Stop("nothing to revert" + (f" for {args.app}" if args.app else "") + (f" ({args.what})" if args.what else ""))
    m = left[-1]
    app, d = m["app"], os.path.join(ASIDE, m["id"])
    if m["state"] == "preparing":  # interrupted before anything was touched, except perhaps the version file
        if not is_path(app) and pins().get(app) != m["pin_before"]:
            write_pin(app, m["pin_before"])
        shutil.rmtree(d)
        say(f"The restore of {app} at {m['time']} was interrupted before it changed anything. Cleaned up.")
        return 0
    if is_path(app):
        return revert_path(m, args)
    unfinished = m["state"] != "done"
    if m["state"] == "reverting":     # go on with what was asked for then
        parts, data = m["reverting"]["parts"], m["reverting"]["data"]
    elif unfinished:                  # a restore cut off halfway: everything as it was
        parts, data = m["parts"], True
    else:
        parts = [args.what] if args.what else m["parts"]
        data = "data" in parts or args.data_too
    data = data and bool(m["folders"])
    if not unfinished:
        newer_overlapping(m, data)
    version = "version" in parts
    rest = [p for p in m["parts"] if p not in parts]
    if data and not unfinished and not os.path.isdir(f"{d}/before"):
        raise Stop("the data from before that restore isn't there any more")
    preflight(app, version and not unfinished, args)
    now = running(app) or m["after"]
    say(f"\nRevert {app} to how it was before {m['time']} ({m['why']}):")
    if data:
        say(f"  data      the data set aside then comes back. What's there now is deleted, with everything saved since {m['time']}.")
    elif m["folders"]:
        say("  data      stays as it is now" + (f" (to also go back to the data from before {m['time']}: --data-too)" if "data" not in m["parts"] else ""))
    if version:
        say(f"  version   {now['version']} -> {m['before']['version']} ({m['pin_before'] or 'updates again as usual'})")
    else:
        say(f"  version   stays: {now['version']}")
    if rest == ["version"] and pins().get(app):
        say("  careful   that data is from the newer version. The older one, which stays, may not be able to read it.")
    if len([x for x in left if x['app'] == app]) > 1:
        say("  note      there's an older restore too. Run revert again to undo that one.")
    confirm(args)
    # Marked before the version file is touched, so an interrupted revert can be run again.
    state, m["state"] = m["state"], "reverting"
    m["reverting"] = {"parts": parts, "data": data}
    save(m)
    if version:
        say("Fetching the version from before and building the configuration ...")
        try:
            # The name (:latest) must mean the same image as then.
            ref = m["before"]["image"]
            have = image_info(ref)
            if not have or have["exact"] != m["before"]["exact"]:
                run("docker", "pull", "-q", m["before"]["exact"])
                if "@" not in ref:
                    run("docker", "tag", m["before"]["exact"], ref)
            set_version(app, m["pin_before"], "build")
        except BaseException:
            if state == "done":  # nothing is changed yet
                write_pin(app, m["pin_after"])
                m["state"] = "done"
                save(m)
            raise
    critical()
    try:
        say(f"Stopping {app} ...")
        run("systemctl", "stop", unit(app))
        if data:
            put_back(m)
        if version:
            say("Switching version ...")
            set_version(app, m["pin_before"], "switch")
        say(f"Starting {app} ...")
        run("systemctl", "start", unit(app))
    except Stop as e:
        raise Stop(f"{e}\n\nThe revert stopped halfway. Nothing is deleted. Fix the problem and run it again: server-restore revert {app}")
    if version:
        history(app, now, m["before"], "reverted a restore")
        commit(f"{app}: reverted the restore, version {m['before']['version']}")
    if healthy(app):
        if rest:  # the other half can still be reverted
            m["parts"], m["state"] = rest, "done"
            save(m)
            shutil.rmtree(f"{d}/discard", ignore_errors=True)
            say(f"\nOK: {app} is running, with the {' and '.join(parts)} from before {m['time']}. To undo the {rest[0]} too: server-restore revert {app} {rest[0]}")
            return 0
        shutil.rmtree(d)
        say(f"\nOK: {app} is running, " + (f"as it was before {m['time']}." if data or not m["folders"] else f"with the version from before {m['time']} and the data as it was now."))
        return 0
    say(f"\nWARNING: {app} has its data and version from before, but doesn't run properly: journalctl -u {unit(app)} -n 50\n"
        f"What was replaced or set aside is kept in {d}. Delete that folder when it isn't needed.")
    os.rename(f"{d}/restore.json", f"{d}/reverted.json")
    return 1


def cmd_unpin(args):
    """Let the app update again: the newest image of its normal name."""
    app = args.app
    preflight(app, True, args)
    if app not in pins():
        raise Stop(f"{app} isn't held at a version")
    normal = APPS[app]["image"]
    say(f"Fetching the newest {normal} ...")
    run("docker", "pull", "-q", normal)
    target = image_info(normal)
    now = running(app)
    say(f"\nLet {app} update again:\n  version   {now['version'] if now else '?'} -> {target['version']} ({normal})"
        f"\n  data      stays (a copy is set aside)\n  undo      server-restore revert {app}")
    confirm(args)
    change(app, None, target, None, "updates again", args)
    return report(app, f"To undo: server-restore revert {app}")


def cmd_files(args):
    """A copy of the app's folders, or of a file or folder, from a backup, next to the live ones. Changes nothing."""
    preflight(args.app, False, args)
    if is_path(args.app):
        path, s = os.path.normpath(args.app), pick_snapshot(args.backup)
        if not nodes(s, path):
            raise Stop(f"{path} isn't in the backup of {s['when']:%F %H:%M}. Which ones have it: server-restore list {path}")
        to = f"{FILES}/{os.path.basename(path).lstrip('.') or 'all'}-{s['when']:%F-%H%M}"
        if os.path.exists(to):
            raise Stop(f"{to} already exists")
        fetch_path(s, path, to)
        say(f"{path} of {s['when']:%F %H:%M} is in {to}. The one in use isn't changed. Delete the folder when you're done.")
        return 0
    if not in_backup(args.app):
        raise Stop(f"{args.app}'s data isn't in the backup")
    s = pick_snapshot(args.backup)
    to = f"{FILES}/{args.app}-{s['when']:%F-%H%M}"
    if os.path.exists(to):
        raise Stop(f"{to} already exists")
    run("restic-r2", "restore", f"{s['id']}:{APPDATA}", "--target", to, *[x for f in folders(args.app) for x in ("--include", "/" + f)])
    say(f"The data of {s['when']:%F %H:%M} is in {to}. {args.app} isn't changed. Delete the folder when you're done.")
    return 0


def list_path(path, args):
    rows = path_rows(path)
    say(f"{path} in the backups:")
    for s, line in rows:
        say(f"  {s['id'][:8]}  {line}")
    s = pick_snapshot(args.backup)
    inner = nodes(s, path)[1:]
    if inner:
        say(f"\nIn it, in the backup of {s['when']:%F %H:%M}:")
        for n in inner:
            say(f"  {n['path'] + ('/' if n['type'] == 'dir' else '')}  ({describe(n)})")
    return 0


def cmd_list(args):
    if is_path(args.app):
        return list_path(os.path.normpath(args.app), args)
    if args.app and args.app not in APPS:
        raise Stop(no_app(args.app))
    if not args.app:
        say("Backups (with an app's name, also the version it ran then):")
        all_ = snapshots()
        for s in all_:
            say(f"  {s['when']:%F %H:%M %a}  {s['id'][:8]}")
        if all_:
            say("\nIn the newest (list <path> looks inside):")
            for p in sorted(all_[0]["paths"]):
                say(f"  {p}")
    else:
        now = running(args.app)
        say(f"{args.app} runs now: {label(now)}" if now else f"{args.app} isn't running")
        rows = backups_of(args.app, now)
        say("\nBackups, and what it ran then:")
        for (s, _, _), line in zip(rows, backup_lines(rows)):
            say(f"  {s['id'][:8]}  {line}")
        for s, v, to in rows:
            if to and in_backup(args.app):
                say(f"\nTo go back to before the latest version change ({label(v)}):\n  server-restore restore {args.app} version --backup {s['id'][:8]}   (or: data, both)")
                break
        say("\nVersion changes:")
        text = open(HISTORY).read() if os.path.exists(HISTORY) else ""
        found = [b for b in re.split(r"(?m)^(?=\d{4}-)", text) if re.match(r"\S+ \S+  " + re.escape(args.app) + r" ", b)]
        say("".join("  " + line + "\n" for b in found for line in b.splitlines()).rstrip() or "  none written down")
    return 0


def cmd_status(args):
    held = pins()
    say("Held at a version (no updates):" if held else "No app is held at a version.")
    for app, image in sorted(held.items()):
        say(f"  {app}  {image}" + ("" if app in APPS else "  (no such app any more)"))
    left = entries()
    say("\nRestores that can be reverted:" if left else "No restores to revert.")
    for m in left:
        size = run("du", "-sh", os.path.join(ASIDE, m["id"])).split()[0]
        say(f"  {m['time']}  {m['app']}: {m['why']}  [{' + '.join(m['parts'])}]  ({size})" + ("" if m["state"] == "done" else f"  UNFINISHED: run server-restore revert {m['app']}"))
    return 0


def cmd_clean(args):
    """Delete what was set aside for an app or path. After this its restores can't be reverted."""
    if is_path(args.app):
        args.app = os.path.normpath(args.app)
    preflight(args.app, False, args)
    left = entries(args.app)
    if not left:
        raise Stop(f"nothing set aside for {args.app}")
    if any(m["state"] != "done" for m in left):
        raise Stop(f"a restore of {args.app} isn't finished. Run: server-restore revert {args.app}")
    say(f"Delete what was set aside for {args.app}? These can't be reverted after that:")
    for m in left:
        say(f"  {m['time']}  {m['why']}")
    confirm(args)
    for m in left:
        shutil.rmtree(os.path.join(ASIDE, m["id"]))
    say("Deleted.")
    return 0


def cmd_versions(args):
    """What every container runs, as JSON. The nightly backup saves it."""
    say(json.dumps({a: v for a in sorted(APPS) if (v := running(a))}, indent=2))
    return 0


def choose(title, options, default=None):
    say("\n" + title)
    for i, (text, _) in enumerate(options, 1):
        say(f"  {i}. {text}")
    while True:
        a = ask("Number" + (f" [{default}]" if default else "") + ": ") or str(default or "")
        if a.isdigit() and 1 <= int(a) <= len(options):
            return options[int(a) - 1][1]


def ask_what(app):
    if not in_backup(app):
        return "version"
    return choose("What?", [("only the version (the data stays): the app is broken since an update, but its data is fine", "version"),
                            ("only the data (the version stays): something was deleted or damaged in the app", "data"),
                            ("both: an update has also changed or damaged the data", "both")])


def interactive(args):
    args.app = choose("What to restore?", [(a + ("" if in_backup(a) else "  (only the version, no data in the backup)"), a) for a in sorted(APPS)]
                      + [("something else: a file or folder, by its path", None)])
    if not args.app:
        say("\nIn the backup:")
        for p in sorted(snapshots()[0]["paths"]):
            say(f"  {p}")
        args.app = os.path.normpath(ask("Path: "))
        if not is_path(args.app):
            raise Stop("give the whole path, from /")
        args.backup = choose("Which backup?", [(line, s["id"]) for s, line in path_rows(args.app)], 1)
        return restore_path(args)
    if entries(args.app):
        say(f"\n{args.app} was restored {entries(args.app)[-1]['time']}. To undo that instead: Ctrl-C, then server-restore revert {args.app}")
    now = running(args.app)
    rows = backups_of(args.app, now)
    say(f"\n{args.app} runs now: {label(now)}" if now else f"\n{args.app} isn't running")
    args.backup = choose("Which backup? (did an update break it? Then the one marked with the change)",
                         [(line, s["id"]) for (s, _, _), line in zip(rows, backup_lines(rows))], 1)
    return cmd_restore(args)


def main():
    p = argparse.ArgumentParser(prog="server-restore", description="Put an app back to an earlier backup and version, or a file or folder back to an earlier backup, and undo it. "
                                "Without a command: asks what to restore.")
    sub = p.add_subparsers(dest="cmd")

    def add(name, func, help_, app=None):
        c = sub.add_parser(name, help=help_, description=help_)
        c.set_defaults(func=func)
        if app:
            c.add_argument("app", nargs=None if app == "needed" else "?", help="an app's name" + ("" if name == "unpin" else ", or a path"))
        c.add_argument("--yes", action="store_true", help="don't ask")
        c.add_argument("--apply-all", action="store_true", help="with --yes: go on although the configuration has unapplied changes")
        return c

    r = add("restore", cmd_restore, "restore an app, or a file or folder by its path (without one: asks)", "optional")
    r.add_argument("what", nargs="?", choices=["data", "version", "both"], help="the rest stays as it is. Without it: asks")
    r.add_argument("--backup", default="latest", help="a date (2027-01-03), an id, or latest (default)")
    r.add_argument("--image", help="with version: this exact image (name@sha256:...) instead of the one from a backup")
    v = add("revert", cmd_revert, "undo the last restore of an app or path", "optional")
    v.add_argument("what", nargs="?", choices=["data", "version"], help="only undo this half. Without it: what the restore changed")
    v.add_argument("--data-too", action="store_true", help="after a version change: also go back to the data from before it")
    add("unpin", cmd_unpin, "let an app that's held at a version update again", "needed")
    add("status", cmd_status, "apps held at a version, and restores that can be reverted")
    li = add("list", cmd_list, "the backups, and an app's version changes or what they have at a path", "optional")
    li.add_argument("--backup", default="latest", help="with a folder's path: show what's in it in this backup")
    f = add("files", cmd_files, "copy an app's data, or a file or folder, from a backup to a separate folder", "needed")
    f.add_argument("--backup", default="latest", help="a date, an id, or latest (default)")
    add("clean", cmd_clean, "delete what was set aside for an app or path", "needed")
    add("versions", cmd_versions, "what every container runs, as JSON (for the backup)")
    args = p.parse_args(sys.argv[2:] or ["restore"])
    if not args.cmd:
        p.error("which command?")
    held = lock() if args.cmd in ("restore", "revert", "unpin", "clean") and (not CFG["root"] or os.geteuid() == 0) else None
    try:
        code = args.func(args)
    except (Stop, KeyboardInterrupt) as e:
        say(f"STOPPED: {e if str(e) else 'interrupted'}")
        code = 1
    del held
    sys.exit(code)


main()
