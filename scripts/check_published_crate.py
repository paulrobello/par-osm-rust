#!/usr/bin/env python3
"""Fail when the crate's packaged form differs from crates.io at its version.

publish-crates.yml skips a version that crates.io already holds. Decided by
the version number alone, that skip let a tree which had moved on without a
bump stay green while crates.io kept the old files. Neither CI nor
`cargo publish --dry-run` can see this, because both build the checkout. This
gate packages the crate the way `cargo publish` does and compares every file
with the package crates.io holds at the same version: a published version
whose package differs is stale and needs a version bump.

Existence is decided by `GET https://crates.io/api/v1/crates/<name>/<version>`
(200 published, 404 new, anything else a failure).

Run from the crate root. Writes `exists=true|false` to `$GITHUB_OUTPUT` once
crates.io has answered (GitHub Actions provides that file). Exits 0 when the
version is new or identical to crates.io, 1 when it is stale, and 2 when
cargo or the network failed (a failure is never NEW).

Python 3 standard library only.
"""

from __future__ import annotations

import difflib
import http.client
import io
import json
import os
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request
from pathlib import Path

# Cargo writes these into every package; they describe the packaging, not the
# crate. Cargo.toml is the normalized manifest a consumer builds from.
IGNORED_FILES = frozenset({"Cargo.lock", "Cargo.toml.orig", ".cargo_vcs_info.json"})
CRATES_IO = "https://crates.io"
CRATE_URL = "https://static.crates.io/crates/{name}/{name}-{version}.crate"
# crates.io rejects a request without a User-Agent.
USER_AGENT = "published-crate-gate"
TIMEOUT_SECONDS = 60
STALE_FIX = (
    "Bump the version in Cargo.toml and add a CHANGELOG entry: "
    "a version already on crates.io cannot be replaced."
)


class ToolFailure(RuntimeError):
    """A cargo or network failure that says nothing about the crate."""


def crate_files(data: bytes) -> dict[str, bytes]:
    """Relative path -> content for every file in a .crate tarball."""
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            parts = member.name.split("/", 1)
            if len(parts) != 2 or parts[1] in IGNORED_FILES:
                continue
            stream = tar.extractfile(member)
            assert stream is not None  # every isfile() member carries a stream
            files[parts[1]] = stream.read()
    return files


def diff_files(packaged: dict[str, bytes], published: dict[str, bytes]) -> list[str]:
    """Relative paths whose content changed, appeared or disappeared, sorted."""
    return sorted(
        name
        for name in packaged.keys() | published.keys()
        if packaged.get(name) != published.get(name)
    )


def manifest_changes(published: bytes, packaged: bytes) -> list[str]:
    """The manifest lines that moved: `- ` as published, `+ ` as packaged."""
    before = published.decode("utf-8", errors="replace").splitlines()
    after = packaged.decode("utf-8", errors="replace").splitlines()
    changes: list[str] = []
    matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            changes += [f"- {line}" for line in before[i1:i2]]
            changes += [f"+ {line}" for line in after[j1:j2]]
    return changes


def stale_report(label: str, packaged: dict[str, bytes], published: dict[str, bytes]) -> list[str]:
    """The failure text for a published version whose package differs."""
    lines = [f"{label}: STALE (version is on crates.io and this tree would package other files)"]
    for path in diff_files(packaged, published):
        if path not in published:
            lines.append(f"  {path} (only in the packaged crate)")
        elif path not in packaged:
            lines.append(f"  {path} (only in the published crate)")
        else:
            lines.append(f"  {path}")
            if path == "Cargo.toml":
                lines += [f"    {change}" for change in manifest_changes(published[path], packaged[path])]
    lines.append(f"  {STALE_FIX}")
    return lines


def fetch(url: str) -> tuple[bool, bytes]:
    """(found, body) of a GET; found is False only for a 404 answer."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return True, response.read()
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return False, b""
        raise ToolFailure(f"crates.io answered HTTP {error.code} for {url}") from error
    except (OSError, http.client.HTTPException) as error:
        # URLError, DNS failures and socket timeouts are all OSError subclasses.
        raise ToolFailure(f"could not reach {url}: {error}") from error


def run_cargo(args: list[str]) -> str:
    """Run cargo in the working directory and return its output; a failure raises with it attached."""
    try:
        result = subprocess.run(["cargo", *args], capture_output=True, encoding="utf-8", check=False)
    except FileNotFoundError as error:
        raise ToolFailure("cargo not found on PATH") from error
    output = result.stdout + result.stderr
    if result.returncode != 0:
        raise ToolFailure(f"`cargo {' '.join(args)}` exited {result.returncode}:\n{output}")
    return output


def check() -> tuple[str, list[str]]:
    """(state, report lines) for the package in the working directory: NEW, IDENTICAL or STALE."""
    metadata = json.loads(run_cargo(["metadata", "--no-deps", "--format-version", "1"]))
    packages = metadata["packages"]
    if len(packages) != 1:
        raise ToolFailure(f"expected one package in the working directory, found {len(packages)}")
    name, version = packages[0]["name"], packages[0]["version"]
    label = f"{name} {version}"

    on_crates_io, _ = fetch(f"{CRATES_IO}/api/v1/crates/{name}/{version}")
    if not on_crates_io:
        return "NEW", [f"{label}: NEW (version not on crates.io; the release will publish it)"]

    run_cargo(["package", "--no-verify", "--allow-dirty"])
    crate = Path(metadata["target_directory"]) / "package" / f"{name}-{version}.crate"
    packaged = crate_files(crate.read_bytes())
    found, published_crate = fetch(CRATE_URL.format(name=name, version=version))
    if not found:
        raise ToolFailure(f"crates.io lists {label} but holds no package for it")
    published = crate_files(published_crate)
    if diff_files(packaged, published):
        return "STALE", stale_report(label, packaged, published)
    return "IDENTICAL", [f"{label}: IDENTICAL to crates.io"]


def set_output(name: str, value: str) -> None:
    """Expose a step output when GitHub Actions provides the file for one."""
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as output:
            output.write(f"{name}={value}\n")


def main() -> int:
    try:
        state, report = check()
    except (ToolFailure, OSError, tarfile.TarError, ValueError, KeyError) as failure:
        print(f"error: {failure}", file=sys.stderr)
        return 2
    print("\n".join(report))
    set_output("exists", "false" if state == "NEW" else "true")
    return 1 if state == "STALE" else 0


if __name__ == "__main__":
    sys.exit(main())
