"""V4 release format shared by the publisher and the unprivileged reader."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import shutil
import ssl
import urllib.request

ORIGIN = "https://raw.githubusercontent.com/Evan-SY-Jung/HQ_Discord_Music_Bot/"
CHANNEL = "main/deploy/v4/stable.json"
SEED = "4.0.0"
STATUS = "hqbot/update_status.py"
MAX_FILE = 2 * 1024 * 1024
MAX_TOTAL = 8 * 1024 * 1024
LIMIT = 32768
# No host scripts, SQL migrations, package installer, environment, entrypoint or service units.
PYTHON = re.compile(r"hqbot/(?:(?:cogs|sources|web)/)?[a-z][a-z0-9_]{0,55}\.py")
STATIC = re.compile(r"hqbot/web/static/(?:[a-zA-Z0-9_-]+/){0,4}[a-zA-Z0-9_.-]+\.(?:css|js|svg|html|ico|webp|png|woff2)")
EXCLUDED = {"config.py", "store.py", "chrome_worker.py", "hq_health.py", "chrome_audio.py",
            "session_check.py", "doctor.py", "cookies.py", "audio_status.py", "discord_oauth.py"}


class Invalid(ValueError):
    pass


def require(test):
    if not test:
        raise Invalid("bad_release")


def version(tag):
    require(type(tag) is str and re.fullmatch(r"4\.(0|[1-9][0-9]{0,4})\.(0|[1-9][0-9]{0,4})", tag))
    return tuple(map(int, tag.split(".")))


def path_ok(key):
    return (type(key) is str and len(key) <= 160 and ".." not in key
            and not Path(key).name.startswith(".") and Path(key).name not in EXCLUDED
            and bool(PYTHON.fullmatch(key) or STATIC.fullmatch(key)))


def digest(b):
    return hashlib.sha256(b).hexdigest()


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def parse(raw):
    require(len(raw) <= LIMIT)
    spec = json.loads(raw.decode("utf8"), object_pairs_hook=unique)
    require(type(spec) is dict and set(spec) == {"schema", "version", "files"})
    require(type(spec["schema"]) is int and spec["schema"] == 1)
    version(spec["version"])
    files = spec["files"]
    require(type(files) is dict and STATUS in files and 1 <= len(files) <= 64)
    for key, entry in files.items():
        require(path_ok(key) and type(entry) is dict and set(entry) == {"commit", "sha256"})
        for field, length in (("commit", 40), ("sha256", 64)):
            val = entry[field]
            require(type(val) is str and re.fullmatch("[0-9a-f]{%d}" % length, val))
    return spec


def check_files(spec, bodies):
    require(set(spec["files"]) == set(bodies) and sum(map(len, bodies.values())) <= MAX_TOTAL)
    for key, body in bodies.items():
        require(0 < len(body) <= MAX_FILE and digest(body) == spec["files"][key]["sha256"])
        if key.endswith(".py"):
            compile(body.decode("utf8"), key, "exec")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise Invalid("redirect")


def read_remote(relative, limit):
    # Direct public HTTPS only. The bot's configured media proxy and credentials stay out.
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), NoRedirect(),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    req = urllib.request.Request(ORIGIN + relative, headers={"User-Agent": "HQ-Music-Release/1"})
    with opener.open(req, timeout=12) as stream:
        require(stream.status == 200 and stream.geturl() == req.full_url)
        body = stream.read(limit + 1)
        require(0 < len(body) <= limit)
        return body


def fetch_files(spec, known, read=read_remote):
    bodies = {}
    space = MAX_TOTAL
    for key, entry in spec["files"].items():
        cached = known.get(key)
        if cached is not None and digest(cached) == entry["sha256"]:
            body = cached
        else:
            body = read(entry["commit"] + "/" + key, min(MAX_FILE, space))
        require(digest(body) == entry["sha256"] and len(body) <= space)
        space -= len(body)
        bodies[key] = body
    check_files(spec, bodies)
    return bodies


def materialize(base: Path, target: Path, spec, bodies):
    """Build a fresh application tree. Never copy data, .env or site-packages."""
    check_files(spec, bodies)
    def ignore(parent, names):
        return {name for name in names if name.startswith(".") or name == "__pycache__"
                or name.endswith(".pyc") or (Path(parent) / name).is_symlink()}
    shutil.copytree(base / "hqbot", target / "hqbot", ignore=ignore)
    for name, payload in bodies.items():
        path = target / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(payload)

