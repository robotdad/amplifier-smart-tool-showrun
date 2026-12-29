"""Playwright Node.js runtime resolution with trusted host fallback.

Stdlib-only. Ensures Playwright has a runnable Node.js runtime when its bundled
`driver/node(.exe)` binary has been removed by endpoint security policy, without
falling back on broken/non-executable bundled binaries or executing untrusted paths.
"""

from __future__ import annotations

import inspect
import json
import ntpath
import os
import posixpath
import re
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Literal

try:
    import grp
except ImportError:  # pragma: no cover - Windows
    grp = None

MIN_NODE_MAJOR = 22
PROBE_TIMEOUT_SECONDS = 5.0
ENV_VAR_NAME = "PLAYWRIGHT_NODEJS_PATH"
_VERSION_RE = re.compile(
    r"\Av(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\Z",
    re.ASCII,
)
_PROBE_SCRIPT = "JSON.stringify({v:process.version,e:process.execPath})"
_PROBE_ENV_ALLOWLIST = (
    "HOME",
    "USERPROFILE",
    "SYSTEMROOT",
    "WINDIR",
    "LOCALAPPDATA",
    "APPDATA",
    "VOLTA_HOME",
    "NVM_DIR",
    "FNM_DIR",
)

_LOCK = threading.Lock()
_MANAGED_ENV_VALUE: str | None = None
_MANAGED_ENV_OBJ: MutableMapping[str, str] | None = None


@dataclass(frozen=True)
class NodeProbeResult:
    version: str
    exec_path: str


@dataclass(frozen=True)
class NodeResolution:
    source: Literal["bundled", "host_fallback", "override"]
    path: str
    version: str


