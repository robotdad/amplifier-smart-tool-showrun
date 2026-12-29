"""Hermetic tests for Playwright Node.js runtime resolution and Showrun integration."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import threading
from pathlib import Path, PurePath, PureWindowsPath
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
        p = Path(path)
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
        p = Path(path)
        for parent in reversed(p.parents):
            sp = str(parent)
            if sp not in self.entries:
                self.entries[sp] = _stat_result(stat.S_IFDIR | 0o755, uid=0, gid=0)
        self.entries[str(p)] = _stat_result(stat.S_IFREG | mode, uid=uid, gid=gid)
        if executable is not None:
            self.executable_override[str(p)] = executable

    def add_symlink(self, path: str, target: str, *, uid: int = 0) -> None:
        p = Path(path)
        for parent in reversed(p.parents):
            sp = str(parent)
            if sp not in self.entries:
                self.entries[sp] = _stat_result(stat.S_IFDIR | 0o755, uid=0, gid=0)
        self.symlinks[str(p)] = (target, uid)

    def resolve(self, path: PurePath) -> Path:
        cur = str(path)
        seen: set[str] = set()
        while cur in self.symlinks:
            if cur in seen:
                raise RuntimeError("symlink loop")
            seen.add(cur)
            cur = self.symlinks[cur][0]
        if cur not in self.entries:
            raise FileNotFoundError(cur)
        return Path(cur)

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
        ("v22.0.0", (22, 0, 0)),
        ("v22.14.3", (22, 14, 3)),
        ("v24.1.0", (24, 1, 0)),
        ("v26.15.1", (26, 15, 1)),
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
        "/opt/world_dir/node",
        "/opt/staff_writable/node",
        "/opt/other_owner/node",
        "/opt/other_dir/node",
        "/opt/nonexec/node",
        "/opt/dir_as_node/node",
        "/opt/bad_link/node",
        "/tmp/link_to_usr_node",
        "/opt/foreign_link/node",
    ):
        assert is_trusted_node_path(bad, **fs.kwargs()) is False, bad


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
        r"C:\Windows\System32\node.exe",
        r"C:\Users\dev\AppData\Local\Programs\nodejs\node.exe",
    ):
        assert is_trusted_node_path(good, **kw) is True, good

    for bad in (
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
    assert win_kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    assert "NODE_OPTIONS" not in win_kwargs["env"]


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
    fs.add_file("/venv/playwright/driver/node", mode=0o755, uid=501)
    with pytest.raises(NodeRuntimeError) as exc_info2:
        ensure_playwright_nodejs(
            driver_dir="/venv/playwright/driver",
            env=env,
            fixed_candidates=["/opt/homebrew/bin/node"],
            probe_fn=lambda p: None if "driver/node" in str(p) else NodeProbeResult("v22.14.0", str(p)),
            **fs.kwargs(),
        )
    assert exc_info2.value.code == "node_broken"


def test_ensure_user_override_valid_and_stale_invalid():
    fs = FakePosixFS(euid=501)
    fs.add_file("/venv/playwright/driver/package/cli.js", mode=0o644, uid=501)
    fs.add_file("/custom/node", mode=0o755, uid=501)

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

    # Blank user-supplied override -> node_override_invalid
    blank_env = {ENV_VAR_NAME: "   "}
    with pytest.raises(NodeRuntimeError) as exc_blank:
        ensure_playwright_nodejs(
            driver_dir="/venv/playwright/driver",
            env=blank_env,
            fixed_candidates=[],
            probe_fn=lambda p: NodeProbeResult("v22.10.0", str(p)),
            **fs.kwargs(),
        )
    assert exc_blank.value.code == "node_override_invalid"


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

    def worker():
        try:
            results.append(
                ensure_playwright_nodejs(
                    driver_dir="/venv/playwright/driver",
                    env=env,
                    fixed_candidates=["/opt/homebrew/bin/node"],
                    probe_fn=lambda p: NodeProbeResult("v22.14.0", str(p)),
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
