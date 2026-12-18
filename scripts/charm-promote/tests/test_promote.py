# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Scenarios for promote.py against Charmhub channel maps captured on 2026-12-17.

channel-map-<charm>.jsonl holds the public channel map of k8s and k8s-worker. On that day:
latest/edge served 18a3c6bf on 24.04/26.04 and revision numbers on 20.04/22.04, and
latest/beta mixed 490edda1 with 2034/2035. status-k8s.json is the real output of
`charmcraft status k8s --format json` (charmcraft 4.5.1) from the same day.
"""

import copy
import importlib
import json
import pathlib
import subprocess

import pytest

promote = importlib.import_module("scripts.charm-promote.promote")

FIXTURES = pathlib.Path(__file__).parent
SHA = "0123456789abcdef0123456789abcdef01234567"
S8 = SHA[:8]
REPO = "canonical/k8s-operator"
MAIN = ["ubuntu@24.04:amd64", "ubuntu@24.04:arm64", "ubuntu@26.04:amd64", "ubuntu@26.04:arm64"]
RELEASE_132 = [f"ubuntu@{c}:{a}" for c in ("22.04", "24.04", "26.04") for a in ("amd64", "arm64")]
CHARMCRAFT = {
    "main/k8s": {"name": "k8s", "platforms": {p: None for p in MAIN}},
    "main/worker": {"name": "k8s-worker", "platforms": {p: None for p in MAIN}},
    # release-1.32 and release-1.33 name their platforms and give the base in build-for.
    "1.32/k8s": {
        "name": "k8s",
        "platforms": {
            p.replace("@", "-").replace(":", "-"): {"build-on": [p], "build-for": [p]}
            for p in RELEASE_132
        },
    },
    "1.32/worker": {
        "name": "k8s-worker",
        "platforms": {
            p.replace("@", "-").replace(":", "-"): {"build-on": [p], "build-for": [p]}
            for p in RELEASE_132
        },
    },
}


def channel_maps():
    charms = {}
    for name in ("k8s", "k8s-worker"):
        for line in (FIXTURES / f"channel-map-{name}.jsonl").read_text().splitlines():
            entry = json.loads(line)
            channels = charms.setdefault(name, {})
            channels.setdefault(entry["channel"], {})[entry["base"]] = [
                entry["version"],
                entry["revision"],
            ]
    return charms


class FakeTools:
    """Stands in for yq, charmcraft and gh, backed by a channel map that promote/close change."""

    def __init__(self, charms, compare=None, fail_promote=None, hidden_reads=0):
        self.charms = charms
        self.compare = compare or {}
        self.fail_promote = fail_promote
        self.hidden_reads = hidden_reads
        self.before = None
        self.calls = []

    def __call__(self, *args, check=True):
        self.calls.append(args)
        code, out, err = getattr(self, args[0].replace("-", "_"))(*args[1:])
        if check and code:
            raise promote.PromoteError(f"{' '.join(args)} failed: {err}")
        return subprocess.CompletedProcess(args, code, out, err)

    def yq(self, _format, _json, _query, path):
        return 0, json.dumps(CHARMCRAFT[path.rsplit("/charmcraft.yaml", 1)[0]]), ""

    def gh(self, _api, endpoint, _jq, _query):
        pair = endpoint.split("/compare/")[1]
        if pair not in self.compare:
            return 1, "", "gh: Not Found (HTTP 404)"
        return 0, self.compare[pair] + "\n", ""

    def charmcraft(self, command, *args):
        return getattr(self, f"charmcraft_{command}")(*args)

    def charmcraft_status(self, name, _format, _json):
        charm = self.charms.get(name, {})
        if self.before is not None and self.hidden_reads:
            # Charmhub hasn't shown the last promote yet.
            self.hidden_reads -= 1
            charm = self.before.get(name, {})
        if not charm:
            return 0, "{}\n", ""
        tracks = {}
        for channel, bases in charm.items():
            tracks.setdefault(channel.split("/")[0], {})[channel] = bases
        output = []
        for track, channels in tracks.items():
            mappings = []
            for base in sorted({b for bases in channels.values() for b in bases}):
                name_, rest = base.split("@")
                series, arch = rest.split(":")
                releases = []
                for risk in ("stable", "candidate", "beta", "edge"):
                    release = channels.get(f"{track}/{risk}", {}).get(base)
                    releases.append(
                        {
                            "status": "open" if release else "closed",
                            "channel": f"{track}/{risk}",
                            "version": release[0] if release else None,
                            "revision": release[1] if release else None,
                            "resources": [],
                            "expires_at": None,
                        }
                    )
                for channel, bases in channels.items():
                    if channel.count("/") == 2 and base in bases:
                        releases.append(
                            {
                                "status": "open",
                                "channel": channel,
                                "version": bases[base][0],
                                "revision": bases[base][1],
                                "resources": [],
                                "expires_at": "2027-01-16",
                            }
                        )
                mappings.append(
                    {
                        "base": {"name": name_, "channel": series, "architecture": arch},
                        "releases": releases,
                    }
                )
            output.append({"track": track, "mappings": mappings})
        output.append({"track": "9.99", "mappings": [{"base": None, "releases": []}]})
        return 0, json.dumps(output), ""

    def charmcraft_promote(self, _name_flag, name, _from, source, _to, target, yes):
        assert yes == "--yes"
        if name == self.fail_promote:
            return 1, "", "Store error"
        if self.hidden_reads:
            self.before = copy.deepcopy(self.charms)
        self.charms[name].setdefault(target, {}).update(
            copy.deepcopy(self.charms[name].get(source, {}))
        )
        return 0, "", ""

    def charmcraft_close(self, name, channel):
        self.charms[name].pop(channel, None)
        return 0, "", ""

    def promoted(self):
        return [args[3] for args in self.calls if args[:2] == ("charmcraft", "promote")]

    def closed(self):
        return [args[2] for args in self.calls if args[:2] == ("charmcraft", "close")]


def staged(channel, bases, version=S8, charms=None):
    charms = charms or channel_maps()
    for i, name in enumerate(("k8s", "k8s-worker")):
        charms[name][channel] = {b: [version, 9000 + 10 * i + j] for j, b in enumerate(bases)}
    return charms


def serves(tools, name, channel, bases):
    return {tools.charms[name].get(channel, {}).get(b, [None])[0] for b in bases}


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(promote.time, "sleep", lambda _: None)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))


def publish(
    monkeypatch,
    tools,
    source="latest/edge/staging",
    target="latest/edge",
    paths=("main/k8s", "main/worker"),
):
    monkeypatch.setattr(promote, "run", tools)
    return promote.main(
        [
            "--charm-paths",
            json.dumps(list(paths)),
            "--from-channel",
            source,
            "--to-channel",
            target,
            "--commit",
            SHA,
            "--staging",
            "true",
            "--repository",
            REPO,
        ]
    )


def promote_channel(monkeypatch, tools, source, target):
    monkeypatch.setattr(promote, "run", tools)
    return promote.main(
        [
            "--charm-paths",
            json.dumps(["main/k8s", "main/worker"]),
            "--from-channel",
            source,
            "--to-channel",
            target,
            "--repository",
            REPO,
        ]
    )


def test_publish_releases_both_charms_and_closes_staging(monkeypatch):
    tools = FakeTools(staged("latest/edge/staging", MAIN), compare={f"18a3c6bf...{S8}": "ahead"})
    assert publish(monkeypatch, tools) == 0
    assert tools.promoted() == ["k8s", "k8s-worker"]
    assert tools.closed() == ["k8s", "k8s-worker"]
    for name in ("k8s", "k8s-worker"):
        assert serves(tools, name, "latest/edge", MAIN) == {S8}
    # Undeclared bases keep what they served.
    assert tools.charms["k8s"]["latest/edge"]["ubuntu@20.04:amd64"][0] == "578"


@pytest.mark.parametrize(
    "change, message",
    [
        (
            lambda c: c["k8s-worker"]["latest/edge/staging"].pop("ubuntu@26.04:arm64"),
            "doesn't serve k8s-worker on ubuntu@26.04:arm64",
        ),
        (
            lambda c: c["k8s"]["latest/edge/staging"].update({"ubuntu@22.04:amd64": [S8, 1]}),
            "still serves k8s on undeclared ubuntu@22.04:amd64",
        ),
        (
            lambda c: c["k8s"]["latest/edge/staging"]["ubuntu@24.04:arm64"].__setitem__(
                0, "aaaaaaaa"
            ),
            "expected 01234567 everywhere",
        ),
    ],
)
def test_gate_refuses_incomplete_or_mixed_staging(monkeypatch, capsys, change, message):
    charms = staged("latest/edge/staging", MAIN)
    change(charms)
    tools = FakeTools(charms, compare={f"18a3c6bf...{S8}": "ahead"})
    assert publish(monkeypatch, tools) == 1
    assert not tools.promoted() and not tools.closed()
    assert message in capsys.readouterr().out


def test_newer_commit_stops_green_and_closes_staging(monkeypatch, capsys):
    tools = FakeTools(staged("latest/edge/staging", MAIN), compare={f"18a3c6bf...{S8}": "behind"})
    assert publish(monkeypatch, tools) == 0
    assert not tools.promoted()
    assert len(tools.closed()) == 2
    assert "::notice::latest/edge already serves 18a3c6bf" in capsys.readouterr().out


@pytest.mark.parametrize(
    "compare, message",
    [
        ({f"18a3c6bf...{S8}": "diverged"}, "diverged"),
        ({}, "Not Found"),
    ],
)
def test_unorderable_target_fails(monkeypatch, capsys, compare, message):
    tools = FakeTools(staged("latest/edge/staging", MAIN), compare=compare)
    assert publish(monkeypatch, tools) == 1
    assert not tools.promoted()
    assert message in capsys.readouterr().out


def test_failed_second_promote_keeps_staging_for_a_rerun(monkeypatch):
    tools = FakeTools(
        staged("latest/edge/staging", MAIN),
        compare={f"18a3c6bf...{S8}": "ahead"},
        fail_promote="k8s-worker",
    )
    assert publish(monkeypatch, tools) == 1
    assert not tools.closed()
    # Re-run: k8s already serves the commit, k8s-worker is still older.
    tools.fail_promote = None
    assert publish(monkeypatch, tools) == 0
    assert serves(tools, "k8s-worker", "latest/edge", MAIN) == {S8}


def test_verify_waits_for_charmhub(monkeypatch):
    tools = FakeTools(
        staged("latest/edge/staging", MAIN), compare={f"18a3c6bf...{S8}": "ahead"}, hidden_reads=3
    )
    assert publish(monkeypatch, tools) == 0


def test_verify_fails_when_the_target_never_changes(monkeypatch, capsys):
    tools = FakeTools(
        staged("latest/edge/staging", MAIN), compare={f"18a3c6bf...{S8}": "ahead"}, hidden_reads=99
    )
    assert publish(monkeypatch, tools) == 1
    assert not tools.closed()
    assert "expected 01234567" in capsys.readouterr().out


def test_promote_repairs_mixed_beta_from_consistent_edge(monkeypatch):
    tools = FakeTools(channel_maps(), compare={"490edda1...18a3c6bf": "ahead"})
    assert promote_channel(monkeypatch, tools, "latest/edge", "latest/beta") == 0
    assert tools.promoted() == ["k8s", "k8s-worker"] and not tools.closed()
    for name in ("k8s", "k8s-worker"):
        assert serves(tools, name, "latest/beta", MAIN) == {"18a3c6bf"}


def test_promote_refuses_a_mixed_source(monkeypatch, capsys):
    tools = FakeTools(channel_maps())
    assert promote_channel(monkeypatch, tools, "latest/beta", "latest/candidate") == 1
    assert not tools.promoted()
    assert "serves several versions" in capsys.readouterr().out


def test_named_platforms_on_release_branches(monkeypatch):
    tools = FakeTools(
        staged("1.32/beta/staging", RELEASE_132), compare={f"8c89767d...{S8}": "ahead"}
    )
    assert (
        publish(monkeypatch, tools, "1.32/beta/staging", "1.32/beta", ("1.32/k8s", "1.32/worker"))
        == 0
    )
    for name in ("k8s", "k8s-worker"):
        assert serves(tools, name, "1.32/beta", RELEASE_132) == {S8}


def test_charm_without_releases(monkeypatch, capsys):
    charms = channel_maps()
    charms["k8s-worker"] = {}
    assert publish(monkeypatch, FakeTools(charms)) == 1
    assert "doesn't serve k8s-worker" in capsys.readouterr().out


@pytest.mark.parametrize(
    "source, target, message",
    [
        ("latest/edge/staging", "latest/edge/x", "--to-channel must be"),
        ("edge", "latest/edge", "--from-channel must be"),
    ],
)
def test_invalid_channels(monkeypatch, capsys, source, target, message):
    assert publish(monkeypatch, FakeTools(channel_maps()), source, target) == 1
    assert message in capsys.readouterr().out


def test_rerun_after_success_is_a_no_op(monkeypatch):
    charms = staged("latest/edge/staging", MAIN)
    for name in ("k8s", "k8s-worker"):
        charms[name]["latest/edge"].update(copy.deepcopy(charms[name]["latest/edge/staging"]))
    tools = FakeTools(charms)
    assert publish(monkeypatch, tools) == 0
    assert tools.promoted() == ["k8s", "k8s-worker"]


def test_unreadable_platform():
    with pytest.raises(promote.PromoteError, match="cannot read a base"):
        promote.declared_bases({"platforms": {"jammy": None}}, "charm")


def test_reads_real_charmcraft_status(monkeypatch):
    status = (FIXTURES / "status-k8s.json").read_text()
    monkeypatch.setattr(
        promote, "run", lambda *args, check=True: subprocess.CompletedProcess(args, 0, status, "")
    )
    expected = channel_maps()["k8s"]
    channels = {
        r["channel"] for t in json.loads(status) for m in t["mappings"] for r in m["releases"]
    }
    # Covers open, closed and tracking channels; only open ones serve anything.
    for channel in channels:
        served = {promote.show(b): list(v) for b, v in promote.served("k8s", channel).items()}
        assert served == expected.get(channel, {}), channel