class NodeRuntimeError(RuntimeError):
    """Structured error raised when Playwright cannot resolve a usable Node.js runtime."""

    def __init__(self, code: str, message: str, remedy: str, *, path: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.remedy = remedy
        self.path = path


def parse_node_version(raw: str) -> tuple[int, int, int] | None:
    """Parse a strict ASCII bounded release Node.js version string (`vMAJOR.MINOR.PATCH`)."""
    if not isinstance(raw, str):
        return None
    match = _VERSION_RE.match(raw)
    if not match:
        return None
    try:
        return (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _has_surrogates(raw: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in raw)


def _make_posix_path(raw: str) -> PurePath:
    return Path(raw) if sys.platform != "win32" else PurePosixPath(raw)


def _default_euid() -> int:
    geteuid = getattr(os, "geteuid", None)
    return geteuid() if callable(geteuid) else -1


def _default_allowed_group_gids() -> frozenset[int]:
    gids = {0}
    if grp is not None:
        for name in ("root", "wheel", "admin"):
            try:
                gids.add(grp.getgrnam(name).gr_gid)
            except KeyError:
                pass
    return frozenset(gids)


def _node_install_hint(platform: str) -> str:
    if platform == "darwin":
        return "On macOS with Homebrew, run `brew install node`."
    if platform == "win32":
        return "On Windows with winget, run `winget install --id OpenJS.NodeJS.LTS --exact`."
    return "Install Node.js 22+ LTS from your Linux distribution or https://nodejs.org/."


def _node_missing_remedy(platform: str, min_major: int) -> str:
    return (
        "Upgrade Showrun (`uv tool upgrade amplifier-smart-tool-showrun`) or reinstall "
        "`playwright>=1.66.1` in this Python environment to restore Playwright's bundled Node.js. "
        f"Alternatively install Node.js {min_major}+ LTS in a standard trusted location "
        f"({_node_install_hint(platform)}) or set `{ENV_VAR_NAME}` to a Node.js {min_major}+ "
        "executable path. Then rerun `showrun doctor --mode web`."
    )


def _node_broken_remedy(platform: str, min_major: int) -> str:
    return (
        "Upgrade or reinstall Showrun (`uv tool upgrade amplifier-smart-tool-showrun`) or "
        "reinstall `playwright>=1.66.1` in this Python environment to repair Playwright's "
        f"bundled Node.js runtime. Alternatively set `{ENV_VAR_NAME}` to a working Node.js "
        f"{min_major}+ executable ({_node_install_hint(platform)}). Then rerun "
        "`showrun doctor --mode web`."
    )


def _node_override_remedy(min_major: int) -> str:
    return (
        f"Unset `{ENV_VAR_NAME}` to use Playwright's bundled Node.js or automatic host fallback, "
        f"or point `{ENV_VAR_NAME}` to a valid, executable Node.js {min_major}+ binary. "
        "Then rerun `showrun doctor --mode web`."
    )


def _playwright_incomplete_remedy() -> str:
    return (
        f"Reinstall Showrun (`playwright>=1.66.1`) in this Python environment ({sys.executable}), "
        "then run `python -m playwright install chromium` and rerun `showrun doctor --mode web`."
    )


def _env_get_ci(env: Mapping[str, str], key: str) -> str | None:
    if key in env:
        return env[key]
    target = key.casefold()
    for k, v in env.items():
        if k.casefold() == target:
            return v
    return None


def _normalize_windows_path(raw: str) -> PureWindowsPath | None:
    if not raw or raw.startswith(("\\\\", "//")):
        return None
    if ".." in PureWindowsPath(raw).parts:
        return None
    normalized = ntpath.normpath(raw)
    if normalized.startswith(("\\\\", "//")):
        return None
    candidate = PureWindowsPath(normalized)
    if not candidate.is_absolute() or not candidate.drive:
        return None
    return candidate


def _win_parts_cf(path: PureWindowsPath) -> tuple[str, ...]:
    return tuple(part.casefold() for part in path.parts)


def _win_is_relative_to(path: PureWindowsPath, root: PureWindowsPath) -> bool:
    p_parts = _win_parts_cf(path)
    r_parts = _win_parts_cf(root)
    return len(p_parts) >= len(r_parts) and p_parts[: len(r_parts)] == r_parts


def _win_in_blocked_dir(
    candidate: PureWindowsPath,
    temp_roots: Sequence[PureWindowsPath],
    cwd_roots: Sequence[PureWindowsPath],
    home_roots: Sequence[PureWindowsPath],
) -> bool:
    for root in temp_roots:
        if _win_is_relative_to(candidate, root):
            return True
    home_cf = {_win_parts_cf(h) for h in home_roots}
    cand_parent_cf = _win_parts_cf(candidate.parent)
    for root in cwd_roots:
        root_cf = _win_parts_cf(root)
        is_drive_root = len(root_cf) == 1
        if is_drive_root or root_cf in home_cf:
            if cand_parent_cf == root_cf:
                return True
        elif _win_is_relative_to(candidate, root):
            return True
    return False


def _posix_is_relative_to(path: PurePosixPath, root: PurePosixPath) -> bool:
    p_parts = path.parts
    r_parts = root.parts
    return len(p_parts) >= len(r_parts) and p_parts[: len(r_parts)] == r_parts


def _posix_in_blocked_dir(
    candidate: PurePosixPath,
    temp_roots: Sequence[PurePosixPath],
    cwd_roots: Sequence[PurePosixPath],
    home_roots: Sequence[PurePosixPath],
) -> bool:
    for root in temp_roots:
        if _posix_is_relative_to(candidate, root):
            return True
    home_set = {h.parts for h in home_roots}
    for root in cwd_roots:
        is_fs_root = len(root.parts) == 1
        if is_fs_root or root.parts in home_set:
            if candidate.parent.parts == root.parts:
                return True
        elif _posix_is_relative_to(candidate, root):
            return True
    return False


def _posix_mode_and_owner_trusted(
    st: os.stat_result,
    allowed_uids: AbstractSet[int],
    allowed_gids: AbstractSet[int],
) -> bool:
    if st.st_uid not in allowed_uids:
        return False
    if st.st_mode & stat.S_IWOTH:
        return False
    if (st.st_mode & stat.S_IWGRP) and st.st_gid not in allowed_gids:
        return False
    return True


def _collect_posix_roots(
    paths: Sequence[str | PurePath],
    resolve_fn: Callable[[PurePath], PurePath],
) -> list[PurePosixPath]:
    result: list[PurePosixPath] = []
    seen: set[tuple[str, ...]] = set()
    for item in paths:
        raw = str(item)
        if not raw or not raw.startswith("/") or "\x00" in raw or _has_surrogates(raw):
            continue
        norm = PurePosixPath(posixpath.normpath(raw))
        if norm.parts not in seen:
            seen.add(norm.parts)
            result.append(norm)
        try:
            resolved_raw = str(resolve_fn(_make_posix_path(str(norm))))
        except (OSError, RuntimeError, ValueError, UnicodeError):
            continue
        if not resolved_raw.startswith("/") or "\x00" in resolved_raw or _has_surrogates(resolved_raw):
            continue
        resolved = PurePosixPath(posixpath.normpath(resolved_raw))
        if resolved.is_absolute() and resolved.parts not in seen:
            seen.add(resolved.parts)
            result.append(resolved)
    return result


def is_trusted_node_path(
    path: str | PurePath,
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | PurePath | None = None,
    home: str | PurePath | None = None,
    temp_dirs: Sequence[str | PurePath] | None = None,
    euid: int | None = None,
    allowed_group_gids: AbstractSet[int] | None = None,
    stat_fn: Callable[[PurePath], os.stat_result] | None = None,
    lstat_fn: Callable[[PurePath], os.stat_result] | None = None,
    access_fn: Callable[[PurePath, int], bool] | None = None,
    resolve_fn: Callable[[PurePath], PurePath] | None = None,
) -> bool:
    """Pre-execution trust check for candidate host Node.js executables.

    Runs strictly before any subprocess probe. Rejects relative paths, temp
    directories, CWD executables, non-regular/non-executable files, and paths
    outside platform trust boundaries.
    """
    raw = str(path) if path is not None else ""
    if not raw or "\x00" in raw or _has_surrogates(raw):
        return False

    eff_platform = sys.platform if platform is None else platform
    eff_env = os.environ if env is None else env
    eff_stat = os.stat if stat_fn is None else stat_fn
    eff_lstat = os.lstat if lstat_fn is None else lstat_fn
    eff_access = os.access if access_fn is None else access_fn

    if eff_platform == "win32":
        return _is_trusted_windows_path(
            raw,
            env=eff_env,
            cwd=cwd,
            home=home,
            temp_dirs=temp_dirs,
            stat_fn=eff_stat,
            access_fn=eff_access,
            resolve_fn=resolve_fn,
        )

    return _is_trusted_posix_path(
        raw,
        env=eff_env,
        cwd=cwd,
        home=home,
        temp_dirs=temp_dirs,
        euid=euid,
        allowed_group_gids=allowed_group_gids,
        stat_fn=eff_stat,
        lstat_fn=eff_lstat,
        access_fn=eff_access,
        resolve_fn=resolve_fn,
    )


def _is_trusted_windows_path(
    raw: str,
    *,
    env: Mapping[str, str],
    cwd: str | PurePath | None,
    home: str | PurePath | None,
    temp_dirs: Sequence[str | PurePath] | None,
    stat_fn: Callable[[PurePath], os.stat_result],
    access_fn: Callable[[PurePath, int], bool],
    resolve_fn: Callable[[PurePath], PurePath] | None,
) -> bool:
    original = _normalize_windows_path(raw)
    if original is None:
        return False

    def _win_resolve(p: PureWindowsPath) -> PureWindowsPath | None:
        if resolve_fn is not None:
            resolved_obj = resolve_fn(p)
            return _normalize_windows_path(str(resolved_obj))
        if sys.platform == "win32":
            return _normalize_windows_path(str(Path(str(p)).resolve(strict=True)))
        return p

    try:
        resolved = _win_resolve(original)
    except (OSError, RuntimeError, ValueError, UnicodeError):
        return False
    if resolved is None or "\x00" in str(resolved) or _has_surrogates(str(resolved)):
        return False

    if resolved.suffix.lower() != ".exe":
        return False

    # Collect temp, cwd, and home roots.
    raw_temps: list[str] = []
    if temp_dirs is not None:
        raw_temps.extend(str(t) for t in temp_dirs)
    else:
        for key in ("TEMP", "TMP"):
            val = _env_get_ci(env, key)
            if val:
                raw_temps.append(val)
        for key in ("SystemRoot", "WINDIR"):
            sysroot = _env_get_ci(env, key)
            if sysroot:
                raw_temps.append(str(PureWindowsPath(sysroot) / "Temp"))
        raw_temps.append(r"C:\Windows\Temp")
        if sys.platform == "win32":
            raw_temps.append(tempfile.gettempdir())
    temp_roots = [p for r in raw_temps if (p := _normalize_windows_path(r)) is not None]

    raw_cwds: list[str] = []
    if cwd is not None:
        raw_cwds.append(str(cwd))
    elif sys.platform == "win32":
        try:
            raw_cwds.append(os.getcwd())
        except OSError:
            pass
    cwd_roots = [p for r in raw_cwds if (p := _normalize_windows_path(r)) is not None]

    raw_homes: list[str] = []
    if home is not None:
        raw_homes.append(str(home))
    else:
        userprofile = _env_get_ci(env, "USERPROFILE")
        if userprofile:
            raw_homes.append(userprofile)
    home_roots = [p for r in raw_homes if (p := _normalize_windows_path(r)) is not None]

    for candidate in (original, resolved):
        if _win_in_blocked_dir(candidate, temp_roots, cwd_roots, home_roots):
            return False

    # Trusted Windows roots: ONLY %ProgramFiles%, %ProgramFiles(x86)%, and %USERPROFILE%
    # (never %SystemRoot%, which contains writable directories like C:\Windows\Temp and C:\Windows\Tasks).
    allowed_roots: list[PureWindowsPath] = []
    for key in ("ProgramFiles", "ProgramFiles(x86)", "USERPROFILE"):
        val = _env_get_ci(env, key)
        if val:
            root = _normalize_windows_path(val)
            if root is not None:
                allowed_roots.append(root)
    if not allowed_roots:
        return False

    for candidate in (original, resolved):
        if not any(_win_is_relative_to(candidate, root) for root in allowed_roots):
            return False

    try:
        st = stat_fn(resolved)
    except (OSError, ValueError, UnicodeError):
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    try:
        if not access_fn(resolved, os.X_OK):
            return False
    except (OSError, ValueError, UnicodeError):
        return False
    return True


def _is_trusted_posix_path(
    raw: str,
    *,
    env: Mapping[str, str],
    cwd: str | PurePath | None,
    home: str | PurePath | None,
    temp_dirs: Sequence[str | PurePath] | None,
    euid: int | None,
    allowed_group_gids: AbstractSet[int] | None,
    stat_fn: Callable[[PurePath], os.stat_result],
    lstat_fn: Callable[[PurePath], os.stat_result],
    access_fn: Callable[[PurePath, int], bool],
    resolve_fn: Callable[[PurePath], PurePath] | None,
) -> bool:
    if not raw.startswith("/") or ".." in PurePosixPath(raw).parts:
        return False
    original = PurePosixPath(posixpath.normpath(raw))
    if not original.is_absolute():
        return False

    def _posix_resolve(p: PurePath) -> PurePath:
        if resolve_fn is not None:
            return resolve_fn(p)
        if sys.platform != "win32":
            return Path(str(p)).resolve(strict=True)
        return PurePosixPath(posixpath.normpath(str(p)))

    eff_euid = _default_euid() if euid is None else euid
    allowed_uids = {0, eff_euid} if eff_euid >= 0 else {0}
    allowed_gids = _default_allowed_group_gids() if allowed_group_gids is None else allowed_group_gids

    # Check symlink ownership if the original entry is a symlink (symlinks have 0o777 mode on Linux).
    try:
        lst = lstat_fn(_make_posix_path(str(original)))
    except (OSError, ValueError, UnicodeError):
        return False
    if stat.S_ISLNK(lst.st_mode) and lst.st_uid not in allowed_uids:
        return False

    try:
        resolved_raw = str(_posix_resolve(_make_posix_path(str(original))))
    except (OSError, RuntimeError, ValueError, UnicodeError):
        return False
    if (
        not resolved_raw.startswith("/")
        or "\x00" in resolved_raw
        or _has_surrogates(resolved_raw)
        or ".." in PurePosixPath(resolved_raw).parts
    ):
        return False
    resolved = PurePosixPath(posixpath.normpath(resolved_raw))
    if not resolved.is_absolute():
        return False

    # Build temp, cwd, and home root sets (both raw and symlink-resolved forms).
    raw_temps: list[str | PurePath] = []
    if temp_dirs is not None:
        raw_temps.extend(temp_dirs)
    else:
        raw_temps.extend(["/tmp", "/var/tmp"])
        if sys.platform != "win32":
            raw_temps.append(tempfile.gettempdir())
        for key in ("TMPDIR", "TEMP", "TMP"):
            val = env.get(key)
            if val:
                raw_temps.append(val)
    temp_roots = _collect_posix_roots(raw_temps, _posix_resolve)

    raw_cwds: list[str | PurePath] = []
    if cwd is not None:
        raw_cwds.append(cwd)
    elif sys.platform != "win32":
        try:
            raw_cwds.append(os.getcwd())
        except OSError:
            pass
    cwd_roots = _collect_posix_roots(raw_cwds, _posix_resolve)

    raw_homes: list[str | PurePath] = []
    if home is not None:
        raw_homes.append(home)
    else:
        env_home = env.get("HOME")
        if env_home:
            raw_homes.append(env_home)
    home_roots = _collect_posix_roots(raw_homes, _posix_resolve)

    for candidate in (original, resolved):
        if _posix_in_blocked_dir(candidate, temp_roots, cwd_roots, home_roots):
            return False

    # Verify resolved target is a trusted, regular, executable file.
    resolved_path = _make_posix_path(str(resolved))
    try:
        st = stat_fn(resolved_path)
    except (OSError, ValueError, UnicodeError):
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    if not (st.st_mode & 0o111):
        return False
    try:
        if not access_fn(resolved_path, os.X_OK):
            return False
    except (OSError, ValueError, UnicodeError):
        return False
    if not _posix_mode_and_owner_trusted(st, allowed_uids, allowed_gids):
        return False

    # Verify every ancestor directory of both the resolved path and the original path.
    checked_dirs: set[PurePosixPath] = set()
    for base in (resolved, original):
        for ancestor in base.parents:
            if ancestor in checked_dirs:
                continue
            checked_dirs.add(ancestor)
            try:
                dst = stat_fn(_make_posix_path(str(ancestor)))
            except (OSError, ValueError, UnicodeError):
                return False
            if not stat.S_ISDIR(dst.st_mode):
                return False
            if not _posix_mode_and_owner_trusted(dst, allowed_uids, allowed_gids):
                return False
    return True


def probe_node(
    path: str | PurePath,
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = PROBE_TIMEOUT_SECONDS,
    run_fn: Callable[..., subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]] | None = None,
) -> NodeProbeResult | None:
    """Query a Node.js executable for its version and real execPath in a hardened subprocess."""
    eff_platform = sys.platform if platform is None else platform
    eff_env = os.environ if env is None else env
    eff_run = subprocess.run if run_fn is None else run_fn

    if eff_platform == "win32":
        minimal_env = {
            k: val
            for k in _PROBE_ENV_ALLOWLIST
            if (val := _env_get_ci(eff_env, k))
        }
        neutral_cwd = _env_get_ci(eff_env, "SystemRoot") or str(PureWindowsPath(str(path)).anchor) or "C:\\"
    else:
        minimal_env = {k: eff_env[k] for k in _PROBE_ENV_ALLOWLIST if k in eff_env and eff_env[k]}
        neutral_cwd = "/"

    kwargs: dict[str, object] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "cwd": neutral_cwd,
        "env": minimal_env,
        "shell": False,
    }
    if eff_platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    try:
        completed = eff_run([str(path), "-p", _PROBE_SCRIPT], **kwargs)
    except (OSError, subprocess.SubprocessError, ValueError, UnicodeError):
        return None
    if completed.returncode != 0:
        return None
    raw_stdout = completed.stdout
    if isinstance(raw_stdout, bytes):
        raw_out = raw_stdout.decode("utf-8", errors="replace").strip()
    elif isinstance(raw_stdout, str):
        raw_out = raw_stdout.strip()
    else:
        return None
    if not raw_out:
        return None
    try:
        payload = json.loads(raw_out)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    version = payload.get("v")
    exec_path = payload.get("e")
    if not isinstance(version, str) or not isinstance(exec_path, str) or not version or not exec_path:
        return None
    return NodeProbeResult(version=version, exec_path=exec_path)


