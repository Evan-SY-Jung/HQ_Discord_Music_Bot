"""HQ 4.0 bot-process supervisor. Runs as UID 1000 inside the existing container."""
from __future__ import annotations

import contextlib
import os
from pathlib import Path
from queue import SimpleQueue
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import release as rel

APP = Path("/app")
DB = APP / "data" / "hq-updates.sqlite3"
POLL = 300
HEALTHY_SECONDS = 12
START_TIMEOUT = 100
CHILD = [sys.executable, "-I", "-B", str(HERE / "child.py")]
SAFE_ENV = {"PATH": "/opt/venv/bin:/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
            "YOUTUBE_CHROME_AUDIO": "true", "YOUTUBE_SESSION_GUARD": "true", "YTMUSIC_PREMIUM": "true",
            "YOUTUBE_RECOVERY_SECONDS": "2100", "YOUTUBE_ROUTE_ORDER": "direct", "HQ_PLAYLIST_VERSION": "4.0",
            "DISCORD_TOKEN": "offline"}


def emit(label):
    print("HQ_AUTO " + label, flush=True)


def seed():
    raw = (HERE / "stable.json").read_bytes()
    spec = rel.parse(raw)
    rel.require(spec["version"] == rel.SEED)
    files = {rel.STATUS: (HERE / "update_status.py").read_bytes()}
    rel.check_files(spec, files)
    return raw, files


class Journal:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=4)
        self.db.executescript("""
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS state(k TEXT PRIMARY KEY, v TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS manifests(v TEXT PRIMARY KEY, body BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS files(v TEXT,k TEXT,body BLOB NOT NULL,PRIMARY KEY(v,k));
            CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY AUTOINCREMENT,at INTEGER,
                kind TEXT,old TEXT,new TEXT,reason TEXT,routed INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS deliveries(note INTEGER,g INTEGER,c INTEGER,sent INTEGER DEFAULT 0,
                PRIMARY KEY(note,g,c));
        """)

    def read(self):
        return dict(self.db.execute("SELECT k,v FROM state"))

    def put(self, **kwargs):
        self.db.executemany("INSERT OR REPLACE INTO state VALUES(?,?)",
                            [(key, str(val)) for key, val in kwargs.items()])

    def set(self, **kwargs):
        with self.db:
            self.put(**kwargs)

    def note(self, kind, old, new, reason=""):
        rel.version(old)
        rel.version(new)
        self.db.execute("INSERT INTO notes(at,kind,old,new,reason) VALUES(?,?,?,?,?)",
                        (int(time.time()), kind, old, new, reason))
        self.db.execute("DELETE FROM notes WHERE id <= (SELECT MAX(id) FROM notes)-200")
        self.db.execute("DELETE FROM deliveries WHERE note NOT IN (SELECT id FROM notes)")
        emit(f"event={kind} old={old} new={new} reason={reason or 'none'}")

    def cache(self, raw, files):
        spec = rel.parse(raw)
        rel.check_files(spec, files)
        tag = spec["version"]
        self.db.execute("INSERT OR REPLACE INTO manifests VALUES (?,?)", (tag, raw))
        self.db.execute("DELETE FROM files WHERE v=?", (tag,))
        self.db.executemany("INSERT INTO files VALUES(?,?,?)", [(tag, k, b) for k, b in files.items()])
        keep = self.read()
        for table in ("files", "manifests"):
            self.db.execute("DELETE FROM " + table + " WHERE v NOT IN (?,?,?)",
                            (tag, keep["active"], keep["previous"]))

    def load(self, tag):
        if tag == rel.SEED:
            raw, files = seed()
        else:
            item = self.db.execute("SELECT body FROM manifests WHERE v=?", (tag,)).fetchone()
            rel.require(item is not None)
            raw = item[0]
            files = dict(self.db.execute("SELECT k, body FROM files WHERE v=?", (tag,)))
        spec = rel.parse(raw)
        rel.require(tag == spec["version"])
        rel.check_files(spec, files)
        return spec, files

    def boot(self):
        s = self.read()
        with self.db:
            if not s:
                self.put(active=rel.SEED, previous="", paused=0, blocked="", installed=0,
                         highest=rel.SEED, checked="", manual="", trial="", poll=0)
            elif s.get("trial"):
                if not s["manual"]:
                    self.put(blocked=s["trial"])
                self.note("interrupted", s["trial"], s["active"], "restart")
                self.put(trial="", manual="")
            self.put(phase="boot", pending="")
        tag = self.read()["active"]
        try:
            self.load(tag)
        except (ValueError, TypeError, SyntaxError, RecursionError):
            self.load(rel.SEED)
            with self.db:
                self.note("restored", tag, rel.SEED, "cache")
                self.put(active=rel.SEED, previous="", paused=1, manual="", blocked=tag)
        return self.read()["active"]

    def reject(self, tag, why):
        current = self.read()["active"]
        with self.db:
            self.put(phase="blocked", blocked=tag, pending="", manual="", trial="",
                     highest=max(tag, self.read()["highest"], key=rel.version))
            self.note("blocked", current, tag, why)

    def failed(self, tag, why):
        s = self.read()
        with self.db:
            self.put(phase="blocked", pending="", trial="", manual="")
            if not s["manual"]:
                self.put(blocked=tag)
            self.note("restored", tag, s["active"], why)

    def promote(self, tag):
        s = self.read()
        rel.require(tag == s["trial"] and s["active"] != tag)
        with self.db:
            self.put(active=tag, previous=s["active"], pending="", trial="", manual="",
                     phase="paused" if s["paused"] == "1" else "current")
            self.note("manual" if s["manual"] else "updated", s["active"], tag)
            for table in ("files", "manifests"):
                self.db.execute("DELETE FROM " + table + " WHERE v NOT IN (?,?)", (tag, s["active"]))

    def control(self, action):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            s = self.read()
            rel.require(s.get("active"))
            if action == "pause":
                self.put(paused=1)
                if not s.get("trial"):
                    self.put(manual="")
            elif action == "resume":
                rel.require(not s.get("manual"))
                self.put(paused=0, poll=1)
            elif action == "poll":
                rel.require(s["paused"] == "0")
                self.put(poll=1)
            elif action == "previous":
                rel.require(s.get("previous") and not s.get("trial") and not s.get("manual"))
                self.load(s["previous"])
                self.put(paused=1, manual=s["previous"])


