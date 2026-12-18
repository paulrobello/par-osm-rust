#!/usr/bin/env python3
"""Offline tests for the published-crate gate. Run with python3 -I scripts/test_check_published_crate.py."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import tarfile
import tempfile
import unittest
import urllib.error
from http.client import RemoteDisconnected
from pathlib import Path
from types import ModuleType
from unittest import mock

sys.dont_write_bytecode = True  # leave no __pycache__ beside the gate

GATE = Path(__file__).resolve().parent / "check_published_crate.py"

PUBLISHED_MANIFEST = b'[package]\nname = "probe"\nversion = "0.1.0"\n'
PACKAGED_MANIFEST = PUBLISHED_MANIFEST.replace(b"0.1.0", b"0.1.1")
LIB = b"pub fn f() {}\n"


def load_gate() -> ModuleType:
    """Import the gate by path: -I keeps the script directory off sys.path."""
    spec = importlib.util.spec_from_file_location("check_published_crate", GATE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_crate(root: str, files: dict[str, bytes]) -> bytes:
    """An in-memory .crate tarball: a root directory entry plus the files under it."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        directory = tarfile.TarInfo(f"{root}/")
        directory.type = tarfile.DIRTYPE
        tar.addfile(directory)
        for name, content in files.items():
            member = tarfile.TarInfo(f"{root}/{name}")
            member.size = len(content)
            tar.addfile(member, io.BytesIO(content))
    return buffer.getvalue()


class Reply:
    """The parts of urlopen's response the gate reads."""

    def __init__(self, status: int, body: bytes = b"") -> None:
        self.status = status
        self.body = body

    def __enter__(self) -> "Reply":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self) -> bytes:
        return self.body


class CrateFilesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = load_gate()

    def test_strips_the_root_directory_and_drops_packaging_bookkeeping(self) -> None:
        crate = make_crate(
            "probe-0.1.0",
            {
                "Cargo.toml": PUBLISHED_MANIFEST,
                "src/lib.rs": LIB,
                "src/nested/mod.rs": b"",
                "Cargo.lock": b"# lock\n",
                "Cargo.toml.orig": b'workspace = true\n',
                ".cargo_vcs_info.json": b"{}\n",
            },
        )
        self.assertEqual(
            self.gate.crate_files(crate),
            {
                "Cargo.toml": PUBLISHED_MANIFEST,
                "src/lib.rs": LIB,
                "src/nested/mod.rs": b"",
            },
        )

    def test_diff_files_lists_changed_added_and_removed_paths(self) -> None:
        packaged = {"same": b"1", "changed": b"new", "added": b"a"}
        published = {"same": b"1", "changed": b"old", "removed": b"r"}
        self.assertEqual(self.gate.diff_files(packaged, published), ["added", "changed", "removed"])


class StaleReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = load_gate()

    def test_a_changed_file_is_named_with_the_manifest_lines_that_moved(self) -> None:
        published = {"Cargo.toml": PUBLISHED_MANIFEST, "src/lib.rs": b"old\n"}
        packaged = {"Cargo.toml": PACKAGED_MANIFEST, "src/lib.rs": b"new\n"}
        self.assertEqual(
            self.gate.stale_report("probe 0.1.0", packaged, published),
            [
                "probe 0.1.0: STALE (version is on crates.io and this tree would package other files)",
                "  Cargo.toml",
                '    - version = "0.1.0"',
                '    + version = "0.1.1"',
                "  src/lib.rs",
                f"  {self.gate.STALE_FIX}",
            ],
        )

    def test_a_path_on_one_side_only_says_which_side(self) -> None:
        published = {"gone.md": b"", "same.rs": b"=n"}
        packaged = {"extra.rs": b"new", "same.rs": b"=n"}
        self.assertEqual(
            self.gate.stale_report("probe 0.1.0", packaged, published)[1:3],
            ["  extra.rs (only in the packaged crate)", "  gone.md (only in the published crate)"],
        )