def _safe_glob(base: Path, pattern: str) -> list[Path]:
    try:
        if not base.is_dir():
            return []
        return sorted(base.glob(pattern))
    except OSError:
        return []


def _fixed_node_candidates(
    platform: str,
    env: Mapping[str, str],
    home: str | PurePath | None,
) -> list[PurePath]:
    candidates: list[PurePath] = []
    if platform == "win32":
        for key in ("ProgramFiles", "ProgramFiles(x86)"):
            val = _env_get_ci(env, key)
            if val:
                candidates.append(PureWindowsPath(val) / "nodejs" / "node.exe")
        user_home = str(home) if home is not None else (_env_get_ci(env, "USERPROFILE") or "")
        if user_home:
            u = PureWindowsPath(user_home)
            candidates.append(u / "AppData" / "Local" / "Programs" / "nodejs" / "node.exe")
            candidates.append(u / ".volta" / "bin" / "node.exe")
            candidates.append(u / "scoop" / "apps" / "nodejs" / "current" / "node.exe")
            candidates.append(u / "scoop" / "apps" / "nodejs-lts" / "current" / "node.exe")
            candidates.append(u / "scoop" / "shims" / "node.exe")
            if sys.platform == "win32":
                uh = Path(user_home)
                candidates.extend(_safe_glob(uh / "AppData" / "Roaming" / "nvm", "*/node.exe"))
                candidates.extend(
                    _safe_glob(uh / "AppData" / "Roaming" / "fnm" / "node-versions", "*/installation/node.exe")
                )
                candidates.extend(
                    _safe_glob(uh / "AppData" / "Local" / "fnm" / "node-versions", "*/installation/node.exe")
                )
                candidates.extend(_safe_glob(uh / ".volta" / "tools" / "image" / "node", "*/node.exe"))
        return candidates

    if platform == "darwin":
        candidates.extend([
            _make_posix_path("/opt/homebrew/bin/node"),
            _make_posix_path("/opt/homebrew/opt/node/bin/node"),
        ])
        if sys.platform != "win32":
            candidates.extend(_safe_glob(Path("/opt/homebrew/opt"), "node@*/bin/node"))
        candidates.extend([
            _make_posix_path("/usr/local/bin/node"),
            _make_posix_path("/usr/local/opt/node/bin/node"),
        ])
        if sys.platform != "win32":
            candidates.extend(_safe_glob(Path("/usr/local/opt"), "node@*/bin/node"))
        candidates.append(_make_posix_path("/usr/bin/node"))
    else:
        candidates.extend([
            _make_posix_path("/usr/local/bin/node"),
            _make_posix_path("/usr/bin/node"),
            _make_posix_path("/snap/bin/node"),
            _make_posix_path("/home/linuxbrew/.linuxbrew/bin/node"),
        ])

    user_home_str = str(home) if home is not None else env.get("HOME", "")
    if user_home_str and user_home_str.startswith("/"):
        uh_pure = _make_posix_path(user_home_str)
        if sys.platform != "win32":
            uh = Path(user_home_str)
            candidates.extend(_safe_glob(uh / ".nvm" / "versions" / "node", "*/bin/node"))
            candidates.extend(_safe_glob(uh / ".fnm" / "node-versions", "*/installation/bin/node"))
            if platform == "darwin":
                candidates.extend(
                    _safe_glob(
                        uh / "Library" / "Application Support" / "fnm" / "node-versions",
                        "*/installation/bin/node",
                    )
                )
            candidates.extend(_safe_glob(uh / ".local" / "share" / "fnm" / "node-versions", "*/installation/bin/node"))
            candidates.append(uh / ".volta" / "bin" / "node")
            candidates.extend(_safe_glob(uh / ".volta" / "tools" / "image" / "node", "*/bin/node"))
            candidates.extend(_safe_glob(uh / ".asdf" / "installs" / "nodejs", "*/bin/node"))
            candidates.extend(_safe_glob(uh / ".local" / "share" / "mise" / "installs" / "node", "*/bin/node"))
            candidates.extend(_safe_glob(uh / ".nodenv" / "versions", "*/bin/node"))
            candidates.append(uh / ".local" / "bin" / "node")
        else:
            candidates.append(uh_pure / ".volta" / "bin" / "node")
            candidates.append(uh_pure / ".local" / "bin" / "node")

    return candidates