def get_candidate(s, current, known, read=rel.read_remote):
    raw = read(rel.CHANNEL, rel.LIMIT)
    spec = rel.parse(raw)
    tag = spec["version"]
    if tag == s["active"]:
        rel.require(spec == current)
        return "current", None
    if tag == s["blocked"] or rel.version(tag) <= rel.version(s["highest"]):
        return "blocked", None
    # Every version is a cumulative set of reviewed replacements for the 4.0 base.
    rel.require(set(current["files"]) <= set(spec["files"]))
    return "candidate", (raw, rel.fetch_files(spec, known, read))


def stage(work, spec, files, *, base=APP):
    rel.materialize(base, work, spec, files)
    result = subprocess.run(CHILD + ["probe", str(work), spec["version"]],
                            env={**SAFE_ENV, "DATA_DIR": str(work / "probe-data")}, cwd=work,
                            timeout=30, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL)
    return result.returncode == 0 and b"OFFLINE PASS version=4.0" in result.stdout


class Job:
    def __init__(self, db, tag):
        self.tag = tag
        self.tmp = tempfile.TemporaryDirectory(prefix="hq-slot-")
        self.path = Path(self.tmp.name)
        self.proc = None
        try:
            spec, files = db.load(tag)
            rel.materialize(APP, self.path, spec, files)
        except BaseException:
            self.tmp.cleanup()
            raise

    def start(self, enabled):
        if enabled:
            self.enable()
        self.proc = subprocess.Popen(CHILD + ["serve", str(self.path), self.tag, str(self.path), str(DB)],
                                     cwd=APP, stdin=subprocess.DEVNULL)
        emit("starting=" + self.tag)

    def enable(self):
        (self.path / "enabled").touch()

    def signal(self, want):
        path = self.path / "switch"
        if want and not path.exists():
            path.touch()
        if not want:
            path.unlink(missing_ok=True)

    def ready(self):
        try:
            return self.proc.poll() is None and -2 <= time.time() - (self.path / "ready").stat().st_mtime < 4
        except FileNotFoundError:
            return False

    def close(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(7)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.tmp.cleanup()


def await_health(job, stopping, timeout=START_TIMEOUT):
    deadline = time.monotonic() + timeout
    since = None
    while not stopping() and time.monotonic() < deadline:
        if job.proc.poll() is not None:
            return "exit"
        if job.ready():
            if since is None:
                since = time.monotonic()
            if time.monotonic() - since >= HEALTHY_SECONDS:
                return ""
        else:
            since = None
        time.sleep(0.5)
    return "timeout"


READY = Path("/tmp/hq-v4-launched")


class Watcher:
    def __init__(self, db):
        self.db = db
        self.job = None
        self.next_job = None
        self.stopping = False
        self.inbox = None
        self.next_poll = 0
        self.launched = False

    def stop(self, *_):
        self.stopping = True
        if self.job and self.job.proc and self.job.proc.poll() is None:
            self.job.proc.terminate()

    def announce(self):
        if not self.job.ready():
            READY.unlink(missing_ok=True)
            return
        if not self.launched:
            with self.db.db:
                if self.db.read()["installed"] == "0":
                    self.db.note("installed", self.job.tag, self.job.tag)
                    self.db.put(installed=1)
            emit("ready=" + self.job.tag)
            self.launched = True
        READY.touch()

    def change(self):
        s = self.db.read()
        manual = s["manual"]
        want = self.next_job.tag
        old = self.job.tag
        self.job.close()
        self.launched = False
        READY.unlink(missing_ok=True)
        if (manual and manual != want) or (not manual and s["paused"] == "1"):
            self.next_job.close()
            self.next_job = None
            self.db.set(pending="")
            self.job = Job(self.db, old)
            self.job.start(True)
            return
        self.db.set(trial=want, phase="trial",
                    highest=max(want, s["highest"], key=rel.version))
        self.job, self.next_job = self.next_job, None
        try:
            self.job.start(False)
            why = await_health(self.job, lambda: self.stopping)
        except (OSError, subprocess.SubprocessError):
            why = "exit"
        if self.stopping:
            return
        if why:
            self.job.close()
            self.db.failed(want, why)
            self.job = Job(self.db, old)
            self.job.start(True)
        else:
            self.db.promote(want)
            self.job.enable()
        self.next_poll = time.monotonic() + POLL

    def fetch(self, s):
        spec, known = self.db.load(s["active"])
        box = self.inbox = SimpleQueue()
        self.fetch_started = time.monotonic()
        self.db.set(phase="checking", poll=0)
        def worker():
            try:
                box.put(get_candidate(s, spec, known))
            except (ValueError, TypeError, SyntaxError, RecursionError):
                box.put(("invalid", None))
            except Exception:
                box.put(("offline", None))
        threading.Thread(target=worker, daemon=True).start()

    def prepare(self, raw=None, files=None, manual=""):
        if manual:
            spec, files = self.db.load(manual)
        else:
            spec = rel.parse(raw)
        tag = spec["version"]
        try:
            with tempfile.TemporaryDirectory(prefix="hq-probe-") as tmp:
                if not stage(Path(tmp), spec, files):
                    self.db.reject(tag, "preflight")
                    return
            if not manual:
                with self.db.db:
                    self.db.cache(raw, files)
            self.next_job = Job(self.db, tag)
            self.next_poll = time.monotonic() + POLL
            self.db.set(phase="restore" if manual else "waiting", pending=tag)
            emit("pending=" + tag + " wait=idle")
        except (OSError, subprocess.SubprocessError, ValueError, SyntaxError):
            self.db.reject(tag, "preflight")

    def tick(self):
        s = self.db.read()
        if self.next_job:
            cancelled = (s["paused"] == "1" and not s["manual"]) or (
                s["manual"] and self.next_job.tag != s["manual"])
            # A release can be withdrawn or superseded during a long playlist.
            if not s["manual"] and (time.monotonic() >= self.next_poll or s["poll"] == "1"):
                cancelled = True
            if not cancelled:
                self.job.signal(True)
                return
            self.job.signal(False)
            self.next_job.close()
            self.next_job = None
            self.db.set(pending="")
        if s["manual"]:
            self.inbox = None
            self.prepare(manual=s["manual"])
        elif s["paused"] == "1":
            self.inbox = None
            if s["phase"] != "paused":
                self.db.set(phase="paused")
        elif self.inbox is not None:
            if self.inbox.empty():
                if time.monotonic() - self.fetch_started > 150:
                    self.inbox = None
                    self.next_poll = time.monotonic() + POLL
                    self.db.set(phase="offline")
                return
            phase, pair = self.inbox.get()
            self.inbox = None
            self.next_poll = time.monotonic() + POLL
            if phase in ("candidate", "current", "blocked"):
                self.db.set(checked=int(time.time()))
            if pair:
                self.prepare(*pair)
            else:
                self.db.set(phase=phase)
                emit("check=" + phase + " active=" + s["active"])
        elif s["poll"] == "1" or time.monotonic() >= self.next_poll:
            self.fetch(s)

    def run(self):
        READY.unlink(missing_ok=True)
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        tag = self.db.boot()
        self.job = Job(self.db, tag)
        try:
            initial = self.db.read()["installed"] != "1"
            self.job.start(not initial)
            if initial:
                why = await_health(self.job, lambda: self.stopping)
                if why:
                    emit("initial=" + why)
                    return 1
                self.job.enable()
            while not self.stopping:
                rc = self.job.proc.poll()
                if rc is not None:
                    if rc == 0 and self.next_job and (self.job.path / "drained").exists():
                        self.change()
                        continue
                    # Never interpret an unrequested stop as permission to update.
                    return 1
                self.announce()
                if self.launched:
                    try:
                        self.tick()
                    except (sqlite3.Error, OSError, ValueError, TypeError, RecursionError):
                        emit("check=local_error")
                        self.job.signal(False)
                        self.next_poll = time.monotonic() + POLL
                        self.inbox = None
                        time.sleep(3)
                time.sleep(1)
        finally:
            READY.unlink(missing_ok=True)
            for job in (self.job, self.next_job):
                if job:
                    job.close()
        return 0


def main(action):
    os.umask(0o077)
    rel.require(os.getuid() == 1000)
    if action == "probe":
        raw, bodies = seed()
        with tempfile.TemporaryDirectory(prefix="hq-check-") as tmp:
            rel.require(stage(Path(tmp), rel.parse(raw), bodies))
        print("AUTO_PROBE_OK")
        return 0
    if action == "health":
        rel.require(-2 <= time.time() - READY.stat().st_mtime < 6)
        print("AUTO_READY")
        return 0
    if action != "watch":
        rel.require(DB.is_file() and not DB.is_symlink())
    rel.require(not DB.is_symlink())
    journal = Journal(DB)
    if action == "watch":
        journal.db.execute("PRAGMA optimize")
        return Watcher(journal).run()
    if action != "status":
        journal.control(action)
    s = journal.read()
    rel.version(s["active"])
    for key in ("previous", "pending", "blocked"):
        if s[key]:
            rel.version(s[key])
    rel.require(s["phase"] in ("paused", "trial", "boot", "waiting", "restore", "offline", "current",
                               "checking", "invalid", "blocked"))
    rel.require(s["paused"] in ("0", "1"))
    ready = READY.is_file() and -2 <= time.time() - READY.stat().st_mtime < 6
    print("AUTO mode={} active={} phase={} ready={} pending={} previous={} blocked={}".format(
        "off" if s["paused"] == "1" else "on", s["active"], s["phase"],
        "yes" if ready else "no", s["pending"] or "-", s["previous"] or "-", s["blocked"] or "-"))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1]))
    except Exception as exc:
        sys.exit("HQ_AUTO error=" + type(exc).__name__)

