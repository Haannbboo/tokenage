#!/usr/bin/env python3
"""Keep the newest 20 client release tags by numeric version (dry run by default).

Scan client/VERSION from the commit that added the release workflow through
--ref, inclusive. Count existing client-vX.Y.Z tags too. Repair missing tags
only within the retained versions, then prune older client tags. Never move
tags or manage server tags. Use --apply locally and add --push in CI.
"""

import argparse
import os
import re
import subprocess
import sys

KEEP_CLIENT_TAGS = 20
CLIENT_TAG = re.compile(r"client-v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
GIT_ENV = {
    key: value for key, value in os.environ.items() if not key.startswith("GIT_")
}


def git(*args):
    return subprocess.check_output(["git", *args], text=True, env=GIT_ENV).strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref", default="origin/main")
    parser.add_argument(
        "--apply", action="store_true", help="create and prune local tags"
    )
    parser.add_argument(
        "--push", action="store_true", help="push tag changes (requires --apply)"
    )
    args = parser.parse_args()
    if args.push and not args.apply:
        parser.error("--push requires --apply")
    starts = git(
        "log",
        "--first-parent",
        "--reverse",
        "--diff-filter=A",
        "--format=%H",
        args.ref,
        "--",
        ".github/workflows/release-tags.yml",
    ).splitlines()
    if not starts:
        return  # Release tagging was not enabled yet at this ref.
    start = starts[0]
    commits = [
        start,
        *git(
            "log",
            "--first-parent",
            "--reverse",
            "--format=%H",
            f"{start}..{args.ref}",
            "--",
            "client/VERSION",
        ).splitlines(),
    ]
    releases = {}
    for commit in commits:
        try:
            version = git("show", f"{commit}:client/VERSION")
        except subprocess.CalledProcessError:
            continue  # The file may not exist yet, or was deleted.
        tag = f"client-v{version}"
        if not CLIENT_TAG.fullmatch(tag):
            # Fail on the newest value so a bad release is noticed; skip older
            # ones, since every run rescans history and would stay blocked.
            if commit == commits[-1]:
                raise ValueError(f"invalid client/VERSION at {commit}")
            print(f"Skip invalid client/VERSION at {commit}", file=sys.stderr)
            continue
        releases.setdefault(tag, commit)

    existing = {
        tag
        for tag in git("tag", "--list", "client-v*").splitlines()
        if CLIENT_TAG.fullmatch(tag)
    }

    def version_key(tag):
        return tuple(map(int, CLIENT_TAG.fullmatch(tag).groups())), tag

    newest = sorted(existing | releases.keys(), key=version_key, reverse=True)
    for tag in newest[:KEEP_CLIENT_TAGS]:
        if tag in existing:
            continue
        commit = releases[tag]
        print(f"{'Tag' if args.apply else 'Would tag'} {commit} {tag}", flush=True)
        if args.apply:
            git("tag", tag, commit)
            if args.push:
                git("push", "origin", f"refs/tags/{tag}")

    for tag in newest[KEEP_CLIENT_TAGS:]:
        if tag not in existing:
            continue
        print(f"{'Delete' if args.apply else 'Would delete'} {tag}", flush=True)
        if args.apply:
            if args.push:
                git("push", "origin", f":refs/tags/{tag}")
            git("tag", "-d", tag)


if __name__ == "__main__":
    main()