def _path_env_candidates(platform: str, env: Mapping[str, str]) -> list[PurePath]:
    raw_path = _env_get_ci(env, "PATH") if platform == "win32" else env.get("PATH")
    if not raw_path:
        return []
    sep = ";" if platform == "win32" else ":"
    exe_name = "node.exe" if platform == "win32" else "node"
    candidates: list[PurePath] = []
    for entry in raw_path.split(sep):
        entry = entry.strip() if platform == "win32" else entry
        if not entry:
            continue
        if platform == "win32":
            normalized = _normalize_windows_path(entry)
            if normalized is not None:
                candidates.append(normalized / exe_name)
        else:
            if entry.startswith("/") and ".." not in PurePosixPath(entry).parts:
                candidates.append(PurePosixPath(posixpath.normpath(entry)) / exe_name)
    return candidates


def discover_host_node(
    *,
    allow_path: bool = True,
    min_major: int = MIN_NODE_MAJOR,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    cwd: str | PurePath | None = None,
    home: str | PurePath | None = None,
    temp_dirs: Sequence[str | PurePath] | None = None,
    euid: int | None = None,
    allowed_group_gids: AbstractSet[int] | None = None,
    stat_fn: Callable[[PurePath], os.stat_result] | None = None,
    lstat_fn: Callable[[PurePath], os.stat_result] | None = None,
    access_fn: Callable[[PurePath, int], bool] | None = None,
    resolve_fn: Callable[[PurePath], PurePath] | None = None,
    probe_fn: Callable[[PurePath], NodeProbeResult | None] | None = None,
    fixed_candidates: Sequence[str | PurePath] | None = None,
) -> tuple[str, str] | None:
    """Find the highest compliant, trusted host Node.js binary (`(exec_path, version)`)."""
    eff_platform = sys.platform if platform is None else platform
    eff_env = os.environ if env is None else env
    eff_euid = _default_euid() if (euid is None and eff_platform != "win32") else (euid if euid is not None else -1)
    eff_probe = (
        (lambda p: probe_node(p, platform=eff_platform, env=eff_env))
        if probe_fn is None
        else probe_fn
    )

    candidates: list[PurePath] = []
    if fixed_candidates is not None:
        for item in fixed_candidates:
            candidates.append(
                PureWindowsPath(str(item)) if eff_platform == "win32" else _make_posix_path(str(item))
            )
    else:
        candidates.extend(_fixed_node_candidates(eff_platform, eff_env, home))

    # Interactive CLI profile may search validated absolute PATH entries, but never when running as root.
    effective_allow_path = allow_path and not (eff_platform != "win32" and eff_euid == 0)
    if effective_allow_path:
        candidates.extend(_path_env_candidates(eff_platform, eff_env))

    def _trust(target: str | PurePath) -> bool:
        return is_trusted_node_path(
            target,
            platform=eff_platform,
            env=eff_env,
            cwd=cwd,
            home=home,
            temp_dirs=temp_dirs,
            euid=eff_euid,
            allowed_group_gids=allowed_group_gids,
            stat_fn=stat_fn,
            lstat_fn=lstat_fn,
            access_fn=access_fn,
            resolve_fn=resolve_fn,
        )

    def _dedup_key(candidate: PurePath) -> str:
        try:
            if resolve_fn is not None:
                resolved = str(resolve_fn(candidate))
            elif eff_platform == "win32" and sys.platform != "win32":
                resolved = str(candidate)
            elif eff_platform != "win32" and sys.platform == "win32":
                resolved = str(candidate)
            else:
                resolved = str(Path(str(candidate)).resolve(strict=True))
        except (OSError, RuntimeError, ValueError, UnicodeError):
            resolved = str(candidate)
        if eff_platform == "win32":
            return ntpath.normpath(resolved).casefold()
        return posixpath.normpath(resolved)

    best: tuple[tuple[int, int, int], int, str, str] | None = None
    seen: set[str] = set()

    for index, candidate in enumerate(candidates):
        try:
            if not _trust(candidate):
                continue
            key = _dedup_key(candidate)
            if key in seen:
                continue
            seen.add(key)

            probed = eff_probe(candidate)
            if probed is None:
                continue
            parsed = parse_node_version(probed.version)
            if parsed is None or parsed[0] < min_major:
                continue
            # Re-check execPath after probe to see through shims (e.g. volta/asdf/mise).
            if not _trust(probed.exec_path):
                continue
        except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
            continue

        if best is None or parsed > best[0]:
            best = (parsed, index, probed.exec_path, probed.version)

    if best is None:
        return None
    return (best[2], best[3])