class FetchTests(unittest.TestCase):
    """Only a 404 answers a question; every other failure must stop the gate."""

    URL = "https://crates.io/api/v1/crates/probe/0.1.0"

    def setUp(self) -> None:
        self.gate = load_gate()

    def fetch(self, answer: Reply | BaseException) -> tuple[bool, bytes]:
        """fetch() with urlopen returning a reply or raising an error."""
        kwargs = {"side_effect": answer} if isinstance(answer, BaseException) else {"return_value": answer}
        with mock.patch.object(self.gate.urllib.request, "urlopen", **kwargs):
            return self.gate.fetch(self.URL)

    def http_error(self, status: int) -> urllib.error.HTTPError:
        error = urllib.error.HTTPError(self.URL, status, "boom", {}, None)
        self.addCleanup(error.close)  # its implicit BytesIO otherwise trips a ResourceWarning
        return error

    def fetch_failing(self, error: BaseException) -> None:
        with self.assertRaises(self.gate.ToolFailure):
            self.fetch(error)

    def test_a_200_answer_is_found_with_its_body(self) -> None:
        self.assertEqual(self.fetch(Reply(200, b"{}")), (True, b"{}"))

    def test_only_a_404_answer_is_not_found(self) -> None:
        self.assertEqual(self.fetch(self.http_error(404)), (False, b""))

    def test_any_other_status_is_a_tool_failure(self) -> None:
        for status in (403, 429, 500, 503):
            with self.subTest(status=status):
                self.fetch_failing(self.http_error(status))

    def test_a_dropped_connection_is_a_tool_failure(self) -> None:
        self.fetch_failing(RemoteDisconnected())
        self.fetch_failing(urllib.error.URLError(ConnectionRefusedError(61, "refused")))

    def test_the_request_carries_a_user_agent(self) -> None:
        with mock.patch.object(self.gate.urllib.request, "urlopen", return_value=Reply(200)) as urlopen:
            self.gate.fetch(self.URL)
        self.assertEqual(urlopen.call_args[0][0].get_header("User-agent"), self.gate.USER_AGENT)


class CheckTests(unittest.TestCase):
    """The gate's outcomes end to end, with cargo and the network stubbed."""

    API = "https://crates.io/api/v1/crates/probe/0.1.0"
    PACKAGE = "https://static.crates.io/crates/probe/probe-0.1.0.crate"

    def setUp(self) -> None:
        self.gate = load_gate()
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        (Path(self.scratch.name) / "package").mkdir()
        self.write_packaged(make_crate("probe-0.1.0", {"Cargo.toml": PUBLISHED_MANIFEST, "src/lib.rs": LIB}))
        self.answers: dict[str, tuple[bool, bytes]] = {
            self.API: (True, b"{}"),
            self.PACKAGE: (True, make_crate("probe-0.1.0", {"Cargo.toml": PUBLISHED_MANIFEST, "src/lib.rs": LIB})),
        }
        self.cargo_calls: list[list[str]] = []
        self.gate.run_cargo = self.run_cargo
        self.gate.fetch = lambda url: self.answers[url]

    def write_packaged(self, crate: bytes) -> None:
        (Path(self.scratch.name) / "package" / "probe-0.1.0.crate").write_bytes(crate)

    def run_cargo(self, args: list[str]) -> str:
        self.cargo_calls.append(args)
        if args[0] == "metadata":
            return json.dumps(
                {"target_directory": self.scratch.name, "packages": [{"name": "probe", "version": "0.1.0"}]}
            )
        return ""

    def test_a_version_crates_io_does_not_hold_is_new_and_needs_no_package(self) -> None:
        self.answers[self.API] = (False, b"")
        self.assertEqual(
            self.gate.check(),
            ("NEW", ["probe 0.1.0: NEW (version not on crates.io; the release will publish it)"]),
        )
        self.assertEqual(self.cargo_calls, [["metadata", "--no-deps", "--format-version", "1"]])

    def test_a_package_matching_crates_io_is_identical(self) -> None:
        self.assertEqual(self.gate.check(), ("IDENTICAL", ["probe 0.1.0: IDENTICAL to crates.io"]))
        self.assertEqual(self.cargo_calls[1], ["package", "--no-verify", "--allow-dirty"])

    def test_a_package_differing_from_crates_io_is_stale(self) -> None:
        self.write_packaged(make_crate("probe-0.1.0", {"Cargo.toml": PACKAGED_MANIFEST, "src/lib.rs": LIB}))
        state, lines = self.gate.check()
        self.assertEqual(state, "STALE")
        self.assertEqual(lines[0], "probe 0.1.0: STALE (version is on crates.io and this tree would package other files)")

    def test_a_listed_version_without_a_package_is_a_tool_failure(self) -> None:
        self.answers[self.PACKAGE] = (False, b"")
        with self.assertRaises(self.gate.ToolFailure):
            self.gate.check()

    def test_a_cargo_failure_is_a_tool_failure(self) -> None:
        self.gate.run_cargo = lambda args: (_ for _ in ()).throw(self.gate.ToolFailure("cargo exited 101"))
        with self.assertRaises(self.gate.ToolFailure):
            self.gate.check()


if __name__ == "__main__":
    unittest.main(verbosity=2)
