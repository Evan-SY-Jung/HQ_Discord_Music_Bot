"""Build, but never publish, a cumulative manifest from reviewed files at the current commit."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import release as rel

ROOT = HERE.parents[1]
INDEX = HERE / "stable.json"


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args])


def build(previous, tag, changed):
    rel.require(rel.version(tag) > rel.version(previous["version"]) and changed)
    sha = git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    index = dict(previous["files"])
    objects = {}
    for name in changed:
        rel.require(rel.path_ok(name))
        body = git("show", sha + ":" + name)
        rel.require(body == (ROOT / name).read_bytes())
        index[name] = {"commit": sha, "sha256": rel.digest(body)}
    for name, entry in index.items():
        objects[name] = git("show", entry["commit"] + ":" + name)
    raw = (json.dumps({"schema": 1, "version": tag, "files": index}, indent=2, sort_keys=True) + "\n").encode()
    rel.check_files(rel.parse(raw), objects)
    return raw


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("version")
    parser.add_argument("paths", nargs="+")
    options = parser.parse_args()
    current = INDEX.read_bytes()
    rel.require(current == git("show", "HEAD:" + rel.CHANNEL.split("/", 1)[1]))
    result = build(rel.parse(current), options.version, options.paths)
    INDEX.write_bytes(result)
    print("Review and commit deploy/v4/stable.json after testing the v4 runtime.")