def _default_driver_dir() -> Path:
    try:
        import playwright
    except ImportError as exc:
        raise NodeRuntimeError(
            "playwright_incomplete",
            "Playwright is not installed in this Python environment.",
            _playwright_incomplete_remedy(),
        ) from exc
    return Path(inspect.getfile(playwright)).parent / "driver"


def _is_executable_regular_file(
    path: PurePath,
    *,
    platform: str,
    stat_fn: Callable[[PurePath], os.stat_result],
    access_fn: Callable[[PurePath, int], bool],
) -> bool:
    raw = str(path)
    if not raw or "\x00" in raw or _has_surrogates(raw):
        return False
    try:
        st = stat_fn(path)
    except (OSError, ValueError, UnicodeError):
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    if platform == "win32":
        if path.suffix.lower() != ".exe":
            return False
    else:
        if not (st.st_mode & 0o111):
            return False
    try:
        return bool(access_fn(path, os.X_OK))
    except (OSError, ValueError, UnicodeError):
        return False


def _set_managed_env(target_env: MutableMapping[str, str], value: str) -> None:
    global _MANAGED_ENV_VALUE, _MANAGED_ENV_OBJ
    target_env[ENV_VAR_NAME] = value
    _MANAGED_ENV_VALUE = value
    _MANAGED_ENV_OBJ = target_env


