"""Hermetic tests for Playwright Node.js runtime resolution and Showrun integration."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from types import SimpleNamespace

import pytest

from amplifier_smart_tool_showrun import Showrun, ShowrunError, auth, diagnostics, node_runtime
from amplifier_smart_tool_showrun.legacy_browser import Browser
from amplifier_smart_tool_showrun.node_runtime import (
    ENV_VAR_NAME,
    MIN_NODE_MAJOR,
    NodeProbeResult,
    NodeResolution,
    NodeRuntimeError,
    discover_host_node,
    ensure_playwright_nodejs,
    is_trusted_node_path,
    parse_node_version,
    probe_node,
)


def _stat_result(mode: int, uid: int = 501, gid: int = 20) -> os.stat_result:
    return os.stat_result((mode, 0, 0, 1, uid, gid, 0, 0, 0, 0))


class FakePosixFS:
    """In-memory POSIX filesystem metadata for 100% hermetic trust/resolver tests."""

    def __init__(self, euid: int = 501, allowed_gids: set[int] | None = None) -> None:
        self.euid = euid
        self.allowed_gids = {0, 80} if allowed_gids is None else set(allowed_gids)
        self.entries: dict[str, os.stat_result] = {
            "/": _stat_result(stat.S_IFDIR | 0o755, uid=0, gid=0),
        }
        self.symlinks: dict[str, tuple[str, int]] = {}  # path -> (target, uid)
        self.executable_override: dict[str, bool] = {}

    def add_dir(self, path: str, *, mode: int = 0o755, uid: int = 0, gid: int = 0) -> None:
        p = PurePosixPath(path)
        for parent in reversed(p.parents):
            sp = str(parent)
            if sp not in self.entries:
                self.entries[sp] = _stat_result(stat.S_IFDIR | 0o755, uid=0, gid=0)
        self.entries[str(p)] = _stat_result(stat.S_IFDIR | mode, uid=uid, gid=gid)

    def add_file(
        self,
        path: str,
        *,
        mode: int = 0o755,
        uid: int = 0,
        gid: int = 0,
        executable: bool | None = None,
    ) -> None:
        p = PurePosixPath(path)
        for parent in reversed(p.parents):
            sp = str(parent)
            if sp not in self.entries:
                self.entries[sp] = _stat_result(stat.S_IFDIR | 0o755, uid=0, gid=0)
        self.entries[str(p)] = _stat_result(stat.S_IFREG | mode, uid=uid, gid=gid)
        if executable is not None:
            self.executable_override[str(p)] = executable
        else:
            self.executable_override.pop(str(p), None)

    def add_symlink(self, path: str, target: str, *, uid: int = 0) -> None:
        p = PurePosixPath(path)
        for parent in reversed(p.parents):
            sp = str(parent)
            if sp not in self.entries:
                self.entries[sp] = _stat_result(stat.S_IFDIR | 0o755, uid=0, gid=0)
        self.symlinks[str(p)] = (target, uid)

    def resolve(self, path: PurePath) -> PurePosixPath:
        cur = str(path)
        seen: set[str] = set()
        while cur in self.symlinks:
            if cur in seen:
                raise RuntimeError("symlink loop")
            seen.add(cur)
            cur = self.symlinks[cur][0]
        if cur not in self.entries:
            raise FileNotFoundError(cur)
        return PurePosixPath(cur)

    def lstat(self, path: PurePath) -> os.stat_result:
        sp = str(path)
        if sp in self.symlinks:
            _, uid = self.symlinks[sp]
            # Linux symlinks always report 0o777 mode; trust check must handle this cleanly.
            return _stat_result(stat.S_IFLNK | 0o777, uid=uid, gid=0)
        if sp in self.entries:
            return self.entries[sp]
        raise FileNotFoundError(sp)

    def stat(self, path: PurePath) -> os.stat_result:
        resolved = self.resolve(path)
        return self.entries[str(resolved)]

    def access(self, path: PurePath, mode: int) -> bool:
        try:
            resolved = self.resolve(path)
        except OSError:
            return False
        sp = str(resolved)
        if sp in self.executable_override:
            return self.executable_override[sp]
        st = self.entries.get(sp)
        if st is None:
            return False
        if mode == os.X_OK:
            return bool(st.st_mode & 0o111)
        return True

    def kwargs(self) -> dict[str, object]:
        return {
            "platform": "darwin",
            "euid": self.euid,
            "allowed_group_gids": self.allowed_gids,
            "stat_fn": self.stat,
            "lstat_fn": self.lstat,
            "access_fn": self.access,
            "resolve_fn": self.resolve,
            "temp_dirs": ["/tmp", "/var/tmp"],
            "cwd": "/workspace/project",
            "home": "/Users/dev",
        }


@pytest.fixture(autouse=True)
def reset_managed_state():
    node_runtime._MANAGED_ENV_VALUE = None
    node_runtime._MANAGED_ENV_OBJ = None
    yield
    node_runtime._MANAGED_ENV_VALUE = None
    node_runtime._MANAGED_ENV_OBJ = None


# --- Version parsing ---


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("v0.0.0", (0, 0, 0)),
        ("v22.0.0", (22, 0, 0)),
        ("v22.14.3", (22, 14, 3)),
        ("v24.1.0", (24, 1, 0)),
        ("v26.15.1", (26, 15, 1)),
        ("v999999999.999999999.999999999", (999999999, 999999999, 999999999)),
    ],
)
def test_parse_node_version_accepts_strict_release_versions(raw, expected):
    assert parse_node_version(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "v22.0.0-nightly20260101",
        "v23.0.0-alpha.1",
        "v22.1.0-canary.0",
        "v22.1.0-rc.1",
        "22.14.0",
        "v22.14",
        "v22.14.0\n",
        " v22.14.0",
        "v22.14.0 ",
        "v\uff12\uff12.\uff10.\uff10",  # fullwidth Unicode digits
        "v\u0662\u0662.\u0660.\u0660",  # Arabic-Indic Unicode digits
        "v022.00.01",
        "v022.0.0",
        "v22.00.1",
        "v22.0.01",
        "v1000000000.0.0",
        "v" + ("9" * 5000) + ".0.0",
        "",
        "not-a-version",
    ],
)
def test_parse_node_version_rejects_prerelease_and_malformed(raw):
    assert parse_node_version(raw) is None


# --- POSIX trust predicate ---


def test_posix_trust_accepts_root_euid_and_homebrew_admin_dirs():
    fs = FakePosixFS(euid=501, allowed_gids={0, 80})
    fs.add_dir("/opt/homebrew", mode=0o755, uid=501, gid=80)
    fs.add_dir("/opt/homebrew/bin", mode=0o775, uid=501, gid=80)
    fs.add_dir("/opt/homebrew/Cellar/node/22.14.0/bin", mode=0o755, uid=501, gid=80)
    fs.add_file("/opt/homebrew/Cellar/node/22.14.0/bin/node", mode=0o755, uid=501, gid=80)
    fs.add_symlink("/opt/homebrew/bin/node", "/opt/homebrew/Cellar/node/22.14.0/bin/node", uid=501)
    fs.add_file("/usr/bin/node", mode=0o755, uid=0, gid=0)

    assert is_trusted_node_path("/opt/homebrew/bin/node", **fs.kwargs()) is True
    assert is_trusted_node_path("/usr/bin/node", **fs.kwargs()) is True


def test_posix_trust_rejects_untrusted_paths_modes_and_owners():
    fs = FakePosixFS(euid=501, allowed_gids={0, 80})
    fs.add_file("/tmp/node", mode=0o755, uid=501, gid=20)
    fs.add_file("/workspace/project/node", mode=0o755, uid=501, gid=20)
    fs.add_file("/workspace/project/sub/node", mode=0o755, uid=501, gid=20)
    fs.add_file("/opt/world/node", mode=0o777, uid=501, gid=20)
    fs.add_file("/opt/world_other/node", mode=0o757, uid=501, gid=20)
    fs.add_dir("/opt/world_dir", mode=0o777, uid=501, gid=20)
    fs.add_file("/opt/world_dir/node", mode=0o755, uid=501, gid=20)
    fs.add_dir("/opt/staff_writable", mode=0o775, uid=501, gid=20)
    fs.add_file("/opt/staff_writable/node", mode=0o755, uid=501, gid=20)
    fs.add_file("/opt/other_owner/node", mode=0o755, uid=999, gid=20)
    fs.add_dir("/opt/other_dir", mode=0o755, uid=999, gid=20)
    fs.add_file("/opt/other_dir/node", mode=0o755, uid=501, gid=20)
    fs.add_file("/opt/nonexec/node", mode=0o644, uid=501, gid=20)
    fs.add_dir("/opt/dir_as_node/node", mode=0o755, uid=501, gid=20)
    fs.add_file("/usr/bin/node", mode=0o755, uid=0, gid=0)
    fs.add_symlink("/opt/bad_link/node", "/tmp/node", uid=501)
    fs.add_symlink("/tmp/link_to_usr_node", "/usr/bin/node", uid=501)
    fs.add_symlink("/opt/foreign_link/node", "/usr/bin/node", uid=999)

    for bad in (
        "node",
        "./node",
        "/tmp/../usr/bin/node",
        "/tmp/node",
        "/workspace/project/node",
        "/workspace/project/sub/node",
        "/opt/world/node",
        "/opt/world_other/node",
        "/opt/world_dir/node",
        "/opt/staff_writable/node",
        "/opt/other_owner/node",
        "/opt/other_dir/node",
        "/opt/nonexec/node",
        "/opt/dir_as_node/node",
        "/opt/bad_link/node",
        "/tmp/link_to_usr_node",
        "/opt/foreign_link/node",
        "/opt/\ud800/node",
        "/opt/null\x00/node",
    ):
        assert is_trusted_node_path(bad, **fs.kwargs()) is False, bad


def test_posix_trust_checks_both_original_and_resolved_ancestors():
    fs = FakePosixFS(euid=501, allowed_gids={0, 80})
    fs.add_file("/usr/bin/node", mode=0o755, uid=0, gid=0)

    # Untrusted ORIGINAL ancestor (world-writable dir) -> symlink to trusted /usr/bin/node
    fs.add_dir("/opt/bad_orig_ww", mode=0o777, uid=501, gid=20)
    fs.add_dir("/opt/bad_orig_ww/bin", mode=0o755, uid=501, gid=20)
    fs.add_symlink("/opt/bad_orig_ww/bin/node", "/usr/bin/node", uid=501)

    # Untrusted ORIGINAL ancestor (foreign owner) -> symlink to trusted /usr/bin/node
    fs.add_dir("/opt/bad_orig_owner", mode=0o755, uid=999, gid=20)
    fs.add_dir("/opt/bad_orig_owner/bin", mode=0o755, uid=501, gid=20)
    fs.add_symlink("/opt/bad_orig_owner/bin/node", "/usr/bin/node", uid=501)

    # Trusted ORIGINAL ancestor -> symlink to target under untrusted RESOLVED ancestor (world-writable)
    fs.add_dir("/opt/good_orig", mode=0o755, uid=501, gid=80)
    fs.add_dir("/opt/bad_resolved_ww", mode=0o777, uid=501, gid=20)
    fs.add_dir("/opt/bad_resolved_ww/bin", mode=0o755, uid=501, gid=20)
    fs.add_file("/opt/bad_resolved_ww/bin/node", mode=0o755, uid=501, gid=20)
    fs.add_symlink("/opt/good_orig/node_ww", "/opt/bad_resolved_ww/bin/node", uid=501)

    # Trusted ORIGINAL ancestor -> symlink to target under untrusted RESOLVED ancestor (foreign owner)
    fs.add_dir("/opt/bad_resolved_owner", mode=0o755, uid=999, gid=20)
    fs.add_dir("/opt/bad_resolved_owner/bin", mode=0o755, uid=501, gid=20)
    fs.add_file("/opt/bad_resolved_owner/bin/node", mode=0o755, uid=501, gid=20)
    fs.add_symlink("/opt/good_orig/node_owner", "/opt/bad_resolved_owner/bin/node", uid=501)

    # Control: both original and resolved ancestors trusted -> True
    fs.add_dir("/opt/good_resolved/bin", mode=0o755, uid=501, gid=80)
    fs.add_file("/opt/good_resolved/bin/node", mode=0o755, uid=501, gid=80)
    fs.add_symlink("/opt/good_orig/node_ok", "/opt/good_resolved/bin/node", uid=501)

    assert is_trusted_node_path("/opt/bad_orig_ww/bin/node", **fs.kwargs()) is False
    assert is_trusted_node_path("/opt/bad_orig_owner/bin/node", **fs.kwargs()) is False
    assert is_trusted_node_path("/opt/good_orig/node_ww", **fs.kwargs()) is False
    assert is_trusted_node_path("/opt/good_orig/node_owner", **fs.kwargs()) is False
    assert is_trusted_node_path("/opt/good_orig/node_ok", **fs.kwargs()) is True


def test_posix_trust_cwd_root_or_home_allows_legitimate_descendants():
    fs = FakePosixFS(euid=501)
    fs.add_file("/usr/bin/node", mode=0o755, uid=0, gid=0)
    fs.add_file("/Users/dev/.nvm/versions/node/v22.14.0/bin/node", mode=0o755, uid=501, gid=20)
    fs.add_file("/Users/dev/node", mode=0o755, uid=501, gid=20)

    kw_root = {**fs.kwargs(), "cwd": "/"}
    assert is_trusted_node_path("/usr/bin/node", **kw_root) is True

    kw_home = {**fs.kwargs(), "cwd": "/Users/dev", "home": "/Users/dev"}
    assert is_trusted_node_path("/Users/dev/.nvm/versions/node/v22.14.0/bin/node", **kw_home) is True
    assert is_trusted_node_path("/Users/dev/node", **kw_home) is False


# --- Windows trust predicate (simulated cross-platform) ---


def test_windows_trust_roots_temp_cwd_and_unc():
    win_env = {
        "ProgramFiles": r"C:\Program Files",
        "ProgramFiles(x86)": r"C:\Program Files (x86)",
        "SystemRoot": r"C:\Windows",
        "USERPROFILE": r"C:\Users\dev",
        "TEMP": r"C:\Users\dev\AppData\Local\Temp",
        "TMP": r"C:\Users\dev\AppData\Local\Temp",
    }
    existing = {
        r"c:\program files\nodejs\node.exe",
        r"c:\program files (x86)\nodejs\node.exe",
        r"c:\windows\system32\node.exe",
        r"c:\windows\temp\node.exe",
        r"c:\windows\tasks\node.exe",
        r"c:\users\dev\appdata\local\programs\nodejs\node.exe",
        r"c:\users\dev\appdata\local\temp\node.exe",
        r"c:\users\dev\repo\node.exe",
        r"c:\tools\node.exe",
        r"c:\program files\nodejs\node.cmd",
    }

    def stat_fn(p: PurePath) -> os.stat_result:
        if str(p).casefold() in existing:
            return _stat_result(stat.S_IFREG | 0o644)
        raise FileNotFoundError(str(p))

    kw = {
        "platform": "win32",
        "env": win_env,
        "cwd": r"C:\Users\dev\repo",
        "stat_fn": stat_fn,
        "access_fn": lambda p, m: str(p).casefold() in existing,
        "resolve_fn": lambda p: PureWindowsPath(str(p)),
    }

    for good in (
        r"C:\Program Files\nodejs\node.exe",
        r"C:\Program Files (x86)\nodejs\node.exe",
        r"C:\Users\dev\AppData\Local\Programs\nodejs\node.exe",
    ):
        assert is_trusted_node_path(good, **kw) is True, good

    for bad in (
        r"C:\Windows\Temp\node.exe",
        r"C:\Windows\Tasks\node.exe",
        r"C:\Windows\System32\node.exe",
        r"C:\Users\dev\AppData\Local\Temp\node.exe",
        r"C:\Users\dev\repo\node.exe",
        r"C:\Tools\node.exe",
        r"\\fileserver\share\node.exe",
        r"nodejs\node.exe",
        r"C:node.exe",
        r"C:\Program Files\nodejs\node.cmd",
        r"C:\Program Files\..\Tools\node.exe",
    ):
        assert is_trusted_node_path(bad, **kw) is False, bad


# --- Probe subprocess hardening ---


def test_probe_node_hardened_invocation_posix_and_windows():
    captured: list[tuple[list[str], dict[str, object]]] = []

    def fake_run(argv, **kwargs):
        captured.append((argv, kwargs))
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps({"v": "v22.14.0", "e": "/opt/homebrew/bin/node"}) + "\n", stderr=""
        )

    dirty_env = {
        "HOME": "/Users/dev",
        "NODE_OPTIONS": "--require /tmp/evil.js",
        "LD_PRELOAD": "/tmp/evil.so",
        "DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib",
        "NODE_PATH": "/tmp/evil",
    }
    res = probe_node("/opt/homebrew/bin/node", platform="darwin", env=dirty_env, run_fn=fake_run)
    assert res == NodeProbeResult(version="v22.14.0", exec_path="/opt/homebrew/bin/node")
    argv, kwargs = captured[0]
    assert argv == ["/opt/homebrew/bin/node", "-p", "JSON.stringify({v:process.version,e:process.execPath})"]
    assert kwargs["shell"] is False
    assert kwargs["timeout"] == 5.0
    assert kwargs["cwd"] == "/"
    assert kwargs["encoding"] == "utf-8"
    assert kwargs["errors"] == "replace"
    assert "text" not in kwargs
    assert "NODE_OPTIONS" not in kwargs["env"]
    assert "LD_PRELOAD" not in kwargs["env"]
    assert "DYLD_INSERT_LIBRARIES" not in kwargs["env"]
    assert "NODE_PATH" not in kwargs["env"]
    assert "creationflags" not in kwargs

    captured.clear()
    win_env = {"SystemRoot": r"C:\Windows", "NODE_OPTIONS": "--eval 1"}
    probe_node(r"C:\Program Files\nodejs\node.exe", platform="win32", env=win_env, run_fn=fake_run)
    _, win_kwargs = captured[0]
    assert win_kwargs["cwd"] == r"C:\Windows"
    assert win_kwargs["encoding"] == "utf-8"
    assert win_kwargs["errors"] == "replace"
    assert "text" not in win_kwargs
    assert win_kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    assert "NODE_OPTIONS" not in win_kwargs["env"]


def test_probe_node_decodes_utf8_non_ascii_paths_under_non_utf8_locale(tmp_path):
    non_ascii_exec = "/Users/\u0418\u0432\u0430\u043d/jos\u00e9/node"
    payload_bytes = (json.dumps({"v": "v22.14.0", "e": non_ascii_exec}, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )

    # 1. Verify raw UTF-8 bytes returned by a custom run_fn decode cleanly.
    res_bytes = probe_node(
        non_ascii_exec,
        platform="linux",
        env={"LC_ALL": "ru_RU.CP1251"},
        run_fn=lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, stdout=payload_bytes, stderr=b""),
    )
    assert res_bytes == NodeProbeResult(version="v22.14.0", exec_path=non_ascii_exec)

    # 2. Verify a real subprocess writing UTF-8 non-ASCII JSON decodes cleanly even under LC_ALL=C.
    def real_non_utf8_subprocess(argv, **kwargs):
        assert kwargs["encoding"] == "utf-8"
        assert kwargs["errors"] == "replace"
        sub_env = {**dict(kwargs["env"]), "LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0"}
        emit = (
            "import sys; "
            f"sys.stdout.buffer.write({payload_bytes!r}); "
            "sys.stdout.buffer.flush()"
        )
        return subprocess.run(
            [sys.executable, "-c", emit],
            stdin=kwargs["stdin"],
            stdout=kwargs["stdout"],
            stderr=kwargs["stderr"],
            encoding=kwargs["encoding"],
            errors=kwargs["errors"],
            timeout=kwargs["timeout"],
            cwd=str(tmp_path),
            env=sub_env,
            shell=False,
        )

    res_real = probe_node(non_ascii_exec, platform="linux", env={}, run_fn=real_non_utf8_subprocess)
    assert res_real == NodeProbeResult(version="v22.14.0", exec_path=non_ascii_exec)


@pytest.mark.parametrize(
    "outcome",
    [
        subprocess.CompletedProcess(["node"], 1, stdout="", stderr="err"),
        subprocess.CompletedProcess(["node"], 0, stdout="not-json", stderr=""),
        subprocess.CompletedProcess(["node"], 0, stdout='{"v": 123}', stderr=""),
        subprocess.TimeoutExpired(["node"], 5),
        OSError("exec format error"),
    ],
)
def test_probe_node_failures_return_none(outcome):
    def fake_run(argv, **kwargs):
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    assert probe_node("/usr/bin/node", platform="darwin", env={}, run_fn=fake_run) is None


# --- Host discovery ---


def test_discover_selects_highest_compliant_and_never_probes_untrusted():
    fs = FakePosixFS(euid=501)
    fs.add_file("/tmp/node", mode=0o755, uid=501, gid=20)
    fs.add_file("/opt/world/node", mode=0o777, uid=501, gid=20)
    fs.add_file("/usr/local/bin/node", mode=0o755, uid=0, gid=0)
    fs.add_file("/opt/homebrew/bin/node", mode=0o755, uid=501, gid=80)
    fs.add_file("/opt/node24/bin/node", mode=0o755, uid=0, gid=0)
    fs.add_file("/opt/nightly/bin/node", mode=0o755, uid=0, gid=0)

    versions = {
        "/usr/local/bin/node": NodeProbeResult("v20.19.0", "/usr/local/bin/node"),
        "/opt/homebrew/bin/node": NodeProbeResult("v22.14.0", "/opt/homebrew/bin/node"),
        "/opt/node24/bin/node": NodeProbeResult("v24.3.1", "/opt/node24/bin/node"),
        "/opt/nightly/bin/node": NodeProbeResult("v25.0.0-nightly20260101", "/opt/nightly/bin/node"),
    }
    probed: list[str] = []

    def probe_fn(p: PurePath) -> NodeProbeResult | None:
        probed.append(str(p))
        return versions.get(str(p))

    result = discover_host_node(
        allow_path=False,
        min_major=MIN_NODE_MAJOR,
        fixed_candidates=[
            "/tmp/node",
            "/opt/world/node",
            "/usr/local/bin/node",
            "/opt/homebrew/bin/node",
            "/opt/node24/bin/node",
            "/opt/nightly/bin/node",
        ],
        probe_fn=probe_fn,
        **fs.kwargs(),
    )
    assert result == ("/opt/node24/bin/node", "v24.3.1")
    assert "/tmp/node" not in probed
    assert "/opt/world/node" not in probed


def test_discover_rejects_below_floor_and_isolates_malformed_candidates():
    fs = FakePosixFS(euid=501)
    for p in (
        "/opt/below22/node",
        "/opt/unicode_digits/node",
        "/opt/leading_zero/node",
        "/opt/huge_ver/node",
        "/opt/surrogate_exec/node",
        "/opt/raise_val/node",
        "/opt/raise_unicode/node",
        "/opt/raise_os/node",
        "/opt/raise_sub/node",
        "/opt/stat_unicode/node",
        "/opt/good22/node",
    ):
        fs.add_file(p, mode=0o755, uid=0, gid=0)

    # First: a host with only Node v20.1.0 is rejected (strict >= 22 floor).
    only_old = discover_host_node(
        allow_path=False,
        fixed_candidates=["/opt/below22/node"],
        probe_fn=lambda p: NodeProbeResult("v20.1.0", str(p)),
        **fs.kwargs(),
    )
    assert only_old is None

    orig_stat = fs.stat

    def raising_stat(p: PurePath) -> os.stat_result:
        if str(p) == "/opt/stat_unicode/node":
            raise UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed")
        return orig_stat(p)

    probe_outcomes: dict[str, NodeProbeResult | BaseException] = {
        "/opt/below22/node": NodeProbeResult("v20.1.0", "/opt/below22/node"),
        "/opt/unicode_digits/node": NodeProbeResult("v\uff12\uff12.\uff10.\uff10", "/opt/unicode_digits/node"),
        "/opt/leading_zero/node": NodeProbeResult("v022.00.01", "/opt/leading_zero/node"),
        "/opt/huge_ver/node": NodeProbeResult("v" + ("9" * 5000) + ".0.0", "/opt/huge_ver/node"),
        "/opt/surrogate_exec/node": NodeProbeResult("v22.14.0", "/opt/\ud800/node"),
        "/opt/raise_val/node": ValueError("bad value"),
        "/opt/raise_unicode/node": UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad byte"),
        "/opt/raise_os/node": OSError("broken pipe"),
        "/opt/raise_sub/node": subprocess.TimeoutExpired(["/opt/raise_sub/node"], 5),
        "/opt/good22/node": NodeProbeResult("v22.14.0", "/opt/good22/node"),
    }

    def flaky_probe(p: PurePath) -> NodeProbeResult | None:
        outcome = probe_outcomes.get(str(p))
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    kw = {**fs.kwargs(), "stat_fn": raising_stat}
    result = discover_host_node(
        allow_path=False,
        fixed_candidates=[
            "/opt/\ud800/node",
            "/opt/stat_unicode/node",
            "/opt/below22/node",
            "/opt/unicode_digits/node",
            "/opt/leading_zero/node",
            "/opt/huge_ver/node",
            "/opt/surrogate_exec/node",
            "/opt/raise_val/node",
            "/opt/raise_unicode/node",
            "/opt/raise_os/node",
            "/opt/raise_sub/node",
            "/opt/good22/node",
        ],
        probe_fn=flaky_probe,
        **kw,
    )
    assert result == ("/opt/good22/node", "v22.14.0")


def test_discover_shim_rechecks_execpath_trust():
    fs = FakePosixFS(euid=501)
    fs.add_file("/Users/dev/.volta/bin/node", mode=0o755, uid=501, gid=20)
    fs.add_file("/tmp/evil/node", mode=0o755, uid=501, gid=20)
    fs.add_file("/Users/dev/.volta/tools/image/node/22.15.0/bin/node", mode=0o755, uid=501, gid=20)

    # First: shim points to untrusted /tmp/evil/node -> must be rejected!
    rejected = discover_host_node(
        allow_path=False,
        fixed_candidates=["/Users/dev/.volta/bin/node"],
        probe_fn=lambda _: NodeProbeResult("v22.15.0", "/tmp/evil/node"),
        **fs.kwargs(),
    )
    assert rejected is None

    # Second: shim points to trusted Volta image -> accepted and returns verified execPath!
    accepted = discover_host_node(
        allow_path=False,
        fixed_candidates=["/Users/dev/.volta/bin/node"],
        probe_fn=lambda _: NodeProbeResult(
            "v22.15.0", "/Users/dev/.volta/tools/image/node/22.15.0/bin/node"
        ),
        **fs.kwargs(),
    )
    assert accepted == ("/Users/dev/.volta/tools/image/node/22.15.0/bin/node", "v22.15.0")


def test_discover_path_handling_and_root_disables_path():
    fs = FakePosixFS(euid=501)
    fs.add_file("/opt/custom/bin/node", mode=0o755, uid=0, gid=0)
    fs.add_file("/workspace/project/node", mode=0o755, uid=501, gid=20)

    env = {"PATH": ":/workspace/project:relative/bin:/opt/custom/bin"}
    probed: list[str] = []

    def probe_fn(p: PurePath) -> NodeProbeResult | None:
        probed.append(str(p))
        return NodeProbeResult("v22.12.0", str(p))

    # allow_path=False ignores PATH
    assert discover_host_node(
        allow_path=False, env=env, fixed_candidates=[], probe_fn=probe_fn, **fs.kwargs()
    ) is None
    assert probed == []

    # allow_path=True as non-root finds trusted absolute PATH entry, skips empty/relative/CWD
    assert discover_host_node(
        allow_path=True, env=env, fixed_candidates=[], probe_fn=probe_fn, **fs.kwargs()
    ) == ("/opt/custom/bin/node", "v22.12.0")
    assert probed == ["/opt/custom/bin/node"]

    # allow_path=True as root (euid == 0) automatically disables PATH!
    probed.clear()
    root_kw = {**fs.kwargs(), "euid": 0}
    assert discover_host_node(
        allow_path=True, env=env, fixed_candidates=[], probe_fn=probe_fn, **root_kw
    ) is None
    assert probed == []


# --- ensure_playwright_nodejs state machine ---


def test_ensure_playwright_incomplete_when_cli_js_missing():
    fs = FakePosixFS(euid=501)
    fs.add_dir("/venv/playwright/driver")
    fs.add_file("/opt/homebrew/bin/node", mode=0o755, uid=501, gid=80)

    with pytest.raises(NodeRuntimeError) as exc_info:
        ensure_playwright_nodejs(
            driver_dir="/venv/playwright/driver",
            env={},
            fixed_candidates=["/opt/homebrew/bin/node"],
            probe_fn=lambda p: NodeProbeResult("v22.14.0", str(p)),
            **fs.kwargs(),
        )
    assert exc_info.value.code == "playwright_incomplete"


def test_ensure_bundled_node_happy_path_and_broken_never_falls_back():
    fs = FakePosixFS(euid=501)
    fs.add_file("/venv/playwright/driver/package/cli.js", mode=0o644, uid=501)
    fs.add_file("/venv/playwright/driver/node", mode=0o755, uid=501)
    fs.add_file("/opt/homebrew/bin/node", mode=0o755, uid=501, gid=80)

    env: dict[str, str] = {}
    res = ensure_playwright_nodejs(
        driver_dir="/venv/playwright/driver",
        env=env,
        fixed_candidates=["/opt/homebrew/bin/node"],
        probe_fn=lambda p: NodeProbeResult("v26.15.1", str(p)),
        **fs.kwargs(),
    )
    assert res == NodeResolution(
        source="bundled", path="/venv/playwright/driver/node", version="v26.15.1"
    )
    assert ENV_VAR_NAME not in env

    # Present but non-executable bundled node -> node_broken (MUST NOT fall back to host!)
    fs.add_file("/venv/playwright/driver/node", mode=0o644, uid=501, executable=False)
    with pytest.raises(NodeRuntimeError) as exc_info:
        ensure_playwright_nodejs(
            driver_dir="/venv/playwright/driver",
            env=env,
            fixed_candidates=["/opt/homebrew/bin/node"],
            probe_fn=lambda p: NodeProbeResult("v22.14.0", str(p)),
            **fs.kwargs(),
        )
    assert exc_info.value.code == "node_broken"
    assert ENV_VAR_NAME not in env

    # Present executable bundled node that fails probe -> node_broken (MUST NOT fall back!)
    fs.add_file("/venv/playwright/driver/node", mode=0o755, uid=501, executable=True)
    probe_calls: list[str] = []

    def fail_bundled_probe(p: PurePath) -> NodeProbeResult | None:
        probe_calls.append(str(p))
        return None if "driver/node" in str(p) else NodeProbeResult("v22.14.0", str(p))

    with pytest.raises(NodeRuntimeError) as exc_info2:
        ensure_playwright_nodejs(
            driver_dir="/venv/playwright/driver",
            env=env,
            fixed_candidates=["/opt/homebrew/bin/node"],
            probe_fn=fail_bundled_probe,
            **fs.kwargs(),
        )
    assert exc_info2.value.code == "node_broken"
    assert probe_calls == ["/venv/playwright/driver/node"]
    assert ENV_VAR_NAME not in env

    # Present executable bundled node below >= 22 floor or prerelease -> node_broken (no fallback!)
    for bad_version in ("v20.1.0", "v22.0.0-rc.1"):
        bad_calls: list[str] = []

        def old_bundled_probe(p: PurePath, ver: str = bad_version) -> NodeProbeResult | None:
            bad_calls.append(str(p))
            return NodeProbeResult(ver, str(p))

        with pytest.raises(NodeRuntimeError) as exc_old:
            ensure_playwright_nodejs(
                driver_dir="/venv/playwright/driver",
                env=env,
                fixed_candidates=["/opt/homebrew/bin/node"],
                probe_fn=old_bundled_probe,
                **fs.kwargs(),
            )
        assert exc_old.value.code == "node_broken"
        assert bad_calls == ["/venv/playwright/driver/node"]
        assert ENV_VAR_NAME not in env


def test_ensure_user_override_valid_and_stale_invalid():
    fs = FakePosixFS(euid=501)
    fs.add_file("/venv/playwright/driver/package/cli.js", mode=0o644, uid=501)
    fs.add_file("/custom/node", mode=0o755, uid=501)
    fs.add_file("/opt/homebrew/bin/node", mode=0o755, uid=501, gid=80)

    env = {ENV_VAR_NAME: "/custom/node"}
    res = ensure_playwright_nodejs(
        driver_dir="/venv/playwright/driver",
        env=env,
        fixed_candidates=[],
        probe_fn=lambda p: NodeProbeResult("v22.10.0", str(p)),
        **fs.kwargs(),
    )
    assert res == NodeResolution(source="override", path="/custom/node", version="v22.10.0")

    # Stale user-supplied override (file does not exist) -> node_override_invalid, env left intact
    stale_env = {ENV_VAR_NAME: "/missing/node"}
    with pytest.raises(NodeRuntimeError) as exc_info:
        ensure_playwright_nodejs(
            driver_dir="/venv/playwright/driver",
            env=stale_env,
            fixed_candidates=["/custom/node"],
            probe_fn=lambda p: NodeProbeResult("v22.10.0", str(p)),
            **fs.kwargs(),
        )
    assert exc_info.value.code == "node_override_invalid"
    assert stale_env[ENV_VAR_NAME] == "/missing/node"

    # Empty string AND whitespace-only user overrides -> node_override_invalid (distinct from unset!)
    for bad_raw in ("", "   "):
        blank_env = {ENV_VAR_NAME: bad_raw}
        with pytest.raises(NodeRuntimeError) as exc_blank:
            ensure_playwright_nodejs(
                driver_dir="/venv/playwright/driver",
                env=blank_env,
                fixed_candidates=["/opt/homebrew/bin/node"],
                probe_fn=lambda p: NodeProbeResult("v22.10.0", str(p)),
                **fs.kwargs(),
            )
        assert exc_blank.value.code == "node_override_invalid"
        assert blank_env[ENV_VAR_NAME] == bad_raw

    # User override below >= 22 floor or prerelease -> node_override_invalid (no fallback!)
    for bad_version in ("v20.1.0", "v22.0.0-nightly20260101"):
        old_env = {ENV_VAR_NAME: "/custom/node"}
        with pytest.raises(NodeRuntimeError) as exc_old:
            ensure_playwright_nodejs(
                driver_dir="/venv/playwright/driver",
                env=old_env,
                fixed_candidates=["/opt/homebrew/bin/node"],
                probe_fn=lambda p, ver=bad_version: NodeProbeResult(ver, str(p)),
                **fs.kwargs(),
            )
        assert exc_old.value.code == "node_override_invalid"
        assert old_env[ENV_VAR_NAME] == "/custom/node"


def test_ensure_host_fallback_and_managed_env_lifecycle():
    fs = FakePosixFS(euid=501)
    fs.add_file("/venv/playwright/driver/package/cli.js", mode=0o644, uid=501)
    fs.add_file("/opt/homebrew/bin/node", mode=0o755, uid=501, gid=80)
    fs.add_file("/usr/local/bin/node", mode=0o755, uid=0, gid=0)

    env: dict[str, str] = {}
    probe = lambda p: NodeProbeResult("v22.14.0", str(p))  # noqa: E731

    # 1. Bundled node absent -> host_fallback sets env and tracks _MANAGED_ENV_VALUE
    res1 = ensure_playwright_nodejs(
        driver_dir="/venv/playwright/driver",
        env=env,
        fixed_candidates=["/opt/homebrew/bin/node", "/usr/local/bin/node"],
        probe_fn=probe,
        **fs.kwargs(),
    )
    assert res1 == NodeResolution(source="host_fallback", path="/opt/homebrew/bin/node", version="v22.14.0")
    assert env[ENV_VAR_NAME] == "/opt/homebrew/bin/node"
    assert node_runtime._MANAGED_ENV_VALUE == "/opt/homebrew/bin/node"

    # 2. Second call still reports host_fallback (NOT override)
    res2 = ensure_playwright_nodejs(
        driver_dir="/venv/playwright/driver",
        env=env,
        fixed_candidates=["/opt/homebrew/bin/node", "/usr/local/bin/node"],
        probe_fn=probe,
        **fs.kwargs(),
    )
    assert res2.source == "host_fallback"
    assert res2.path == "/opt/homebrew/bin/node"

    # 3. Managed binary disappears -> clears managed env and re-discovers next trusted Node
    del fs.entries["/opt/homebrew/bin/node"]
    res3 = ensure_playwright_nodejs(
        driver_dir="/venv/playwright/driver",
        env=env,
        fixed_candidates=["/opt/homebrew/bin/node", "/usr/local/bin/node"],
        probe_fn=probe,
        **fs.kwargs(),
    )
    assert res3 == NodeResolution(source="host_fallback", path="/usr/local/bin/node", version="v22.14.0")
    assert env[ENV_VAR_NAME] == "/usr/local/bin/node"

    # 4. Bundled node is restored -> clears managed env and switches back to bundled
    fs.add_file("/venv/playwright/driver/node", mode=0o755, uid=501)
    res4 = ensure_playwright_nodejs(
        driver_dir="/venv/playwright/driver",
        env=env,
        fixed_candidates=["/usr/local/bin/node"],
        probe_fn=lambda p: NodeProbeResult("v26.15.1", str(p)),
        **fs.kwargs(),
    )
    assert res4 == NodeResolution(source="bundled", path="/venv/playwright/driver/node", version="v26.15.1")
    assert ENV_VAR_NAME not in env
    assert node_runtime._MANAGED_ENV_VALUE is None


def test_ensure_managed_revalidation_checks_trust_and_floor():
    fs = FakePosixFS(euid=501)
    fs.add_file("/venv/playwright/driver/package/cli.js", mode=0o644, uid=501)
    fs.add_file("/opt/homebrew/bin/node", mode=0o755, uid=501, gid=80)
    fs.add_file("/usr/local/bin/node", mode=0o755, uid=0, gid=0)
    fs.add_file("/opt/backup/node", mode=0o755, uid=0, gid=0)
    fs.add_file("/tmp/evil/node", mode=0o755, uid=501, gid=20)

    env: dict[str, str] = {}
    versions = {
        "/opt/homebrew/bin/node": NodeProbeResult("v22.14.0", "/opt/homebrew/bin/node"),
        "/usr/local/bin/node": NodeProbeResult("v22.12.0", "/usr/local/bin/node"),
        "/opt/backup/node": NodeProbeResult("v22.10.0", "/opt/backup/node"),
    }
    candidates = ["/opt/homebrew/bin/node", "/usr/local/bin/node", "/opt/backup/node"]

    res1 = ensure_playwright_nodejs(
        driver_dir="/venv/playwright/driver",
        env=env,
        fixed_candidates=candidates,
        probe_fn=lambda p: versions.get(str(p)),
        **fs.kwargs(),
    )
    assert res1 == NodeResolution(source="host_fallback", path="/opt/homebrew/bin/node", version="v22.14.0")

    # 1. Previously managed binary becomes world-writable (untrusted) -> re-discovers next trusted binary
    fs.add_file("/opt/homebrew/bin/node", mode=0o777, uid=501, gid=80)
    res2 = ensure_playwright_nodejs(
        driver_dir="/venv/playwright/driver",
        env=env,
        fixed_candidates=candidates,
        probe_fn=lambda p: versions.get(str(p)),
        **fs.kwargs(),
    )
    assert res2 == NodeResolution(source="host_fallback", path="/usr/local/bin/node", version="v22.12.0")
    assert env[ENV_VAR_NAME] == "/usr/local/bin/node"

    # 2. Previously managed binary drops below >= 22 floor -> clears and re-discovers compliant fallback
    versions["/usr/local/bin/node"] = NodeProbeResult("v20.1.0", "/usr/local/bin/node")
    res3 = ensure_playwright_nodejs(
        driver_dir="/venv/playwright/driver",
        env=env,
        fixed_candidates=candidates,
        probe_fn=lambda p: versions.get(str(p)),
        **fs.kwargs(),
    )
    assert res3 == NodeResolution(source="host_fallback", path="/opt/backup/node", version="v22.10.0")
    assert env[ENV_VAR_NAME] == "/opt/backup/node"

    # 3. Previously managed binary execPath shifts to untrusted /tmp/evil/node -> clears and fails node_missing
    versions["/opt/backup/node"] = NodeProbeResult("v22.10.0", "/tmp/evil/node")
    with pytest.raises(NodeRuntimeError) as exc_missing:
        ensure_playwright_nodejs(
            driver_dir="/venv/playwright/driver",
            env=env,
            fixed_candidates=candidates,
            probe_fn=lambda p: versions.get(str(p)),
            **fs.kwargs(),
        )
    assert exc_missing.value.code == "node_missing"
    assert ENV_VAR_NAME not in env
    assert node_runtime._MANAGED_ENV_VALUE is None


def test_ensure_node_missing_remedy_is_actionable():
    fs = FakePosixFS(euid=501)
    fs.add_file("/venv/playwright/driver/package/cli.js", mode=0o644, uid=501)

    with pytest.raises(NodeRuntimeError) as exc_info:
        ensure_playwright_nodejs(
            driver_dir="/venv/playwright/driver",
            env={},
            fixed_candidates=[],
            probe_fn=lambda p: None,
            **fs.kwargs(),
        )
    assert exc_info.value.code == "node_missing"
    remedy = exc_info.value.remedy
    assert "uv tool upgrade" in remedy
    assert ENV_VAR_NAME in remedy
    assert "22+" in remedy


def test_ensure_thread_safety():
    fs = FakePosixFS(euid=501)
    fs.add_file("/venv/playwright/driver/package/cli.js", mode=0o644, uid=501)
    fs.add_file("/opt/homebrew/bin/node", mode=0o755, uid=501, gid=80)
    env: dict[str, str] = {}
    results: list[NodeResolution] = []
    errors: list[BaseException] = []
    counter_lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0
    barrier = threading.Barrier(8)

    def serialized_probe(p: PurePath) -> NodeProbeResult:
        nonlocal in_flight, max_in_flight
        with counter_lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        time.sleep(0.01)
        with counter_lock:
            in_flight -= 1
        return NodeProbeResult("v22.14.0", str(p))

    def worker():
        try:
            barrier.wait(timeout=5)
            results.append(
                ensure_playwright_nodejs(
                    driver_dir="/venv/playwright/driver",
                    env=env,
                    fixed_candidates=["/opt/homebrew/bin/node"],
                    probe_fn=serialized_probe,
                    **fs.kwargs(),
                )
            )
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(results) == 8
    assert max_in_flight == 1
    assert all(r.source == "host_fallback" and r.path == "/opt/homebrew/bin/node" for r in results)


# --- Showrun call-site integration tests ---


@pytest.fixture
def ready_media(monkeypatch):
    async def probe(path, *args):
        name = Path(path).name
        if args == ("-version",):
            return f"{name} version fixture-1\n"
        return " V....D libx264 fixture encoder\n"

    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: f"/tools/{name}")
    monkeypatch.setattr(diagnostics, "_probe", probe)


@pytest.mark.parametrize(
    "error_code,expected_check_name",
    [
        ("node_missing", "playwright_node"),
        ("node_override_invalid", "playwright_node"),
        ("node_broken", "playwright_node"),
        ("playwright_incomplete", "playwright"),
    ],
)
def test_doctor_web_distinguishes_node_and_playwright_failures_before_driver(
    monkeypatch, ready_media, error_code, expected_check_name
):
    import playwright.async_api

    def fail_node(**kwargs):
        assert kwargs.get("allow_path") is True
        raise NodeRuntimeError(
            error_code,
            f"Simulated {error_code}.",
            "Run `uv tool upgrade amplifier-smart-tool-showrun` or set PLAYWRIGHT_NODEJS_PATH.",
            path="/fake/node",
        )

    def forbidden_playwright():
        pytest.fail("async_playwright must not be called when Node runtime precheck fails")

    monkeypatch.setattr(node_runtime, "ensure_playwright_nodejs", fail_node)
    monkeypatch.setattr(playwright.async_api, "async_playwright", forbidden_playwright)

    result = Showrun.doctor("web")
    assert result["status"] == "failed" and not result["ready"]
    check = result["checks"][-1]
    assert check["name"] == expected_check_name
    assert check["error"]["code"] == error_code
    assert "uv tool upgrade" in check["error"]["remedy"]
    assert "PLAYWRIGHT_NODEJS_PATH" in check["error"]["remedy"]


@pytest.mark.parametrize(
    "source,node_path,node_version,expect_env_in_remedy",
    [
        ("bundled", "/venv/playwright/driver/node", "v26.15.1", False),
        ("host_fallback", "/opt/homebrew/bin/node", "v22.14.0", True),
        ("override", "/custom/node", "v24.1.0", False),
    ],
)
def test_doctor_web_reports_node_metadata_and_fallback_chromium_remedy(
    tmp_path, monkeypatch, ready_media, source, node_path, node_version, expect_env_in_remedy
):
    import playwright.async_api

    chromium = tmp_path / "chromium"

    class Driver:
        async def __aenter__(self):
            return SimpleNamespace(chromium=SimpleNamespace(executable_path=str(chromium)))

        async def __aexit__(self, *args):
            pass

    monkeypatch.setattr(
        node_runtime,
        "ensure_playwright_nodejs",
        lambda **kwargs: NodeResolution(source=source, path=node_path, version=node_version),
    )
    monkeypatch.setattr(playwright.async_api, "async_playwright", Driver)

    # Missing Chromium: remedy passes PLAYWRIGHT_NODEJS_PATH when running on host_fallback.
    missing = Showrun.doctor("web")
    assert missing["status"] == "failed"
    missing_check = missing["checks"][-1]
    assert missing_check["name"] == "chromium"
    assert missing_check["error"]["code"] == "capture_dependency_missing"
    assert "python -m playwright install chromium" in missing_check["error"]["remedy"]
    assert missing_check["node_source"] == source
    assert missing_check["node_version"] == node_version
    if expect_env_in_remedy:
        assert f"PLAYWRIGHT_NODEJS_PATH={node_path}" in missing_check["error"]["remedy"]
    else:
        assert "PLAYWRIGHT_NODEJS_PATH" not in missing_check["error"]["remedy"]

    # Ready Chromium: includes node_source and node_version.
    chromium.write_text("fixture, never executed")
    ready = Showrun.doctor("web")
    assert ready["status"] == "ready" and ready["ready"]
    ready_check = ready["checks"][-1]
    assert ready_check["name"] == "chromium"
    assert ready_check["node_source"] == source
    assert ready_check["node_version"] == node_version
    assert ready_check["node_path"] == node_path


def test_legacy_browser_start_translates_node_runtime_error(tmp_path, monkeypatch):
    import playwright.async_api

    def fail_node(**kwargs):
        assert kwargs.get("allow_path") is True
        raise NodeRuntimeError("node_missing", "No Node runtime.", "Install Node 22+.")

    def forbidden_playwright():
        pytest.fail("async_playwright must not start when ensure_playwright_nodejs fails")

    monkeypatch.setattr(node_runtime, "ensure_playwright_nodejs", fail_node)
    monkeypatch.setattr(playwright.async_api, "async_playwright", forbidden_playwright)

    target = SimpleNamespace(config={"kind": "url"}, revision=None, ownership={})
    browser = Browser(target, tmp_path, {"width": 1280, "height": 720})
    with pytest.raises(ShowrunError) as exc_info:
        asyncio.run(browser.start("http://127.0.0.1:8080/"))
    assert exc_info.value.code == "node_missing"
    assert exc_info.value.message == "No Node runtime."
    assert exc_info.value.remedy == "Install Node 22+."


def test_auth_prepare_translates_node_runtime_error(tmp_path, monkeypatch):
    import playwright.async_api

    def fail_node(**kwargs):
        assert kwargs.get("allow_path") is True
        raise NodeRuntimeError(
            "node_override_invalid", "Bad override.", "Unset PLAYWRIGHT_NODEJS_PATH."
        )

    def forbidden_playwright():
        pytest.fail("async_playwright must not start when ensure_playwright_nodejs fails")

    monkeypatch.setattr(node_runtime, "ensure_playwright_nodejs", fail_node)
    monkeypatch.setattr(playwright.async_api, "async_playwright", forbidden_playwright)

    with pytest.raises(ShowrunError) as exc_info:
        asyncio.run(auth.prepare(tmp_path / "auth", "demo", "http://127.0.0.1:8080/", headless=True))
    assert exc_info.value.code == "node_override_invalid"
    assert exc_info.value.message == "Bad override."
    assert exc_info.value.remedy == "Unset PLAYWRIGHT_NODEJS_PATH."


def test_async_call_sites_offload_node_probe_off_event_loop_thread(tmp_path, monkeypatch):
    seen_threads: list[tuple[str, int]] = []
    loop_thread_ids: dict[str, int] = {}

    def record_thread(label: str):
        def _probe(**kwargs):
            assert kwargs.get("allow_path") is True
            seen_threads.append((label, threading.get_ident()))
            raise NodeRuntimeError("node_missing", "Missing.", "Install Node 22+.")

        return _probe

    async def run_all():
        loop_id = threading.get_ident()

        loop_thread_ids["diagnostics"] = loop_id
        monkeypatch.setattr(node_runtime, "ensure_playwright_nodejs", record_thread("diagnostics"))
        checks = await diagnostics.backend_checks("web")
        assert checks[-1]["error"]["code"] == "node_missing"

        loop_thread_ids["browser"] = loop_id
        monkeypatch.setattr(node_runtime, "ensure_playwright_nodejs", record_thread("browser"))
        target = SimpleNamespace(config={"kind": "url"}, revision=None, ownership={})
        browser = Browser(target, tmp_path, {"width": 1280, "height": 720})
        with pytest.raises(ShowrunError):
            await browser.start("http://127.0.0.1:8080/")

        loop_thread_ids["auth"] = loop_id
        monkeypatch.setattr(node_runtime, "ensure_playwright_nodejs", record_thread("auth"))
        with pytest.raises(ShowrunError):
            await auth.prepare(tmp_path / "auth", "demo", "http://127.0.0.1:8080/", headless=True)

    asyncio.run(run_all())
    assert [label for label, _ in seen_threads] == ["diagnostics", "browser", "auth"]
    for label, tid in seen_threads:
        assert tid != loop_thread_ids[label], f"{label} ran ensure_playwright_nodejs on the event loop thread"
