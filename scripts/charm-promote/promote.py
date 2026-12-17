#!/usr/bin/python3
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Promote charms between Charmhub channels so the target serves one commit everywhere.

Run by .github/workflows/charm-promote.yaml, from the caller's checkout:

1. Gate: on every platform the charms declare, the source serves one version (the commit's
   first 8 characters), equal to --commit when given, across all charms. With --staging, the
   source must serve nothing else, because ``charmcraft promote`` copies everything it serves.
2. If the target already serves a newer commit, stop without promoting.
3. ``charmcraft promote``, one request per charm, in --charm-paths order.
4. Verify that the target serves the version on every declared platform of every charm.
5. With --staging, close the source channel.

Promoting the same revisions again changes nothing, so a failed run can be re-run.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time

RISK = "(edge|beta|candidate|stable)"
SOURCE_CHANNEL = re.compile(rf"[^/]+/{RISK}(/[a-z0-9][a-z0-9-]*)?")
TARGET_CHANNEL = re.compile(rf"[^/]+/{RISK}")
BASE = re.compile(r"([a-z]+)@([0-9.]+):([a-z0-9]+)")
VERSION = re.compile(r"[0-9a-f]{8}")
VERIFY_ATTEMPTS = 5
VERIFY_DELAY = 10


class PromoteError(Exception):
    """A check failed; each argument is one line of the error report."""


def run(*args, check=True):
    """Run a command and return the completed process.

    Args:
        args: command and arguments.
        check: raise PromoteError when the command fails.

    Returns:
        The completed process, with text stdout and stderr.
    """
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    if check and result.returncode:
        raise PromoteError(f"{' '.join(args)} failed: {result.stderr.strip()}")
    return result


def show(base):
    """Format a (name, channel, architecture) base like a charmcraft platform."""
    return "{}@{}:{}".format(*base)


def declared_bases(data, path):
    """Return the (name, channel, architecture) bases a charmcraft.yaml declares.

    Shorthand platform keys are the base; named platforms give it in build-for.

    Args:
        data: the parsed charmcraft.yaml.
        path: the charm directory, for error messages.

    Returns:
        The set of declared bases.
    """
    bases = set()
    for key, value in (data.get("platforms") or {}).items():
        spec = ((value or {}).get("build-for") or [key])[0]
        match = BASE.fullmatch(spec)
        if not match:
            raise PromoteError(f"{path}/charmcraft.yaml: cannot read a base from platform {key!r}")
        bases.add(match.groups())
    return bases


def read_charm(path):
    """Return the name and declared bases of the charm in a directory."""
    data = json.loads(run("yq", "-o", "json", ".", f"{path}/charmcraft.yaml").stdout)
    return data["name"], declared_bases(data, path)


def served(name, channel):
    """Return {base: (version, revision)} for the open releases of a charm in a channel."""
    output = run("charmcraft", "status", name, "--format", "json").stdout
    tracks = json.loads(output) if output.strip() else []
    releases = {}
    # A charm without releases prints {}; a track without releases has a mapping with no base.
    for track in tracks if isinstance(tracks, list) else []:
        for mapping in track["mappings"]:
            base = mapping["base"]
            for release in mapping["releases"] if base else []:
                if release["channel"] == channel and release["status"] == "open":
                    key = (base["name"], base["channel"], base["architecture"])
                    releases[key] = (release["version"], release["revision"])
    return releases


def gate(charms, source, commit, staging):
    """Return the single version the source serves on every declared platform.

    Args:
        charms: list of (name, declared bases).
        source: source channel.
        commit: commit the source must serve, or "" to accept any single commit.
        staging: also refuse bases the charms don't declare.

    Returns:
        The version, a commit's first 8 characters.
    """
    errors, versions = [], set()
    for name, bases in charms:
        releases = served(name, source)
        errors += [
            f"{source} doesn't serve {name} on {show(b)}" for b in sorted(bases - releases.keys())
        ]
        if staging:
            errors += [
                f"{source} still serves {name} on undeclared {show(b)}; close the channel and re-run"
                for b in sorted(releases.keys() - bases)
            ]
        versions |= {releases[b][0] for b in bases & releases.keys()}
    expected = commit[:8]
    if expected and versions - {expected}:
        errors.append(f"{source} serves {sorted(versions)}, expected {expected} everywhere")
    elif len(versions) > 1:
        errors.append(
            f"{source} serves several versions {sorted(versions)}; promote only a consistent channel"
        )
    if errors or not versions:
        raise PromoteError(*(errors or [f"{source} serves none of the declared platforms"]))
    version = versions.pop()
    if not VERSION.fullmatch(version):
        raise PromoteError(
            f"{source} serves version {version!r}, not a commit built by charm-publish.yaml"
        )
    return version