def _clear_managed_env(target_env: MutableMapping[str, str], *, pop_env: bool = True) -> None:
    global _MANAGED_ENV_VALUE, _MANAGED_ENV_OBJ
    if pop_env:
        target_env.pop(ENV_VAR_NAME, None)
    _MANAGED_ENV_VALUE = None
    _MANAGED_ENV_OBJ = None


def _is_managed_env_value(target_env: Mapping[str, str], current: str | None) -> bool:
    if not current or _MANAGED_ENV_VALUE is None or current != _MANAGED_ENV_VALUE:
        return False
    if _MANAGED_ENV_OBJ is None:
        return target_env is os.environ
    return target_env is _MANAGED_ENV_OBJ


def ensure_playwright_nodejs(
    *,
    allow_path: bool = True,
    min_major: int = MIN_NODE_MAJOR,
    driver_dir: str | PurePath | None = None,
    env: MutableMapping[str, str] | None = None,
    platform: str | None = None,
    cwd: str | PurePath | None = None,
    home: str | PurePath | None = None,
    temp_dirs: Sequence[str | PurePath] | None = None,
    euid: int | None = None,
    allowed_group_gids: AbstractSet[int] | None = None,
    stat_fn: Callable[[PurePath], os.stat_result] | None = None,
    lstat_fn: Callable[[PurePath], os.stat_result] | None = None,
    access_fn: Callable[[PurePath, int], bool] | None = None,
    resolve_fn: Callable[[PurePath], PurePath] | None = None,
    probe_fn: Callable[[PurePath], NodeProbeResult | None] | None = None,
    fixed_candidates: Sequence[str | PurePath] | None = None,
) -> NodeResolution:
    """Ensure Playwright has a working Node.js runtime, falling back only when bundled Node is absent."""
    eff_platform = sys.platform if platform is None else platform
    target_env = os.environ if env is None else env
    eff_stat = os.stat if stat_fn is None else stat_fn
    eff_lstat = os.lstat if lstat_fn is None else lstat_fn
    eff_access = os.access if access_fn is None else access_fn
    eff_probe = (
        (lambda p: probe_node(p, platform=eff_platform, env=target_env))
        if probe_fn is None
        else probe_fn
    )

    with _LOCK:
        # 1. Verify Playwright driver package and cli.js exist.
        if driver_dir is None:
            resolved_driver_dir: PurePath = _default_driver_dir()
        else:
            resolved_driver_dir = (
                PureWindowsPath(str(driver_dir))
                if eff_platform == "win32"
                else _make_posix_path(str(driver_dir))
            )

        cli_js = resolved_driver_dir / "package" / "cli.js"
        try:
            cli_stat = eff_stat(cli_js)
        except (OSError, ValueError, UnicodeError):
            raise NodeRuntimeError(
                "playwright_incomplete",
                f"Playwright driver script is missing: {cli_js}",
                _playwright_incomplete_remedy(),
                path=str(cli_js),
            ) from None
        if not stat.S_ISREG(cli_stat.st_mode):
            raise NodeRuntimeError(
                "playwright_incomplete",
                f"Playwright driver script is not a regular file: {cli_js}",
                _playwright_incomplete_remedy(),
                path=str(cli_js),
            )

        # 2. Check PLAYWRIGHT_NODEJS_PATH (distinguishing unset vs empty/blank vs managed fallback).
        current_env = target_env[ENV_VAR_NAME] if ENV_VAR_NAME in target_env else None
        is_managed = _is_managed_env_value(target_env, current_env)

        if current_env is not None and not is_managed:
            override_raw = current_env
            if not override_raw.strip():
                raise NodeRuntimeError(
                    "node_override_invalid",
                    f"{ENV_VAR_NAME} is set to an empty or blank value.",
                    _node_override_remedy(min_major),
                    path=override_raw,
                )
            override_path: PurePath = (
                PureWindowsPath(override_raw) if eff_platform == "win32" else _make_posix_path(override_raw)
            )
            if not _is_executable_regular_file(
                override_path, platform=eff_platform, stat_fn=eff_stat, access_fn=eff_access
            ):
                raise NodeRuntimeError(
                    "node_override_invalid",
                    f"{ENV_VAR_NAME} does not point to an executable Node.js binary: {override_raw}",
                    _node_override_remedy(min_major),
                    path=override_raw,
                )
            try:
                probed = eff_probe(override_path)
            except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
                probed = None
            if probed is None or not probed.version:
                raise NodeRuntimeError(
                    "node_override_invalid",
                    f"{ENV_VAR_NAME} could not run as Node.js: {override_raw}",
                    _node_override_remedy(min_major),
                    path=override_raw,
                )
            parsed_override = parse_node_version(probed.version)
            if parsed_override is None or parsed_override[0] < min_major:
                raise NodeRuntimeError(
                    "node_override_invalid",
                    (
                        f"{ENV_VAR_NAME} resolved to unsupported Node.js version {probed.version!r} "
                        f"(requires Node.js {min_major}+ release): {override_raw}"
                    ),
                    _node_override_remedy(min_major),
                    path=override_raw,
                )
            if _MANAGED_ENV_OBJ is target_env:
                _clear_managed_env(target_env, pop_env=False)
            return NodeResolution(source="override", path=str(override_path), version=probed.version)

        # 3. Check Playwright's bundled driver/node(.exe). Fallback ONLY when genuinely absent.
        bundled_name = "node.exe" if eff_platform == "win32" else "node"
        bundled_node = resolved_driver_dir / bundled_name
        bundled_absent = False
        try:
            eff_lstat(bundled_node)
        except FileNotFoundError:
            bundled_absent = True
        except (OSError, ValueError, UnicodeError):
            raise NodeRuntimeError(
                "node_broken",
                f"Playwright's bundled Node.js runtime could not be inspected: {bundled_node}",
                _node_broken_remedy(eff_platform, min_major),
                path=str(bundled_node),
            ) from None

        if not bundled_absent:
            if not _is_executable_regular_file(
                bundled_node, platform=eff_platform, stat_fn=eff_stat, access_fn=eff_access
            ):
                raise NodeRuntimeError(
                    "node_broken",
                    f"Playwright's bundled Node.js runtime is present but not executable: {bundled_node}",
                    _node_broken_remedy(eff_platform, min_major),
                    path=str(bundled_node),
                )
            try:
                probed = eff_probe(bundled_node)
            except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
                probed = None
            if probed is None or not probed.version:
                raise NodeRuntimeError(
                    "node_broken",
                    f"Playwright's bundled Node.js runtime failed to start: {bundled_node}",
                    _node_broken_remedy(eff_platform, min_major),
                    path=str(bundled_node),
                )
            parsed_bundled = parse_node_version(probed.version)
            if parsed_bundled is None or parsed_bundled[0] < min_major:
                raise NodeRuntimeError(
                    "node_broken",
                    (
                        f"Playwright's bundled Node.js runtime reported unsupported Node.js version "
                        f"{probed.version!r} (requires Node.js {min_major}+ release): {bundled_node}"
                    ),
                    _node_broken_remedy(eff_platform, min_major),
                    path=str(bundled_node),
                )
            if is_managed:
                _clear_managed_env(target_env, pop_env=True)
            return NodeResolution(source="bundled", path=str(bundled_node), version=probed.version)

        # 4. Bundled Node is genuinely absent: validate previously managed fallback or discover host Node.
        if is_managed and current_env:
            managed_path: PurePath = (
                PureWindowsPath(current_env)
                if eff_platform == "win32"
                else _make_posix_path(current_env)
            )
            eff_euid = (
                _default_euid()
                if (euid is None and eff_platform != "win32")
                else (euid if euid is not None else -1)
            )
            try:
                if is_trusted_node_path(
                    managed_path,
                    platform=eff_platform,
                    env=target_env,
                    cwd=cwd,
                    home=home,
                    temp_dirs=temp_dirs,
                    euid=eff_euid,
                    allowed_group_gids=allowed_group_gids,
                    stat_fn=eff_stat,
                    lstat_fn=eff_lstat,
                    access_fn=eff_access,
                    resolve_fn=resolve_fn,
                ):
                    probed = eff_probe(managed_path)
                    if probed is not None:
                        parsed = parse_node_version(probed.version)
                        if (
                            parsed is not None
                            and parsed[0] >= min_major
                            and is_trusted_node_path(
                                probed.exec_path,
                                platform=eff_platform,
                                env=target_env,
                                cwd=cwd,
                                home=home,
                                temp_dirs=temp_dirs,
                                euid=eff_euid,
                                allowed_group_gids=allowed_group_gids,
                                stat_fn=eff_stat,
                                lstat_fn=eff_lstat,
                                access_fn=eff_access,
                                resolve_fn=resolve_fn,
                            )
                        ):
                            _set_managed_env(target_env, probed.exec_path)
                            return NodeResolution(
                                source="host_fallback",
                                path=probed.exec_path,
                                version=probed.version,
                            )
            except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
                pass
            _clear_managed_env(target_env, pop_env=True)

        discovered = discover_host_node(
            allow_path=allow_path,
            min_major=min_major,
            env=target_env,
            platform=eff_platform,
            cwd=cwd,
            home=home,
            temp_dirs=temp_dirs,
            euid=euid,
            allowed_group_gids=allowed_group_gids,
            stat_fn=eff_stat,
            lstat_fn=eff_lstat,
            access_fn=eff_access,
            resolve_fn=resolve_fn,
            probe_fn=eff_probe,
            fixed_candidates=fixed_candidates,
        )
        if discovered is None:
            raise NodeRuntimeError(
                "node_missing",
                (
                    f"Playwright's bundled Node.js runtime is missing ({bundled_node}) and no "
                    f"trusted host Node.js {min_major}+ executable was found."
                ),
                _node_missing_remedy(eff_platform, min_major),
                path=str(bundled_node),
            )

        chosen_path, chosen_version = discovered
        _set_managed_env(target_env, chosen_path)
        return NodeResolution(source="host_fallback", path=chosen_path, version=chosen_version)