def newer_served(charms, target, version, repository):
    """Return a notice if the target already serves a commit newer than version, else None.

    A served version that isn't a commit predates charm-publish.yaml and counts as older.
    """
    for name, bases in charms:
        releases = served(name, target)
        for other in sorted({releases[b][0] for b in bases & releases.keys()} - {version}):
            if not VERSION.fullmatch(other):
                print(
                    f"{target} serves {name} version {other!r}, not a commit; treating it as older"
                )
                continue
            compare = run(
                "gh",
                "api",
                f"repos/{repository}/compare/{other}...{version}",
                "--jq",
                ".status",
                check=False,
            )
            status = compare.stdout.strip()
            if status == "behind":
                return f"{target} already serves {other} for {name}, newer than {version}; not promoting."
            if status not in ("ahead", "identical"):
                reason = status or compare.stderr.strip()
                raise PromoteError(
                    f"Cannot order {name} {other} in {target} against {version}: {reason}"
                )
    return None


def verify(charms, target, version):
    """Check that the target serves version on every declared platform; retry while it doesn't."""
    for attempt in range(VERIFY_ATTEMPTS):
        mismatches = []
        for name, bases in charms:
            releases = served(name, target)
            mismatches += [
                f"{target} serves {name} {releases.get(b, ('nothing',))[0]} on {show(b)}, expected {version}"
                for b in sorted(bases)
                if releases.get(b, (None,))[0] != version
            ]
        if not mismatches:
            return
        if attempt < VERIFY_ATTEMPTS - 1:
            time.sleep(VERIFY_DELAY)
    raise PromoteError(*mismatches)


def write_summary(charms, target, version):
    """Append the released revisions to the job summary, when running in GitHub Actions."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a") as summary:
        summary.write(
            f"{target} serves {version}:\n\n| Charm | Platform | Revision |\n|---|---|---|\n"
        )
        for name, bases in charms:
            releases = served(name, target)
            summary.writelines(
                f"| {name} | {show(b)} | {releases[b][1]} |\n" for b in sorted(bases)
            )


def promote(args):
    """Gate, promote, verify and close; see the module docstring."""
    if not SOURCE_CHANNEL.fullmatch(args.from_channel):
        raise PromoteError(
            f"--from-channel must be <track>/<risk>[/<branch>], got {args.from_channel!r}"
        )
    if not TARGET_CHANNEL.fullmatch(args.to_channel):
        raise PromoteError(f"--to-channel must be <track>/<risk>, got {args.to_channel!r}")
    charms = [read_charm(path) for path in json.loads(args.charm_paths)]
    staging = args.staging == "true"
    version = gate(charms, args.from_channel, args.commit, staging)
    notice = newer_served(charms, args.to_channel, version, args.repository)
    if notice:
        print(f"::notice::{notice}")
    else:
        for name, _ in charms:
            run(
                "charmcraft",
                "promote",
                "--name",
                name,
                "--from-channel",
                args.from_channel,
                "--to-channel",
                args.to_channel,
                "--yes",
            )
            print(f"Promoted {name} from {args.from_channel} to {args.to_channel}")
        verify(charms, args.to_channel, version)
        write_summary(charms, args.to_channel, version)
    # Close staging so it never holds a stale base, also when a newer commit is already served.
    if staging:
        for name, _ in charms:
            run("charmcraft", "close", name, args.from_channel)


def main(argv=None):
    """Parse arguments, promote, and report errors as GitHub annotations."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--charm-paths", required=True, help="JSON array of charm directories, in promotion order"
    )
    parser.add_argument("--from-channel", required=True, help="<track>/<risk>[/<branch>]")
    parser.add_argument("--to-channel", required=True, help="<track>/<risk>")
    parser.add_argument(
        "--commit",
        default="",
        help="commit the source must serve; empty accepts any single commit",
    )
    parser.add_argument(
        "--staging",
        choices=("true", "false"),
        default="false",
        help="the source is a staging branch: exact platforms, closed afterwards",
    )
    parser.add_argument(
        "--repository",
        default=os.environ.get("GITHUB_REPOSITORY", ""),
        help="owner/repo for commit comparisons",
    )
    try:
        promote(parser.parse_args(argv))
    except PromoteError as error:
        for line in error.args:
            print(f"::error::{line}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
