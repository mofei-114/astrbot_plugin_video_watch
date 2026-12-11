"""Unified single-instance Patchright + Edge browser manager for Douyin XHR and DM.

Enhancements for `astrbot_plugin_video_watch`:
- `capture_login_qr_bytes() -> tuple[bytes | None, DmLoginResult]` for zero-temp-file WebUI QR display
- `logout()` clearing Douyin cookies & resetting `is_logged_in=False` cleanly
- `check_login_session(launch_if_needed=...)` cold-start recovery without auto-launching on fresh installs
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import hashlib
import inspect
import io
import json
import ntpath
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ...models import DmLoginResult, HealthStatus, WatchConfig
from ...network import resolve_httpx_proxy_kwargs, resolve_playwright_proxy
from ..base import BrowserUnavailableError, CaptchaError

import httpx
from astrbot.api import logger

DOUYIN_HOME_URL = "https://www.douyin.com/"
DOUYIN_CHAT_URL = "https://www.douyin.com/chat"
DOUYIN_SELF_PROFILE_API_URL = (
    "https://www.douyin.com/aweme/v1/web/user/profile/self/"
    "?device_platform=webapp&aid=6383&channel=channel_pc_web"
)
DOUYIN_CREATOR_USER_INFO_URL = "https://creator.douyin.com/web/api/media/user/info/"
_DOUYIN_PROBE_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0"
)
TRUST_LOGIN_CANCEL_SEL = "button.trust-login-dialog-button-cancel"

CAPTCHA_DOM_SELECTORS: tuple[str, ...] = (
    'iframe[src*="captcha"]',
    'iframe[src*="verifycenter"]',
    'div[class*="captcha"]',
    'div[id*="captcha"]',
    'div[class*="captcha_verify"]',
    'div[class*="verify-bar"]',
    'div[class*="secsdk"]',
)

_STRICT_QR_IMAGE_SELECTORS: tuple[str, ...] = (
    'img[alt*="二维码"]',
    'img[aria-label*="二维码"]',
    '[class*="qrcode"] img',
    '[class*="QrCode"] img',
    '[class*="login"] img[src^="data:image"]',
    '[id*="login"] img[src^="data:image"]',
    'img[src*="qrcode"]',
    'canvas[class*="qrcode"]',
    '[class*="qrcode"] canvas',
    '[class*="QrCode"] canvas',
)

_BROAD_QR_CONTAINER_SELECTORS: tuple[str, ...] = (
    'div[class*="qrcode"]',
    'div[class*="QrCode"]',
    'div[class*="login-modal"]',
    'div[class*="web-login"]',
    "#login-pannel",
)

QR_CONTAINER_SELECTORS: tuple[str, ...] = (
    _STRICT_QR_IMAGE_SELECTORS + _BROAD_QR_CONTAINER_SELECTORS
)

_LOGIN_TRIGGER_SELECTORS: tuple[str, ...] = (
    'button:has-text("登录")',
    '[data-e2e="login-button"]',
    'header button:has-text("登录")',
    '#login-pannel button',
    '[class*="login-btn"]',
)

_QR_TAB_SELECTORS: tuple[str, ...] = (
    'text="扫码登录"',
    'text="抖音扫码"',
    'text="抖音App扫码"',
    '[aria-label*="扫码"]',
    '[aria-label*="二维码"]',
    '[class*="qrcode-tab"]',
    '[class*="scan-login"]',
)

_CAPTCHA_URL_HINTS: tuple[str, ...] = (
    "verifycenter",
    "captcha",
    "secsdk",
    "baxia",
    "ttwid_verify",
    "rmc.bytedance.com/verify",
)

_DATA_URI_IMAGE_RE = re.compile(
    r"^data:image/(png|jpe?g|webp);base64,(.+)$",
    re.IGNORECASE | re.DOTALL,
)

DEFAULT_BROWSER_ARGS: tuple[str, ...] = (
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-infobars",
    "--mute-audio",
)

FRIENDLY_BROWSER_NOT_FOUND_MSG = (
    "未在本机找到可用的 Chromium 浏览器（已依次尝试 Edge / Chrome / 内置 Chromium）。"
    "请安装 Microsoft Edge 或 Chrome，或运行 patchright install chromium 后重试；"
    "也可直接使用下方「应急导入」粘贴抖音网页登录凭证。"
)

_MISSING_BROWSER_MARKERS: tuple[str, ...] = (
    "is not found",
    "doesn't exist",
    "does not exist",
    "not installed",
    "failed to find",
    "no such file",
    "cannot find the file",
    "chromium distribution",
    "browser distribution",
    "enoent",
)

_DISPLAY_ERROR_MARKERS: tuple[str, ...] = (
    "missing x server",
    "$display",
    "cannot open display",
    "unable to open x display",
    "ozone",
    "xvfb",
    "no display",
)

_PROFILE_LOCK_MARKERS: tuple[str, ...] = (
    "processsingleton",
    "profile appears to be in use",
    "singletonlock",
    "profile in use",
)

_STALE_PROFILE_LOCK_FILES: tuple[str, ...] = (
    "SingletonLock",
    "SingletonSocket",
    "SingletonCookie",
)

_SAMESITE_MAP: dict[str, str] = {
    "strict": "Strict",
    "lax": "Lax",
    "none": "None",
    "no_restriction": "None",
    "unspecified": "Lax",
}


def _parse_cookies_fallback(raw_cookie_str: str) -> list[dict[str, Any]]:
    """Fallback parser (JSON / Netscape / simple cURL / `k=v`) if `cookie_import` is unavailable."""
    text = (raw_cookie_str or "").strip()
    if not text:
        return []

    parsed_list: list[dict[str, Any]] = []
    if text.startswith("[") or text.startswith("{"):
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError:
            decoded = None
        if isinstance(decoded, Mapping) and isinstance(decoded.get("cookies"), list):
            decoded = decoded["cookies"]
        if isinstance(decoded, list):
            for entry in decoded:
                if not isinstance(entry, Mapping):
                    continue
                name = str(entry.get("name") or "").strip()
                if not name:
                    continue
                value = str(entry.get("value") if entry.get("value") is not None else "")
                domain = str(entry.get("domain") or ".douyin.com").strip() or ".douyin.com"
                path = str(entry.get("path") or "/").strip() or "/"
                cookie: dict[str, Any] = {
                    "name": name,
                    "value": value,
                    "domain": domain,
                    "path": path,
                }
                if "httpOnly" in entry:
                    cookie["httpOnly"] = bool(entry["httpOnly"])
                if "secure" in entry:
                    cookie["secure"] = bool(entry["secure"])
                raw_ss = str(entry.get("sameSite") or "").strip().lower()
                if raw_ss in _SAMESITE_MAP:
                    cookie["sameSite"] = _SAMESITE_MAP[raw_ss]
                exp = entry.get("expires", entry.get("expirationDate"))
                if exp is not None:
                    try:
                        exp_f = float(exp)
                        if exp_f > 0:
                            cookie["expires"] = exp_f
                    except (TypeError, ValueError):
                        pass
                parsed_list.append(cookie)
            return parsed_list

    # Netscape cookies.txt fallback (7 tab-separated columns, supporting #HttpOnly_ prefix)
    netscape_rows: list[dict[str, Any]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        http_only = False
        if line.startswith("#HttpOnly_"):
            http_only = True
            line = line[len("#HttpOnly_") :]
        elif line.startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) >= 7:
            domain = cols[0].strip() or ".douyin.com"
            path = cols[2].strip() or "/"
            secure = cols[3].strip().upper() == "TRUE"
            name = cols[5].strip()
            value = cols[6].strip()
            if not name:
                continue
            item: dict[str, Any] = {
                "name": name,
                "value": value,
                "domain": domain,
                "path": path,
                "httpOnly": http_only,
                "secure": secure,
            }
            try:
                exp_f = float(cols[4].strip())
                if exp_f > 0:
                    item["expires"] = exp_f
            except ValueError:
                pass
            netscape_rows.append(item)
    if netscape_rows:
        return netscape_rows

    # Simple cURL `-H 'Cookie: ...'` / `-b '...'` / `--cookie '...'` extraction fallback
    if re.match(r"^\s*curl(?:\.exe)?\b", text, re.IGNORECASE):
        collapsed = re.sub(r"\\\r?\n|\^\r?\n", " ", text)
        collapsed = collapsed.replace('^"', '"')
        chunks: list[str] = []
        for pat in (
            r"(?:-H|--header)\s+['\"]cookie\s*:\s*([^'\"]+)['\"]",
            r"(?:-b|--cookie)\s+['\"]([^'\"]+)['\"]",
        ):
            for match in re.finditer(pat, collapsed, re.IGNORECASE):
                chunks.append(match.group(1))
        if chunks:
            text = "; ".join(chunks)

    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()
    for part in text.split(";"):
        chunk = part.strip()
        if not chunk or "=" not in chunk:
            continue
        name, value = chunk.split("=", 1)
        name = name.strip()
        if not name:
            continue
        parsed_list.append(
            {
                "name": name,
                "value": value.strip(),
                "domain": ".douyin.com",
                "path": "/",
            }
        )
    return parsed_list


def parse_cookies(raw_cookie_str: str) -> list[dict[str, Any]]:
    """Parse universal cookie formats (cURL / Netscape / JSON / header) for Patchright."""
    try:
        from ..cookie_import import parse_universal_cookies

        return parse_universal_cookies(
            raw_cookie_str,
            default_domain=".douyin.com",
            domain_suffixes=("douyin.com", "bytedance.com", "iesdouyin.com"),
        )
    except ImportError:
        return _parse_cookies_fallback(raw_cookie_str)


@dataclass(frozen=True)
class BrowserLaunchCandidate:
    """Single ordered Chromium launch strategy (channel, OS executable, or bundled)."""

    label: str
    channel: str | None = None
    executable_path: str | None = None


def _env_get_ci(environ: Mapping[str, str], *names: str) -> str:
    for name in names:
        val = environ.get(name)
        if val:
            return str(val)
    lower_map = {str(k).lower(): str(v) for k, v in environ.items() if v}
    for name in names:
        val = lower_map.get(name.lower())
        if val:
            return val
    return ""


def detect_browser_executables(
    browser_kind: str,
    *,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
    exists_fn: Callable[[str], bool] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> list[str]:
    """Detect installed Chromium-family executable paths for `msedge`, `chrome`, or `chromium`."""
    kind = str(browser_kind or "").strip().lower()
    plat = (platform_name or sys.platform).lower()
    environ = env if env is not None else os.environ
    is_file = exists_fn or os.path.isfile
    which = which_fn or shutil.which

    raw_paths: list[str] = []
    if plat == "win32":
        pf = _env_get_ci(environ, "ProgramFiles", "ProgramW6432") or r"C:\Program Files"
        pf86 = _env_get_ci(environ, "ProgramFiles(x86)") or r"C:\Program Files (x86)"
        local = _env_get_ci(environ, "LOCALAPPDATA")
        if kind == "msedge":
            raw_paths.extend(
                [
                    ntpath.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
                    ntpath.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
                ]
            )
            if local:
                raw_paths.append(
                    ntpath.join(local, "Microsoft", "Edge", "Application", "msedge.exe")
                )
            for cmd in ("msedge", "msedge.exe"):
                found = which(cmd)
                if found:
                    raw_paths.append(found)
        elif kind == "chrome":
            raw_paths.extend(
                [
                    ntpath.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
                    ntpath.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
                ]
            )
            if local:
                raw_paths.append(
                    ntpath.join(local, "Google", "Chrome", "Application", "chrome.exe")
                )
            for cmd in ("chrome", "chrome.exe"):
                found = which(cmd)
                if found:
                    raw_paths.append(found)
        elif kind == "chromium":
            if local:
                raw_paths.append(
                    ntpath.join(local, "Chromium", "Application", "chrome.exe")
                )
            raw_paths.append(ntpath.join(pf, "Chromium", "Application", "chrome.exe"))
            for cmd in ("chromium", "chromium.exe"):
                found = which(cmd)
                if found:
                    raw_paths.append(found)
    elif plat == "darwin":
        home = _env_get_ci(environ, "HOME") or os.path.expanduser("~")
        if kind == "msedge":
            raw_paths.extend(
                [
                    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                    f"{home}/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                ]
            )
            for cmd in ("microsoft-edge", "msedge"):
                found = which(cmd)
                if found:
                    raw_paths.append(found)
        elif kind == "chrome":
            raw_paths.extend(
                [
                    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                    f"{home}/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                ]
            )
            for cmd in ("google-chrome", "chrome"):
                found = which(cmd)
                if found:
                    raw_paths.append(found)
        elif kind == "chromium":
            raw_paths.extend(
                [
                    "/Applications/Chromium.app/Contents/MacOS/Chromium",
                    f"{home}/Applications/Chromium.app/Contents/MacOS/Chromium",
                ]
            )
            for cmd in ("chromium", "chromium-browser"):
                found = which(cmd)
                if found:
                    raw_paths.append(found)
    else:
        if kind == "msedge":
            for cmd in ("microsoft-edge", "microsoft-edge-stable", "microsoft-edge-beta", "msedge"):
                found = which(cmd)
                if found:
                    raw_paths.append(found)
            raw_paths.extend(["/usr/bin/microsoft-edge", "/usr/bin/microsoft-edge-stable"])
        elif kind == "chrome":
            for cmd in ("google-chrome", "google-chrome-stable", "chrome"):
                found = which(cmd)
                if found:
                    raw_paths.append(found)
            raw_paths.extend(["/usr/bin/google-chrome", "/usr/bin/google-chrome-stable"])
        elif kind == "chromium":
            for cmd in ("chromium", "chromium-browser"):
                found = which(cmd)
                if found:
                    raw_paths.append(found)
            raw_paths.extend(
                ["/usr/bin/chromium", "/usr/bin/chromium-browser", "/snap/bin/chromium"]
            )

    found_paths: list[str] = []
    seen: set[str] = set()
    for p in raw_paths:
        cleaned = str(p or "").strip()
        if not cleaned:
            continue
        norm_key = cleaned.lower() if plat == "win32" else cleaned
        if norm_key in seen:
            continue
        try:
            if is_file(cleaned):
                seen.add(norm_key)
                found_paths.append(cleaned)
        except OSError:
            continue
    return found_paths


def build_browser_launch_candidates(
    preferred_channel: str = "msedge",
    *,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
    exists_fn: Callable[[str], bool] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> list[BrowserLaunchCandidate]:
    """Build a deduplicated, ordered list of browser launch candidates with auto-fallback."""
    pref = str(preferred_channel or "msedge").strip().lower() or "msedge"
    plat = (platform_name or sys.platform).lower()

    def _detect(kind: str) -> list[str]:
        return detect_browser_executables(
            kind,
            platform_name=plat,
            env=env,
            exists_fn=exists_fn,
            which_fn=which_fn,
        )

    raw_candidates: list[BrowserLaunchCandidate] = []

    def _add_exe_candidates(kind: str) -> None:
        for exe_path in _detect(kind):
            raw_candidates.append(
                BrowserLaunchCandidate(
                    label=f"{kind}-exe",
                    channel=None,
                    executable_path=exe_path,
                )
            )

    if pref == "chromium":
        raw_candidates.append(
            BrowserLaunchCandidate(label="chromium-bundled", channel=None, executable_path=None)
        )
        raw_candidates.append(BrowserLaunchCandidate(label="chromium", channel="chromium"))
        _add_exe_candidates("chromium")
        _add_exe_candidates("msedge")
        _add_exe_candidates("chrome")
        raw_candidates.append(BrowserLaunchCandidate(label="msedge", channel="msedge"))
        raw_candidates.append(BrowserLaunchCandidate(label="chrome", channel="chrome"))
    elif pref in ("msedge", "chrome"):
        alt = "chrome" if pref == "msedge" else "msedge"
        raw_candidates.append(BrowserLaunchCandidate(label=pref, channel=pref))
        _add_exe_candidates(pref)
        raw_candidates.append(BrowserLaunchCandidate(label=alt, channel=alt))
        _add_exe_candidates(alt)
        _add_exe_candidates("msedge")
        _add_exe_candidates("chrome")
        _add_exe_candidates("chromium")
        raw_candidates.append(
            BrowserLaunchCandidate(label="chromium-bundled", channel=None, executable_path=None)
        )
        raw_candidates.append(BrowserLaunchCandidate(label="chromium", channel="chromium"))
    elif pref == "auto":
        raw_candidates.append(BrowserLaunchCandidate(label="msedge", channel="msedge"))
        _add_exe_candidates("msedge")
        raw_candidates.append(BrowserLaunchCandidate(label="chrome", channel="chrome"))
        _add_exe_candidates("chrome")
        _add_exe_candidates("chromium")
        raw_candidates.append(
            BrowserLaunchCandidate(label="chromium-bundled", channel=None, executable_path=None)
        )
        raw_candidates.append(BrowserLaunchCandidate(label="chromium", channel="chromium"))
    else:
        raw_candidates.append(BrowserLaunchCandidate(label=pref, channel=pref))
        raw_candidates.append(BrowserLaunchCandidate(label="msedge", channel="msedge"))
        _add_exe_candidates("msedge")
        raw_candidates.append(BrowserLaunchCandidate(label="chrome", channel="chrome"))
        _add_exe_candidates("chrome")
        _add_exe_candidates("chromium")
        raw_candidates.append(
            BrowserLaunchCandidate(label="chromium-bundled", channel=None, executable_path=None)
        )
        raw_candidates.append(BrowserLaunchCandidate(label="chromium", channel="chromium"))

    deduped: list[BrowserLaunchCandidate] = []
    seen_keys: set[tuple[str, str]] = set()
    for cand in raw_candidates:
        ch_key = (cand.channel or "").strip().lower()
        exe_key = (
            cand.executable_path.strip().lower()
            if (cand.executable_path and plat == "win32")
            else (cand.executable_path or "").strip()
        )
        key = (ch_key, exe_key)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append(cand)
    return deduped


def _is_missing_browser_error(exc: BaseException) -> bool:
    if isinstance(exc, FileNotFoundError):
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _MISSING_BROWSER_MARKERS)


def _is_display_launch_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _DISPLAY_ERROR_MARKERS)


def _is_profile_lock_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _PROFILE_LOCK_MARKERS)


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return True
    name = type(exc).__name__.lower()
    msg = str(exc).lower()
    return "timeout" in name or "timeout" in msg


def _should_force_headless(
    requested_headless: bool,
    *,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    if requested_headless:
        return True
    plat = (platform_name or sys.platform).lower()
    if plat.startswith("linux"):
        environ = env if env is not None else os.environ
        if not (environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY")):
            return True
    return False


def _extra_linux_launch_args(*, platform_name: str | None = None) -> list[str]:
    plat = (platform_name or sys.platform).lower()
    if not plat.startswith("linux"):
        return []
    is_docker = Path("/.dockerenv").exists()
    is_root = False
    geteuid = getattr(os, "geteuid", None)
    if callable(geteuid):
        try:
            is_root = int(geteuid()) == 0
        except Exception:
            is_root = False
    if is_docker or is_root:
        return ["--no-sandbox", "--disable-dev-shm-usage"]
    return []


def _cleanup_stale_profile_locks(profile_dir: Path) -> list[str]:
    """Remove stale Chromium Singleton lock files ONLY inside our isolated profile_dir."""
    removed: list[str] = []
    for fname in _STALE_PROFILE_LOCK_FILES:
        target = profile_dir / fname
        try:
            if target.is_symlink() or target.exists():
                target.unlink(missing_ok=True)
                removed.append(fname)
        except OSError:
            continue
    return removed


_DIRECT_MODE_STRIP_PROXY_ENV_KEYS: frozenset[str] = frozenset(
    {"http_proxy", "https_proxy", "all_proxy"}
)


def _build_direct_browser_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a sanitized browser child-process env with HTTP/HTTPS/ALL proxy vars stripped.

    Preserves `NO_PROXY` / `no_proxy` and all non-proxy environment variables.
    """
    src = base_env if base_env is not None else os.environ
    return {
        str(k): str(v)
        for k, v in src.items()
        if str(k).lower() not in _DIRECT_MODE_STRIP_PROXY_ENV_KEYS
    }


async def _call_launch_persistent_context(
    chromium_launcher: Any,
    launch_kwargs: dict[str, Any],
    *,
    timeout_ms: int = 12_000,
) -> Any:
    current = {**launch_kwargs, "timeout": int(timeout_ms)}
    while True:
        try:
            return await chromium_launcher.launch_persistent_context(**current)
        except TypeError as exc:
            err_s = str(exc).lower()
            if "env" in current and "'env'" in err_s:
                current = {k: v for k, v in current.items() if k != "env"}
                continue
            if "timeout" in current and "'timeout'" in err_s:
                current = {k: v for k, v in current.items() if k != "timeout"}
                continue
            if "timeout" in current and ("timeout" in err_s or "unexpected keyword" in err_s):
                current = {k: v for k, v in current.items() if k != "timeout"}
                continue
            if "env" in current and ("env" in err_s or "unexpected keyword" in err_s):
                current = {k: v for k, v in current.items() if k != "env"}
                continue
            raise


async def launch_persistent_browser_context(
    pw: Any,
    *,
    profile_dir: Path,
    preferred_channel: str = "msedge",
    headless: bool = False,
    viewport: Mapping[str, int] | None = None,
    base_args: list[str] | tuple[str, ...] | None = None,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
    candidates: list[BrowserLaunchCandidate] | None = None,
    launch_timeout_ms: int = 12_000,
    total_timeout_s: float = 24.0,
    proxy: Mapping[str, Any] | None = None,
) -> tuple[Any, str, bool]:
    """Launch Chromium persistent context with multi-channel, OS exe, headless, lock & total-budget guards."""
    effective_headless = _should_force_headless(
        bool(headless), platform_name=platform_name, env=env
    )
    if not headless and effective_headless:
        logger.info(
            "Linux environment has neither DISPLAY nor WAYLAND_DISPLAY; "
            "auto-switching browser launch to headless=True."
        )

    args = list(base_args if base_args is not None else DEFAULT_BROWSER_ARGS)
    for extra_arg in _extra_linux_launch_args(platform_name=platform_name):
        if extra_arg not in args:
            args.append(extra_arg)

    vp = dict(viewport) if viewport is not None else {"width": 1440, "height": 900}
    launch_candidates = (
        list(candidates)
        if candidates is not None
        else build_browser_launch_candidates(
            preferred_channel,
            platform_name=platform_name,
            env=env,
        )
    )

    attempts: list[str] = []
    cleaned_stale_lock = False
    budget_s = float(total_timeout_s) if total_timeout_s is not None else 0.0
    overall_deadline = (time.monotonic() + budget_s) if budget_s > 0.0 else None

    for cand in launch_candidates:
        retried_headless = False
        retried_lock = False
        while True:
            eff_timeout_ms = max(1_000, int(launch_timeout_ms))
            wait_limit_s: float | None = None
            if overall_deadline is not None:
                rem_s = overall_deadline - time.monotonic()
                if rem_s <= 0.05:
                    logger.warning(
                        "Browser launch exceeded total budget (%.1fs); attempts=%s",
                        budget_s,
                        " | ".join(attempts),
                    )
                    raise BrowserUnavailableError(
                        f"内置浏览器启动超时（已超过 {int(round(budget_s))} 秒总预算）。"
                        "请点击重试，或直接使用「凭证 / 文件导入」登录。"
                    )
                eff_timeout_ms = min(eff_timeout_ms, max(1_000, int(rem_s * 1000)))
                wait_limit_s = max(0.2, rem_s)

            kwargs: dict[str, Any] = {
                "user_data_dir": str(profile_dir),
                "headless": effective_headless,
                "locale": "zh-CN",
                "viewport": dict(vp),
                "args": list(args),
            }
            if cand.executable_path:
                kwargs["executable_path"] = cand.executable_path
            elif cand.channel:
                kwargs["channel"] = cand.channel
            if proxy is not None:
                kwargs["proxy"] = dict(proxy)
            elif "--no-proxy-server" in args:
                kwargs["env"] = _build_direct_browser_env(env)

            try:
                coro = _call_launch_persistent_context(
                    pw.chromium,
                    kwargs,
                    timeout_ms=eff_timeout_ms,
                )
                ctx = (
                    await asyncio.wait_for(coro, timeout=wait_limit_s)
                    if wait_limit_s is not None
                    else await coro
                )
                if attempts:
                    logger.info(
                        "Browser launch succeeded via fallback '%s' (headless=%s) after %d failed attempt(s).",
                        cand.label,
                        effective_headless,
                        len(attempts),
                    )
                return ctx, cand.label, effective_headless
            except BrowserUnavailableError:
                raise
            except asyncio.TimeoutError as exc:
                attempts.append(f"{cand.label}: TimeoutError")
                logger.warning(
                    "Browser launch timed out on %s (budget=%.1fs); attempts=%s",
                    cand.label,
                    budget_s,
                    " | ".join(attempts),
                )
                raise BrowserUnavailableError(
                    f"内置浏览器启动超时（{cand.label}），请点击重试或直接使用「凭证 / 文件导入」登录。"
                ) from exc
            except Exception as exc:
                if (
                    not effective_headless
                    and not retried_headless
                    and _is_display_launch_error(exc)
                ):
                    logger.info(
                        "Browser launch (%s) hit display/XServer error; retrying with headless=True: %s",
                        cand.label,
                        str(exc)[:180],
                    )
                    effective_headless = True
                    retried_headless = True
                    continue
                if (
                    not cleaned_stale_lock
                    and not retried_lock
                    and _is_profile_lock_error(exc)
                ):
                    removed = _cleanup_stale_profile_locks(profile_dir)
                    cleaned_stale_lock = True
                    retried_lock = True
                    if removed:
                        logger.info(
                            "Removed stale profile lock file(s) %s in %s; retrying %s.",
                            removed,
                            profile_dir,
                            cand.label,
                        )
                        continue

                attempts.append(f"{cand.label}: {type(exc).__name__}: {str(exc)[:160]}")
                if _is_missing_browser_error(exc):
                    break

                logger.warning(
                    "Browser launch failed on %s (non-missing error); attempts=%s",
                    cand.label,
                    " | ".join(attempts),
                )
                concise = " ".join(str(exc).split())[:140]
                raise BrowserUnavailableError(
                    f"内置浏览器启动失败（{cand.label}）：{concise}。"
                    "请点击重试，或直接使用下方「应急导入」粘贴抖音网页登录凭证。"
                ) from exc

    logger.warning(
        "All Chromium browser launch candidates failed (preferred=%s, headless=%s): %s",
        preferred_channel,
        effective_headless,
        " | ".join(attempts),
    )
    raise BrowserUnavailableError(FRIENDLY_BROWSER_NOT_FOUND_MSG)


def extract_data_uri_png(src: str, *, min_bytes: int = 500) -> bytes | None:
    """Decode `data:image/(png|jpeg|webp);base64,...` to valid PNG bytes if larger than `min_bytes`."""
    text = str(src or "").strip()
    if not text:
        return None
    m = _DATA_URI_IMAGE_RE.match(text)
    if not m:
        return None
    subtype = m.group(1).lower()
    payload = m.group(2).strip()
    if not payload:
        return None
    try:
        raw = base64.b64decode(payload, validate=False)
    except Exception:
        return None
    if len(raw) <= min_bytes:
        return None
    if subtype == "png" and raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return raw
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as img:
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            out = buf.getvalue()
            if out and out.startswith(b"\x89PNG\r\n\x1a\n"):
                return out
    except Exception:
        pass
    if subtype == "png" and raw.startswith(b"\x89PNG"):
        return raw
    return None


def _is_douyin_qrcode_response_url(url: str) -> bool:
    """Return True when a response URL matches Douyin's QR code generation endpoint."""
    lower = str(url or "").strip().lower()
    if not lower:
        return False
    if "check_qrconnect" in lower or "check_qrcode" in lower or "poll" in lower:
        return False
    if "/get_qrcode" in lower or "/get_qrconnect" in lower:
        return True
    if (
        "sso.douyin.com" in lower
        or "passport.douyin.com" in lower
        or "passport.snssdk.com" in lower
        or "open.douyin.com" in lower
    ) and "qrcode" in lower:
        return True
    return False


_DOUYIN_INVALID_LOGIN_CUES: tuple[str, ...] = (
    "未登录",
    "请先登录",
    "not login",
    "expired",
    "登录失效",
    "会话过期",
)


def _extract_avatar_from_user_node(user_node: Mapping[str, Any]) -> str:
    for key in ("avatar_thumb", "avatarThumb", "avatar_larger", "avatarLarger"):
        sub = user_node.get(key)
        if isinstance(sub, Mapping):
            urls = sub.get("url_list") or sub.get("urlList")
            if isinstance(urls, list) and urls and str(urls[0] or "").strip():
                return str(urls[0]).strip()
    for key in ("avatar_url", "avatarUrl", "avatar"):
        val = user_node.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _parse_douyin_profile_probe_json(payload: Any) -> dict[str, Any]:
    """Classify a Douyin self-profile JSON payload as `verified` | `invalid` | `unverified`."""
    if not isinstance(payload, Mapping):
        return {"state": "unverified", "uid": "", "nickname": "", "avatar": "", "status_code": None}

    raw_sc = payload.get("status_code")
    sc_int: int | None = None
    if raw_sc is not None and not isinstance(raw_sc, bool):
        try:
            sc_int = int(raw_sc)
        except (TypeError, ValueError):
            sc_int = None

    status_msg = str(payload.get("status_msg") or payload.get("message") or "").strip()
    low_msg = status_msg.lower()
    if sc_int == 8 or any(cue in low_msg for cue in _DOUYIN_INVALID_LOGIN_CUES):
        return {
            "state": "invalid",
            "uid": "",
            "nickname": "",
            "avatar": "",
            "status_code": sc_int,
            "message": status_msg,
        }

    candidates: list[Mapping[str, Any]] = []
    for key in ("user", "user_profile"):
        sub = payload.get(key)
        if isinstance(sub, Mapping):
            candidates.append(sub)
    data_node = payload.get("data")
    if isinstance(data_node, Mapping):
        if isinstance(data_node.get("user"), Mapping):
            candidates.append(data_node["user"])
        candidates.append(data_node)
    candidates.append(payload)

    uid = ""
    nickname = ""
    avatar = ""
    for node in candidates:
        if not uid:
            uid = str(node.get("uid") or node.get("user_id") or node.get("id") or "").strip()
        if not nickname:
            nickname = str(
                node.get("nickname") or node.get("nick_name") or node.get("name") or ""
            ).strip()
        if not avatar:
            avatar = _extract_avatar_from_user_node(node)
        if uid and nickname:
            break

    if (sc_int in (0, None)) and (uid or nickname):
        return {
            "state": "verified",
            "uid": uid,
            "nickname": nickname,
            "avatar": avatar,
            "status_code": 0,
            "message": "",
        }
    return {
        "state": "unverified",
        "uid": "",
        "nickname": "",
        "avatar": "",
        "status_code": sc_int,
        "message": status_msg,
    }


def _extract_douyin_qr_payload(payload: Any) -> tuple[str, bytes | None]:
    """Extract `(qr_url, qr_png_bytes)` from a Douyin `/get_qrcode` JSON payload."""
    if not isinstance(payload, Mapping):
        return "", None
    data = payload.get("data")
    section = data if isinstance(data, Mapping) else payload

    qr_url = ""
    for src in (section, payload):
        if not isinstance(src, Mapping):
            continue
        for key in ("qrcode_index_url", "app_url", "qrcode_url"):
            val = str(src.get(key) or "").strip()
            if val and val.lower().startswith(("http://", "https://", "snssdk", "aweme://")):
                qr_url = val
                break
        if qr_url:
            break

    qr_png: bytes | None = None
    raw_qr = str(section.get("qrcode") or "").strip()
    if not raw_qr and section is not payload:
        raw_qr = str(payload.get("qrcode") or "").strip()
    if raw_qr:
        if raw_qr.lower().startswith("data:image/"):
            qr_png = extract_data_uri_png(raw_qr, min_bytes=500)
        else:
            qr_png = extract_data_uri_png(
                f"data:image/png;base64,{raw_qr}", min_bytes=500
            )
    return qr_url, qr_png


def _render_qr_url_png(url: str) -> bytes | None:
    """Synthesize PNG bytes from a Douyin auth URL via `qrcode` (fail-open if unavailable)."""
    cleaned = str(url or "").strip()
    if not cleaned:
        return None
    try:
        import qrcode  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=8,
            border=2,
        )
        qr.add_data(cleaned)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        out = buf.getvalue()
        return out if out and out.startswith(b"\x89PNG") else None
    except Exception as exc:
        logger.debug("Failed to synthesize QR PNG from Douyin auth URL: %s", exc)
        return None


def _downscale_png_bytes(png_bytes: bytes, *, max_width: int = 640) -> bytes:
    """Downscale oversized fallback full-page PNGs cleanly via Pillow (fail-open if unavailable)."""
    try:
        from PIL import Image
    except ImportError:
        return png_bytes
    try:
        with Image.open(io.BytesIO(png_bytes)) as img:
            w, h = img.size
            if w <= max_width or w <= 0 or h <= 0:
                return png_bytes
            new_h = max(1, int(round(h * (max_width / float(w)))))
            resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.LANCZOS)
            resized = img.resize((max_width, new_h), resampling)
            buf = io.BytesIO()
            resized.save(buf, format="PNG", optimize=True)
            out = buf.getvalue()
            return out if out else png_bytes
    except Exception:
        return png_bytes


async def _safe_screenshot(
    target: Any,
    *,
    out_png_path: Path | None = None,
    timeout_ms: int = 8_000,
) -> bytes | None:
    """Call `target.screenshot()` with bounded timeout & disabled animations, mock-safe."""
    kwargs: dict[str, Any] = {"timeout": int(timeout_ms), "animations": "disabled"}
    if out_png_path is not None:
        kwargs["path"] = str(out_png_path)
    try:
        raw = await target.screenshot(**kwargs)
    except TypeError:
        fallback_kwargs: dict[str, Any] = {}
        if out_png_path is not None:
            fallback_kwargs["path"] = str(out_png_path)
        raw = await target.screenshot(**fallback_kwargs)
    if out_png_path is not None and out_png_path.is_file() and out_png_path.stat().st_size > 0:
        return out_png_path.read_bytes()
    if isinstance(raw, (bytes, bytearray)) and len(raw) > 0:
        return bytes(raw)
    return None


async def _try_get_attr(target: Any, attr: str, *, timeout_ms: int = 1_500) -> str:
    getter = getattr(target, "get_attribute", None)
    if not callable(getter):
        return ""
    try:
        val = await getter(attr, timeout=int(timeout_ms))
    except TypeError:
        val = await getter(attr)
    except Exception:
        return ""
    return str(val or "")


async def _try_click_first_visible(
    page: Any,
    selectors: tuple[str, ...],
    *,
    timeout_ms: int = 1_200,
) -> bool:
    locator_fn = getattr(page, "locator", None)
    if not callable(locator_fn):
        return False
    for sel in selectors:
        try:
            loc = locator_fn(sel)
            if await loc.count() <= 0:
                continue
            target = loc.first if hasattr(loc, "first") else loc
            is_vis = getattr(target, "is_visible", None)
            if callable(is_vis) and not await is_vis():
                continue
            click_fn = getattr(target, "click", None)
            if not callable(click_fn):
                continue
            try:
                await click_fn(timeout=int(timeout_ms))
            except TypeError:
                await click_fn()
            return True
        except Exception:
            continue
    return False


def _import_patchright_async() -> Callable[[], Any]:
    try:
        from patchright.async_api import async_playwright  # type: ignore[import-not-found]

        return async_playwright
    except ImportError:
        pass
    try:
        from playwright.async_api import async_playwright  # type: ignore[import-not-found]

        return async_playwright
    except ImportError as exc:
        raise BrowserUnavailableError(
            "未安装浏览器驱动依赖（patchright / playwright）。请在宿主 Python 环境中安装 patchright 后重启，"
            "或直接使用下方「应急导入」粘贴抖音网页登录凭证。"
        ) from exc


def _has_valid_sessionid(cookies: Any) -> bool:
    if not isinstance(cookies, list):
        return False
    for c in cookies:
        if not isinstance(c, Mapping):
            continue
        if c.get("name") == "sessionid" and bool(str(c.get("value") or "").strip()):
            return True
    return False


_WIN32_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WIN32_PROCESS_QUERY_VM_READ = 0x0410
_WIN32_TH32CS_SNAPPROCESS = 0x00000002
_WIN32_STILL_ACTIVE = 259
_WIN32_EPOCH_DIFF_S = 11644473600.0


def _win32_is_process_alive(pid: int) -> bool:
    if sys.platform != "win32" or pid <= 0:
        return False
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(_WIN32_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        exit_code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return int(exit_code.value) == _WIN32_STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _win32_get_process_create_time(pid: int) -> float | None:
    if sys.platform != "win32" or pid <= 0:
        return None
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(_WIN32_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        ct = wintypes.FILETIME()
        et = wintypes.FILETIME()
        kt = wintypes.FILETIME()
        ut = wintypes.FILETIME()
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(ct),
            ctypes.byref(et),
            ctypes.byref(kt),
            ctypes.byref(ut),
        ):
            return None
        ticks = (int(ct.dwHighDateTime) << 32) | int(ct.dwLowDateTime)
        if ticks <= 0:
            return None
        return (ticks / 10_000_000.0) - _WIN32_EPOCH_DIFF_S
    finally:
        kernel32.CloseHandle(handle)


def _win32_collect_process_tree_pids(root_pid: int) -> list[int]:
    if sys.platform != "win32" or root_pid <= 0:
        return []
    from ctypes import wintypes

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    invalid_handle = ctypes.c_void_p(-1).value
    snap = kernel32.CreateToolhelp32Snapshot(_WIN32_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == invalid_handle:
        return [root_pid]

    children_by_parent: dict[int, list[int]] = {}
    live_pids: set[int] = set()
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                p = int(entry.th32ProcessID)
                pp = int(entry.th32ParentProcessID)
                live_pids.add(p)
                if p != pp:
                    children_by_parent.setdefault(pp, []).append(p)
                if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snap)

    if root_pid not in live_pids:
        return []

    ordered: list[int] = []
    seen: set[int] = set()
    stack = [root_pid]
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        ordered.append(cur)
        for child in children_by_parent.get(cur, ()):
            if child not in seen:
                stack.append(child)
    return ordered


def _win32_get_process_tree_rss_bytes(root_pid: int) -> int:
    """Pure stdlib Win32 ctypes fallback for process-tree RSS via GetProcessMemoryInfo."""
    if sys.platform != "win32" or root_pid <= 0:
        return 0
    from ctypes import wintypes

    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
        wintypes.DWORD,
    ]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

    pids = _win32_collect_process_tree_pids(root_pid)
    if not pids:
        return 0

    total_bytes = 0
    pmc = _PROCESS_MEMORY_COUNTERS()
    pmc.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
    for pid in pids:
        handle = kernel32.OpenProcess(_WIN32_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            handle = kernel32.OpenProcess(_WIN32_PROCESS_QUERY_VM_READ, False, pid)
        if not handle:
            continue
        try:
            if psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
                total_bytes += int(pmc.WorkingSetSize)
        finally:
            kernel32.CloseHandle(handle)
    return total_bytes


def _posix_get_process_tree_rss_bytes(root_pid: int) -> int:
    """Pure stdlib /proc fallback for Linux process-tree RSS measurement."""
    if sys.platform == "win32" or root_pid <= 0:
        return 0
    proc_root = Path("/proc")
    if not (proc_root / str(root_pid)).is_dir():
        return 0
    seen: set[int] = set()
    stack = [root_pid]
    total_bytes = 0
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        pdir = proc_root / str(pid)
        try:
            status_text = (pdir / "status").read_text(encoding="utf-8", errors="ignore")
            for line in status_text.splitlines():
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        total_bytes += int(parts[1]) * 1024
                    break
        except OSError:
            continue
        try:
            task_dir = pdir / "task"
            if task_dir.is_dir():
                for tid_dir in task_dir.iterdir():
                    cfile = tid_dir / "children"
                    if not cfile.is_file():
                        continue
                    for tok in cfile.read_text(encoding="utf-8", errors="ignore").split():
                        if tok.isdigit():
                            cpid = int(tok)
                            if cpid not in seen:
                                stack.append(cpid)
        except OSError:
            pass
    return total_bytes


def _get_process_create_time(pid: int) -> float | None:
    if pid <= 0:
        return None
    try:
        import psutil  # type: ignore[import-not-found]

        return float(psutil.Process(pid).create_time())
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            return _win32_get_process_create_time(pid)
        except Exception:
            return None
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
        rparen = stat_text.rfind(")")
        if rparen != -1:
            fields = stat_text[rparen + 2 :].split()
            if len(fields) > 19:
                return float(fields[19])
    except Exception:
        pass
    return None


def _is_same_process_alive(pid: int, expected_create_time: float | None = None) -> bool:
    if pid <= 0:
        return False
    alive = False
    used_psutil = False
    try:
        import psutil  # type: ignore[import-not-found]

        used_psutil = True
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
        alive = True
        if expected_create_time is not None:
            if abs(float(proc.create_time()) - float(expected_create_time)) > 1.0:
                return False
        return True
    except ImportError:
        pass
    except Exception:
        if used_psutil:
            return False

    if sys.platform == "win32":
        try:
            alive = _win32_is_process_alive(pid)
        except Exception:
            alive = False
    else:
        try:
            os.kill(pid, 0)
            alive = True
        except ProcessLookupError:
            return False
        except PermissionError:
            alive = True
        except OSError:
            return False

    if not alive:
        return False
    if expected_create_time is not None:
        cur_ctime = _get_process_create_time(pid)
        if cur_ctime is not None and abs(cur_ctime - float(expected_create_time)) > 1.0:
            return False
    return True


def _validate_loopback_cdp_url(raw: str) -> str:
    """Validate that a CDP URL strictly targets local loopback (`127.0.0.1` / `localhost` / `::1`)."""
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        parsed = urlparse(text)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("http", "ws"):
        return ""
    host = (parsed.hostname or "").strip().lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        return ""
    try:
        port = parsed.port
    except ValueError:
        return ""
    if port is None or port < 1 or port > 65535:
        return ""
    return text


def _read_loopback_cdp_endpoint(profile_dir: Path | str) -> str:
    """Read a strictly loopback CDP HTTP endpoint from Chromium's `DevToolsActivePort` file.

    Security invariant: ONLY returns `http://127.0.0.1:<port>` for a valid ASCII integer port
    in `1..65535`; rejects any non-loopback host, URL, or malformed content.
    """
    try:
        port_file = Path(profile_dir) / "DevToolsActivePort"
        if not port_file.is_file():
            return ""
        raw = port_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        return ""
    first = lines[0]
    if not (first.isascii() and first.isdigit()):
        return ""
    port = int(first)
    if port < 1 or port > 65535:
        return ""
    return f"http://127.0.0.1:{port}"


class SharedBrowserManager:
    """Single-instance persistent Patchright + Edge manager shared by Douyin XHR and DM."""

    def __init__(
        self,
        config: WatchConfig | None = None,
        *,
        playwright_factory: Callable[[], Any] | None = None,
        clock: Callable[[], float] | None = None,
        now_dt_fn: Callable[[], datetime] | None = None,
        rss_provider: Callable[[], float] | None = None,
    ) -> None:
        self.config = config or WatchConfig()
        self._playwright_factory = playwright_factory
        self._clock = clock or time.time
        self._now_dt_fn = now_dt_fn or datetime.now
        self._rss_provider = rss_provider

        self.lock = asyncio.Lock()
        self._pw_manager: Any = None
        self._playwright: Any = None
        self._context: Any = None
        self._chat_page: Any = None
        self._login_page: Any = None
        self._idle_task: asyncio.Task[None] | None = None
        self._active_qr_task: asyncio.Task[Any] | None = None
        self._lock_holder: str = ""
        self._logout_epoch: int = 0
        self._pending_cookie_wipe: bool = False
        self._last_page_profile_status_code: int | None = None
        self._last_saved_cookie_digest: str = ""

        self.is_shutting_down: bool = False
        self.is_logged_in: bool = False
        self.account_verified: bool = False
        self.captcha_tripped: bool = False
        self.captcha_reason: str = ""
        self.self_uid: str = ""
        self.self_nickname: str = ""
        self.self_avatar: str = ""
        self.last_recycle_at: float = 0.0
        self.runs_since_start: int = 0
        self._dm_pinned: bool = False
        self._last_daily_recycle_date: str = ""
        self._browser_pid: int | None = None
        self._browser_create_time: float | None = None
        self._cdp_endpoint: str = ""
        self.context_generation: int = 0
        self.last_cookie_inject_at: float = 0.0
        self.disconnect_recycle_count: int = 0
        self.cdp_reconnected_count: int = 0
        self._disconnect_recycle_timestamps: list[float] = []
        self._disconnect_window_s: float = 900.0
        self._disconnect_backoff_base_s: float = 60.0
        self._disconnect_backoff_max_s: float = 300.0
        self._disconnect_storm_threshold: int = 3
        self._disconnect_cooldown_until: float = 0.0
        self.active_browser_channel: str = ""
        self._effective_headless: bool | None = None
        self._qr_lock_timeout_s: float = 10.0
        self._qr_capture_budget_s: float = 18.0
        self._qr_poll_interval_s: float = 0.5
        self._qr_login_trigger_delay_s: float = 1.5
        self._qr_chat_fallback_delay_s: float = 6.0
        self._import_hydrate_wait_s: float = 2.5
        self._logout_lock_timeout_s: float = 8.0

    def is_closed(self) -> bool:
        if self.is_shutting_down or self.captcha_tripped:
            return True
        if self._context is None:
            return True
        browser = getattr(self._context, "browser", None)
        if browser is not None:
            is_conn = getattr(browser, "is_connected", None)
            if callable(is_conn):
                try:
                    if not is_conn():
                        return True
                except Exception:
                    return True
        return False

    def mark_captcha(self, reason: str) -> None:
        self.captcha_tripped = True
        self.captcha_reason = reason[:300]

    def clear_captcha(self) -> None:
        self.captcha_tripped = False
        self.captcha_reason = ""

    def set_dm_pinned(self, pinned: bool) -> None:
        self._dm_pinned = bool(pinned)
        if pinned:
            self._cancel_idle_timer()

    def _prune_disconnect_timestamps(self, now_ts: float | None = None) -> int:
        now = float(self._clock()) if now_ts is None else float(now_ts)
        window = max(1.0, float(self._disconnect_window_s))
        cutoff = now - window
        self._disconnect_recycle_timestamps = [
            ts for ts in self._disconnect_recycle_timestamps if ts >= cutoff
        ]
        return len(self._disconnect_recycle_timestamps)

    def disconnect_cooldown_remaining_s(self) -> float:
        """Seconds remaining in the post-disconnect rebuild cooldown window (`0.0` if ready)."""
        return max(0.0, float(self._disconnect_cooldown_until) - float(self._clock()))

    def _profile_dir_path(self) -> Path:
        configured = (self.config.browser_user_data_dir or "").strip()
        if configured:
            return Path(configured)
        return (
            Path("data")
            / "plugin_data"
            / "astrbot_plugin_video_watch"
            / "browser_profile"
        )

    def _cookie_cache_path(self) -> Path:
        return self._profile_dir_path().parent / "douyin_cookies.json"

    def _save_cookie_cache(
        self,
        cookies: list[dict[str, Any]],
        *,
        account: Mapping[str, Any] | None = None,
    ) -> None:
        """Persist validated Douyin cookies + account metadata atomically (UTF-8 no-BOM, 0o600 POSIX)."""
        if not cookies:
            return
        cache_path = self._cookie_cache_path()
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = cache_path.with_suffix(".json.tmp")
        if isinstance(account, Mapping):
            acc_uid = str(account.get("uid") or "").strip()
            acc_nick = str(account.get("nickname") or "").strip()
            acc_avatar = str(account.get("avatar") or "").strip()
            acc_verified = bool(account.get("verified") or acc_uid or acc_nick)
            acc_verified_at = float(account.get("verified_at") or (round(time.time(), 3) if acc_verified else 0.0))
        else:
            acc_uid = str(self.self_uid or "").strip()
            acc_nick = str(self.self_nickname or "").strip()
            acc_avatar = str(self.self_avatar or "").strip()
            acc_verified = bool(self.account_verified or acc_uid or acc_nick)
            acc_verified_at = round(time.time(), 3) if acc_verified else 0.0

        cookie_dicts = [dict(c) for c in cookies if isinstance(c, Mapping)]
        canonical_cookies = sorted(
            (
                str(c.get("name") or ""),
                str(c.get("value") or ""),
                str(c.get("domain") or ""),
                str(c.get("path") or ""),
            )
            for c in cookie_dicts
        )
        digest_basis = {
            "cookies": canonical_cookies,
            "uid": acc_uid,
            "nickname": acc_nick,
            "avatar": acc_avatar,
            "verified": acc_verified,
        }
        digest = hashlib.sha256(
            json.dumps(digest_basis, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        if cache_path.is_file() and digest == self._last_saved_cookie_digest:
            return

        payload = {
            "version": 1,
            "saved_at": round(time.time(), 3),
            "account": {
                "uid": acc_uid,
                "nickname": acc_nick,
                "avatar": acc_avatar,
                "verified": acc_verified,
                "verified_at": acc_verified_at,
            },
            "cookies": cookie_dicts,
        }
        try:
            tmp_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            if os.name != "nt":
                try:
                    os.chmod(tmp_path, 0o600)
                except OSError:
                    pass
            os.replace(tmp_path, cache_path)
            if os.name != "nt":
                try:
                    os.chmod(cache_path, 0o600)
                except OSError:
                    pass
            self._last_saved_cookie_digest = digest
            logger.debug("Saved %d Douyin cookie(s) to offline cache.", len(payload["cookies"]))
        except OSError as exc:
            logger.debug("Failed to save Douyin offline cookie cache: %s", exc)
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass

    def _load_cookie_cache_meta(self) -> dict[str, Any]:
        """Load cached Douyin account metadata (`uid`/`nickname`/`avatar`/`verified`) if present."""
        cache_path = self._cookie_cache_path()
        if not cache_path.is_file():
            return {}
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, Mapping):
            return {}
        acc = raw.get("account")
        if not isinstance(acc, Mapping):
            return {}
        uid = str(acc.get("uid") or "").strip()
        nick = str(acc.get("nickname") or "").strip()
        avatar = str(acc.get("avatar") or "").strip()
        verified = bool(acc.get("verified") or uid or nick)
        return {
            "uid": uid,
            "nickname": nick,
            "avatar": avatar,
            "verified": verified,
        }

    def _wipe_persisted_profile_cookies(self) -> int:
        """Delete Chromium persisted `Cookies*` files under isolated profile_dir/Default to prevent login resurrection."""
        profile_dir = self._profile_dir_path()
        default_dir = profile_dir / "Default"
        if not default_dir.is_dir():
            return 0
        removed = 0
        for parent in (default_dir / "Network", default_dir):
            if not parent.is_dir():
                continue
            try:
                for entry in list(parent.iterdir()):
                    if entry.is_file() and entry.name.startswith("Cookies"):
                        try:
                            entry.unlink()
                            removed += 1
                        except OSError as exc:
                            logger.debug("Could not unlink persisted cookie file %s: %s", entry.name, exc)
            except OSError:
                continue
        if removed:
            logger.debug("Wiped %d persisted Douyin profile cookie file(s).", removed)
        return removed

    async def cancel_active_qr_capture(self, wait_s: float = 2.5) -> bool:
        """Cancel any in-flight QR capture task and wait briefly for it to release `self.lock`."""
        task = self._active_qr_task
        if task is None or task.done():
            return False
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if task is current:
            return False
        task.cancel()
        try:
            await asyncio.wait({task}, timeout=max(0.05, float(wait_s)))
        except Exception:
            pass
        return True

    async def _probe_douyin_account_http(
        self,
        cookies: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Pure-HTTP account liveness & profile probe (`verified` | `invalid` | `unverified`)."""
        cookie_pairs = [
            f"{str(c.get('name') or '').strip()}={str(c.get('value') or '').strip()}"
            for c in cookies
            if isinstance(c, Mapping) and str(c.get("name") or "").strip()
        ]
        if not cookie_pairs:
            return {"state": "unverified", "uid": "", "nickname": "", "avatar": ""}
        cookie_header = "; ".join(cookie_pairs)
        proxy_kwargs = resolve_httpx_proxy_kwargs(self.config)
        endpoints = (
            (DOUYIN_SELF_PROFILE_API_URL, DOUYIN_HOME_URL),
            (DOUYIN_CREATOR_USER_INFO_URL, "https://creator.douyin.com/"),
        )
        try:
            async with httpx.AsyncClient(
                **proxy_kwargs,
                timeout=6.0,
                follow_redirects=False,
            ) as client:
                for url, referer in endpoints:
                    try:
                        resp = await client.get(
                            url,
                            headers={
                                "User-Agent": _DOUYIN_PROBE_UA,
                                "Accept": "application/json, text/plain, */*",
                                "Referer": referer,
                                "Cookie": cookie_header,
                            },
                        )
                    except Exception as exc:
                        logger.debug("Douyin HTTP account probe network error on %s: %s", referer, exc)
                        continue
                    if resp.status_code != 200:
                        logger.debug(
                            "Douyin HTTP account probe returned HTTP %d on %s",
                            resp.status_code,
                            referer,
                        )
                        continue
                    try:
                        payload = resp.json()
                    except ValueError:
                        continue
                    parsed = _parse_douyin_profile_probe_json(payload)
                    state = str(parsed.get("state") or "unverified")
                    logger.debug(
                        "Douyin HTTP account probe completed (state=%s, has_nick=%s).",
                        state,
                        bool(parsed.get("nickname")),
                    )
                    if state in ("verified", "invalid"):
                        return parsed
        except Exception as exc:
            logger.debug("Douyin HTTP account probe failed cleanly: %s", exc)
        return {"state": "unverified", "uid": "", "nickname": "", "avatar": ""}

    def _load_cookie_cache(self) -> list[dict[str, Any]]:
        """Load cached Douyin cookies from `douyin_cookies.json` (fail-open to empty list)."""
        cache_path = self._cookie_cache_path()
        if not cache_path.is_file():
            return []
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.debug("Could not read Douyin offline cookie cache: %s", exc)
            return []
        entries = raw.get("cookies") if isinstance(raw, Mapping) else raw
        if not isinstance(entries, list):
            return []
        sanitized: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            name = str(entry.get("name") or "").strip()
            if not name:
                continue
            item: dict[str, Any] = {
                "name": name,
                "value": str(entry.get("value") if entry.get("value") is not None else ""),
                "domain": str(entry.get("domain") or ".douyin.com").strip() or ".douyin.com",
                "path": str(entry.get("path") or "/").strip() or "/",
            }
            if "httpOnly" in entry:
                item["httpOnly"] = bool(entry["httpOnly"])
            if "secure" in entry:
                item["secure"] = bool(entry["secure"])
            raw_ss = str(entry.get("sameSite") or "").strip().lower()
            if raw_ss in _SAMESITE_MAP:
                item["sameSite"] = _SAMESITE_MAP[raw_ss]
            exp = entry.get("expires", entry.get("expirationDate"))
            if exp is not None:
                try:
                    exp_f = float(exp)
                    if exp_f > 0:
                        item["expires"] = exp_f
                except (TypeError, ValueError):
                    pass
            sanitized.append(item)
        return sanitized

    def _clear_cookie_cache(self) -> None:
        """Delete offline Douyin cookie cache file safely."""
        self._last_saved_cookie_digest = ""
        cache_path = self._cookie_cache_path()
        for target in (cache_path, cache_path.with_suffix(".json.tmp")):
            try:
                if target.exists():
                    target.unlink()
            except OSError as exc:
                logger.debug("Failed to remove Douyin cookie cache file: %s", exc)

    def _has_persisted_profile(self) -> bool:
        profile_dir = self._profile_dir_path()
        if not profile_dir.is_dir():
            return False
        if (profile_dir / "Default").is_dir() or (profile_dir / "Local State").is_file():
            return True
        try:
            return any(profile_dir.iterdir())
        except OSError:
            return False

    def _resolve_user_data_dir(self) -> Path:
        profile_dir = self._profile_dir_path()
        normalized = str(profile_dir).lower().replace("/", "\\")
        if normalized.endswith("\\microsoft\\edge\\user data") or (
            "\\microsoft\\edge\\user data\\default" in normalized
        ):
            raise BrowserUnavailableError(
                "Refusing to launch against system Edge's default profile; "
                "configure an isolated browser_user_data_dir."
            )
        profile_dir.mkdir(parents=True, exist_ok=True)
        return profile_dir

    def _cancel_idle_timer(self) -> None:
        task = self._idle_task
        self._idle_task = None
        if task is not None and not task.done():
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if task is not current:
                task.cancel()

    def _schedule_idle_close(self) -> None:
        self._cancel_idle_timer()
        if self._dm_pinned or self._context is None or self.is_shutting_down:
            return
        idle_s = float(self.config.browser_idle_close_s)
        if idle_s <= 0:
            return

        async def _watcher() -> None:
            try:
                await asyncio.sleep(idle_s)
                async with self.lock:
                    if not self._dm_pinned:
                        await self._teardown_locked()
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.debug("SharedBrowserManager idle teardown error: %s", exc)

        self._idle_task = asyncio.create_task(_watcher())

    def _estimate_rss_mb(self) -> float:
        if self._rss_provider is not None:
            try:
                return float(self._rss_provider())
            except Exception:
                return 0.0
        pid = self._browser_pid
        if pid is None or pid <= 0:
            return 0.0
        if self._browser_create_time is not None and not _is_same_process_alive(
            pid, self._browser_create_time
        ):
            return 0.0
        try:
            import psutil  # type: ignore[import-not-found]

            proc = psutil.Process(pid)
            total = proc.memory_info().rss
            for child in proc.children(recursive=True):
                try:
                    total += child.memory_info().rss
                except Exception:
                    continue
            return total / (1024 * 1024)
        except ImportError:
            pass
        except Exception:
            pass
        try:
            if sys.platform == "win32":
                total_bytes = _win32_get_process_tree_rss_bytes(pid)
            else:
                total_bytes = _posix_get_process_tree_rss_bytes(pid)
            return total_bytes / (1024 * 1024) if total_bytes > 0 else 0.0
        except Exception:
            return 0.0

    async def _reap_browser_pid(self) -> None:
        pid = self._browser_pid
        expected_ctime = self._browser_create_time
        self._browser_pid = None
        self._browser_create_time = None
        if pid is None or pid <= 0 or pid == os.getpid():
            return
        try:
            still_alive = await asyncio.to_thread(
                _is_same_process_alive, pid, expected_ctime
            )
            if not still_alive:
                return
            if sys.platform == "win32":
                proc = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/PID",
                    str(pid),
                    "/T",
                    "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)),
                )
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except Exception:
                        pass
            else:
                os.kill(pid, signal.SIGKILL)
        except Exception:
            pass

    async def _teardown_locked(self) -> None:
        self._cancel_idle_timer()
        ctx = self._context
        if ctx is not None and self.is_logged_in:
            try:
                cookies_fn = getattr(ctx, "cookies", None)
                if callable(cookies_fn):
                    cookies = await asyncio.wait_for(
                        cookies_fn(DOUYIN_HOME_URL), timeout=3.0
                    )
                    if _has_valid_sessionid(cookies) and isinstance(cookies, list):
                        self._save_cookie_cache(cookies)
            except Exception as exc:
                logger.debug("Pre-teardown Douyin cookie cache flush skipped: %s", exc)
        login_page = self._login_page
        self._login_page = None
        chat_page = self._chat_page
        self._chat_page = None
        self._context = None
        pw_mgr = self._pw_manager
        self._pw_manager = None
        self._playwright = None
        self._cdp_endpoint = ""
        self.runs_since_start = 0
        self.active_browser_channel = ""
        self._effective_headless = None

        for page in (login_page, chat_page):
            if page is not None:
                try:
                    await page.close()
                except Exception:
                    pass
        if ctx is not None:
            try:
                await ctx.close()
            except Exception as exc:
                logger.debug("Error closing SharedBrowserManager context: %s", exc)
        if pw_mgr is not None:
            try:
                await pw_mgr.__aexit__(None, None, None)
            except Exception as exc:
                logger.debug("Error exiting Patchright manager: %s", exc)
        reap_result = self._reap_browser_pid()
        if inspect.isawaitable(reap_result):
            await reap_result

    def _should_recycle_locked(self, *, rss_mb: float | None = None) -> str:
        if self._context is None:
            return ""
        browser = getattr(self._context, "browser", None)
        if browser is not None:
            is_conn = getattr(browser, "is_connected", None)
            if callable(is_conn):
                try:
                    if not is_conn():
                        return "browser_disconnected"
                except Exception:
                    return "browser_disconnected"

        now_dt = self._now_dt_fn()
        today_str = now_dt.strftime("%Y-%m-%d")
        if (
            now_dt.hour == self.config.dm_daily_recycle_hour
            and self._last_daily_recycle_date != today_str
            and self.last_recycle_at > 0
            and (self._clock() - self.last_recycle_at) > 3600
        ):
            self._last_daily_recycle_date = today_str
            return f"daily_quiet_hour({self.config.dm_daily_recycle_hour:02d}:00)"

        eff_rss_mb = self._estimate_rss_mb() if rss_mb is None else float(rss_mb)
        if eff_rss_mb > 0 and eff_rss_mb >= self.config.dm_max_rss_mb:
            return f"rss_limit({eff_rss_mb:.0f}MB>={self.config.dm_max_rss_mb}MB)"

        max_runs = int(self.config.browser_max_runs_before_restart)
        if (
            not self._dm_pinned
            and max_runs > 0
            and self.runs_since_start >= max_runs
        ):
            return f"run_limit({self.runs_since_start})"

        return ""

    async def _try_reconnect_over_cdp_locked(self) -> Any | None:
        """Attempt to reattach to an already-alive local browser process via loopback CDP.

        Preserves the same browser process, profile, cookies, and fingerprint without relaunching
        or killing the process. Strictly restricted to loopback CDP endpoints.
        """
        pid = self._browser_pid
        if pid is None or pid <= 0:
            return None
        try:
            alive = await asyncio.to_thread(_is_same_process_alive, pid, self._browser_create_time)
        except Exception:
            alive = False
        if not alive:
            return None

        cdp_url = _validate_loopback_cdp_url(self._cdp_endpoint) or _read_loopback_cdp_endpoint(
            self._profile_dir_path()
        )
        if not cdp_url:
            return None

        owned_pw_mgr: Any = None
        pw = self._playwright
        if pw is None:
            try:
                factory = self._playwright_factory or _import_patchright_async()
                owned_pw_mgr = factory()
                pw = await owned_pw_mgr.__aenter__()
            except Exception as exc:
                logger.debug("Local CDP reconnect skipped (Playwright unavailable): %s", exc)
                if owned_pw_mgr is not None:
                    try:
                        await owned_pw_mgr.__aexit__(None, None, None)
                    except Exception:
                        pass
                return None

        connect_fn = getattr(getattr(pw, "chromium", None), "connect_over_cdp", None)
        if not callable(connect_fn):
            if owned_pw_mgr is not None:
                try:
                    await owned_pw_mgr.__aexit__(None, None, None)
                except Exception:
                    pass
            return None

        try:
            try:
                reattached_browser = await connect_fn(cdp_url, timeout=5000)
            except TypeError:
                reattached_browser = await connect_fn(cdp_url)
        except Exception as exc:
            logger.debug("Local CDP reconnect to %s failed: %s", cdp_url, exc)
            if owned_pw_mgr is not None:
                try:
                    await owned_pw_mgr.__aexit__(None, None, None)
                except Exception:
                    pass
            return None

        contexts = list(getattr(reattached_browser, "contexts", ()) or ())
        if not contexts:
            try:
                close_b = getattr(reattached_browser, "close", None)
                if callable(close_b):
                    await close_b()
            except Exception:
                pass
            if owned_pw_mgr is not None:
                try:
                    await owned_pw_mgr.__aexit__(None, None, None)
                except Exception:
                    pass
            return None

        reattached_ctx = contexts[0]
        if owned_pw_mgr is not None:
            self._pw_manager = owned_pw_mgr
            self._playwright = pw
        self._context = reattached_ctx
        self._chat_page = None
        self._login_page = None
        self._cdp_endpoint = cdp_url
        self.cdp_reconnected_count += 1
        self._disconnect_cooldown_until = 0.0
        self._disconnect_recycle_timestamps.clear()
        logger.info(
            "Reattached SharedBrowserManager via local CDP without relaunching browser "
            "(endpoint=%s, pid=%s, count=%d).",
            cdp_url,
            pid,
            self.cdp_reconnected_count,
        )
        return reattached_ctx

    async def _ensure_context_locked(self, *, bypass_disconnect_cooldown: bool = False) -> Any:
        if self.is_shutting_down:
            raise BrowserUnavailableError("SharedBrowserManager is shutting down.")
        if not self.config.browser_enabled:
            raise BrowserUnavailableError("Browser backend is disabled in config.")

        rss_mb: float | None = None
        if self._context is not None and self._rss_provider is None:
            rss_mb = await asyncio.to_thread(self._estimate_rss_mb)
        recycle_reason = self._should_recycle_locked(rss_mb=rss_mb)
        allow_rebuild_now = bool(bypass_disconnect_cooldown)

        if recycle_reason == "browser_disconnected":
            reattached = await self._try_reconnect_over_cdp_locked()
            if reattached is None:
                rem = 0.0 if bypass_disconnect_cooldown else self.disconnect_cooldown_remaining_s()
                if rem > 0:
                    logger.info(
                        "Skipping SharedBrowserManager rebuild after browser_disconnected "
                        "(cooldown %.1fs remaining).",
                        rem,
                    )
                    await self._teardown_locked()
                    raise BrowserUnavailableError(
                        f"共享浏览器刚因断连回收，为避免频繁重建触发抖音安全验证，冷却退避 {int(rem + 0.99)} 秒后再重连"
                    )
                now_ts = float(self._clock())
                self._prune_disconnect_timestamps(now_ts)
                self._disconnect_recycle_timestamps.append(now_ts)
                recent_n = len(self._disconnect_recycle_timestamps)
                self.disconnect_recycle_count += 1
                cooldown_s = min(
                    float(self._disconnect_backoff_max_s),
                    float(self._disconnect_backoff_base_s) * (2 ** min(recent_n - 1, 3)),
                )
                self._disconnect_cooldown_until = now_ts + cooldown_s
                if recent_n >= int(self._disconnect_storm_threshold):
                    logger.warning(
                        "SharedBrowserManager 频繁断连告警：近 %.0f 分钟已发生 %d 次 "
                        "browser_disconnected 回收（累计 %d 次），已进入 %.0fs 冷却退避以防触发抖音风控。",
                        float(self._disconnect_window_s) / 60.0,
                        recent_n,
                        self.disconnect_recycle_count,
                        cooldown_s,
                    )
                allow_rebuild_now = True
                logger.info("Recycling SharedBrowserManager (%s).", recycle_reason)
                await self._teardown_locked()
        elif recycle_reason:
            allow_rebuild_now = True
            logger.info("Recycling SharedBrowserManager (%s).", recycle_reason)
            await self._teardown_locked()

        if self._context is not None:
            if self._pending_cookie_wipe:
                clear_fn = getattr(self._context, "clear_cookies", None)
                if callable(clear_fn):
                    try:
                        await asyncio.wait_for(clear_fn(), timeout=3.0)
                    except Exception:
                        pass
                self._clear_cookie_cache()
                self._pending_cookie_wipe = False
                self.is_logged_in = False
                self.account_verified = False
            return self._context

        if not allow_rebuild_now:
            rem = self.disconnect_cooldown_remaining_s()
            if rem > 0:
                raise BrowserUnavailableError(
                    f"共享浏览器刚因断连回收，为避免频繁重建触发抖音安全验证，冷却退避 {int(rem + 0.99)} 秒后再重连"
                )

        if self._pending_cookie_wipe:
            self._wipe_persisted_profile_cookies()
            self._clear_cookie_cache()

        factory = self._playwright_factory or _import_patchright_async()
        profile_dir = self._resolve_user_data_dir()

        pw_mgr = factory()
        try:
            pw = await pw_mgr.__aenter__()
            proxy_cfg, proxy_args = resolve_playwright_proxy(self.config)
            ctx, active_channel, effective_headless = await launch_persistent_browser_context(
                pw,
                profile_dir=profile_dir,
                preferred_channel=self.config.browser_channel or "msedge",
                headless=bool(self.config.browser_headless),
                viewport={"width": 1440, "height": 900},
                base_args=[*DEFAULT_BROWSER_ARGS, *proxy_args],
                proxy=proxy_cfg,
            )
        except BrowserUnavailableError:
            try:
                await pw_mgr.__aexit__(None, None, None)
            except Exception:
                pass
            raise
        except Exception as exc:
            try:
                await pw_mgr.__aexit__(None, None, None)
            except Exception:
                pass
            concise = " ".join(str(exc).split())[:140]
            raise BrowserUnavailableError(
                f"内置浏览器初始化失败（{self.config.browser_channel}）：{concise}。"
                "请点击重试，或直接使用下方「应急导入」粘贴抖音网页登录凭证。"
            ) from exc

        self._pw_manager = pw_mgr
        self._playwright = pw
        self._context = ctx
        self.context_generation += 1
        self._cdp_endpoint = _read_loopback_cdp_endpoint(profile_dir)
        self.active_browser_channel = active_channel
        self._effective_headless = effective_headless
        self.runs_since_start = 0
        self.last_recycle_at = self._clock()
        self._last_daily_recycle_date = self._now_dt_fn().strftime("%Y-%m-%d")

        proc = getattr(getattr(ctx, "browser", None), "_impl_obj", None)
        pid = getattr(getattr(proc, "_process", None), "pid", None)
        self._browser_pid = int(pid) if isinstance(pid, int) and pid > 0 else None
        self._browser_create_time = (
            await asyncio.to_thread(_get_process_create_time, self._browser_pid)
            if self._browser_pid is not None
            else None
        )

        if self._pending_cookie_wipe:
            clear_fn = getattr(ctx, "clear_cookies", None)
            if callable(clear_fn):
                try:
                    await asyncio.wait_for(clear_fn(), timeout=3.0)
                except Exception:
                    pass
            self._clear_cookie_cache()
            self._pending_cookie_wipe = False
            self.is_logged_in = False
            self.account_verified = False
            return ctx

        # Auto-inject offline cached Douyin cookies into a freshly launched context when not logged in
        cached_cookies = self._load_cookie_cache()
        if cached_cookies and _has_valid_sessionid(cached_cookies):
            try:
                if not await self._check_login_cookies_locked():
                    add_fn = getattr(ctx, "add_cookies", None)
                    if callable(add_fn):
                        await add_fn(cached_cookies)
                        self.last_cookie_inject_at = float(self._clock())
                        await self._check_login_cookies_locked()
                        logger.info(
                            "Auto-injected %d cached Douyin cookie(s) into fresh browser context.",
                            len(cached_cookies),
                        )
            except Exception as exc:
                logger.debug("Failed to auto-inject cached Douyin cookies: %s", exc)
        return ctx

    @asynccontextmanager
    async def temp_tab(
        self,
        *,
        viewport: dict[str, int] | None = None,
    ) -> AsyncIterator[Any]:
        async with self.lock:
            prev_holder = self._lock_holder
            self._lock_holder = "temp_tab"
            try:
                self._cancel_idle_timer()
                ctx = await self._ensure_context_locked()
                self.runs_since_start += 1
                page = await ctx.new_page()
                try:
                    if viewport and hasattr(page, "set_viewport_size"):
                        await page.set_viewport_size(viewport)
                    yield page
                finally:
                    try:
                        await page.close()
                    except Exception:
                        pass
                    self._schedule_idle_close()
            finally:
                self._lock_holder = prev_holder

    async def _ensure_chat_page_locked(self, *, ensure_url: bool = True) -> Any:
        ctx = await self._ensure_context_locked()
        page = self._chat_page
        page_closed = False
        if page is not None:
            is_closed_fn = getattr(page, "is_closed", None)
            if callable(is_closed_fn):
                try:
                    page_closed = bool(is_closed_fn())
                except Exception:
                    page_closed = True
        if page is None or page_closed:
            existing_pages = list(getattr(ctx, "pages", ()) or ())
            reuse = None
            for p in existing_pages:
                if p is self._login_page:
                    continue
                url = str(getattr(p, "url", "") or "")
                if "/chat" in url or url in ("", "about:blank"):
                    reuse = p
                    break
            page = reuse if reuse is not None else await ctx.new_page()
            if hasattr(page, "set_viewport_size"):
                try:
                    await page.set_viewport_size({"width": 1440, "height": 900})
                except Exception:
                    pass
            self._chat_page = page

        if ensure_url:
            cur_url = str(getattr(page, "url", "") or "")
            if "/chat" not in cur_url:
                await page.goto(
                    DOUYIN_CHAT_URL,
                    wait_until="domcontentloaded",
                    timeout=int(self.config.browser_nav_timeout_s * 1000),
                )
        return page

    @asynccontextmanager
    async def chat_tab(self, *, ensure_url: bool = True) -> AsyncIterator[Any]:
        async with self.lock:
            prev_holder = self._lock_holder
            self._lock_holder = "chat_tab"
            try:
                self._cancel_idle_timer()
                page = await self._ensure_chat_page_locked(ensure_url=ensure_url)
                try:
                    yield page
                finally:
                    self._schedule_idle_close()
            finally:
                self._lock_holder = prev_holder

    # ------------------------------------------------------------------
    # Login, In-Memory QR Capture, Logout & Cookie Import
    # ------------------------------------------------------------------

    async def _check_login_cookies_locked(self) -> bool:
        if self._pending_cookie_wipe:
            if self._context is not None:
                clear_fn = getattr(self._context, "clear_cookies", None)
                if callable(clear_fn):
                    try:
                        await asyncio.wait_for(clear_fn(), timeout=3.0)
                    except Exception:
                        pass
            self._clear_cookie_cache()
            self._pending_cookie_wipe = False
            self.is_logged_in = False
            self.account_verified = False
            return False
        if self._context is None:
            self.is_logged_in = False
            return False
        try:
            cookies = await self._context.cookies(DOUYIN_HOME_URL)
        except Exception:
            cookies = []
        logged_in = _has_valid_sessionid(cookies)
        self.is_logged_in = logged_in
        if logged_in and isinstance(cookies, list) and cookies:
            self._save_cookie_cache(cookies)
        return logged_in

    async def check_login_session(self, *, launch_if_needed: bool = False) -> bool:
        """Check whether persistent Edge context (or offline cache) holds non-empty `sessionid` cookie."""
        async with self.lock:
            prev_holder = self._lock_holder
            self._lock_holder = "check_session"
            try:
                if self._pending_cookie_wipe:
                    if self._context is None:
                        self._wipe_persisted_profile_cookies()
                        self._clear_cookie_cache()
                        self._pending_cookie_wipe = False
                        self.is_logged_in = False
                        self.account_verified = False
                        return False
                    return await self._check_login_cookies_locked()
                if self._context is None:
                    cached_logged_in = _has_valid_sessionid(self._load_cookie_cache())
                    if cached_logged_in:
                        meta = self._load_cookie_cache_meta()
                        if meta:
                            if meta.get("uid") and not self.self_uid:
                                self.self_uid = str(meta["uid"])
                            if meta.get("nickname") and not self.self_nickname:
                                self.self_nickname = str(meta["nickname"])
                            if meta.get("avatar") and not self.self_avatar:
                                self.self_avatar = str(meta["avatar"])
                            if meta.get("verified"):
                                self.account_verified = True
                    if (
                        not launch_if_needed
                        or not self.config.browser_enabled
                        or self.is_shutting_down
                        or self.captcha_tripped
                        or not (self._has_persisted_profile() or cached_logged_in)
                    ):
                        self.is_logged_in = bool(
                            cached_logged_in
                            and not self.is_shutting_down
                            and not self.captcha_tripped
                        )
                        return self.is_logged_in
                    try:
                        await self._ensure_context_locked()
                    except Exception as exc:
                        logger.debug("Cold-start login session check could not launch browser: %s", exc)
                        self.is_logged_in = cached_logged_in
                        return self.is_logged_in
                    logged_in = await self._check_login_cookies_locked()
                    if not logged_in:
                        self._schedule_idle_close()
                    return logged_in
                return await self._check_login_cookies_locked()
            finally:
                self._lock_holder = prev_holder

    async def _page_has_captcha(self, page: Any) -> str | None:
        cur_url = str(getattr(page, "url", "") or "").lower()
        for hint in _CAPTCHA_URL_HINTS:
            if hint in cur_url:
                return f"Captcha URL detected ({hint})"
        locator_fn = getattr(page, "locator", None)
        if callable(locator_fn):
            for sel in CAPTCHA_DOM_SELECTORS:
                try:
                    loc = locator_fn(sel)
                    if await loc.count() > 0:
                        first = loc.first if hasattr(loc, "first") else loc
                        is_vis = getattr(first, "is_visible", None)
                        if not callable(is_vis) or await is_vis():
                            return f"Captcha/verification element visible ({sel})"
                except Exception:
                    continue
        return None

    async def _read_self_user_info(self, page: Any) -> tuple[str, str]:
        self._last_page_profile_status_code = None
        try:
            info = await page.evaluate(
                """() => {
                    const u = window.userInfoStore && window.userInfoStore.curLoginUserInfo;
                    if (!u) return {uid: '', nickname: '', avatar: ''};
                    let avatar = '';
                    if (u.avatarThumb && Array.isArray(u.avatarThumb.urlList) && u.avatarThumb.urlList[0]) {
                        avatar = String(u.avatarThumb.urlList[0]);
                    } else if (u.avatar_thumb && Array.isArray(u.avatar_thumb.url_list) && u.avatar_thumb.url_list[0]) {
                        avatar = String(u.avatar_thumb.url_list[0]);
                    } else if (typeof u.avatarUrl === 'string') {
                        avatar = u.avatarUrl;
                    }
                    return {
                        uid: String(u.uid || u.userId || u.id || ''),
                        nickname: String(u.nickname || u.nickName || ''),
                        avatar: avatar,
                    };
                }"""
            )
            if isinstance(info, Mapping):
                uid = str(info.get("uid") or "").strip()
                nick = str(info.get("nickname") or "").strip()
                avatar = str(info.get("avatar") or "").strip()
                if uid:
                    self.self_uid = uid
                if nick:
                    self.self_nickname = nick
                if avatar:
                    self.self_avatar = avatar
                if uid or nick:
                    self.account_verified = True
                    return self.self_uid, self.self_nickname
        except Exception:
            pass

        # Same-origin in-page fetch fallback when userInfoStore has not hydrated yet
        try:
            fetched = await page.evaluate(
                """async () => {
                    try {
                        const r = await fetch(
                            '/aweme/v1/web/user/profile/self/?device_platform=webapp&aid=6383&channel=channel_pc_web',
                            { credentials: 'include' }
                        );
                        if (!r || !r.ok) return { status_code: -1, uid: '', nickname: '', avatar: '' };
                        const j = await r.json();
                        const sc = typeof j.status_code === 'number' ? j.status_code : -1;
                        const u = (j && (j.user || j.user_profile || (j.data && j.data.user))) || {};
                        let avatar = '';
                        if (u.avatar_thumb && Array.isArray(u.avatar_thumb.url_list) && u.avatar_thumb.url_list[0]) {
                            avatar = String(u.avatar_thumb.url_list[0]);
                        } else if (u.avatarThumb && Array.isArray(u.avatarThumb.urlList) && u.avatarThumb.urlList[0]) {
                            avatar = String(u.avatarThumb.urlList[0]);
                        } else if (typeof u.avatar_url === 'string') {
                            avatar = u.avatar_url;
                        }
                        return {
                            status_code: sc,
                            status_msg: String(j.status_msg || ''),
                            uid: String(u.uid || u.user_id || u.id || ''),
                            nickname: String(u.nickname || u.nick_name || ''),
                            avatar: avatar,
                        };
                    } catch (_e) {
                        return { status_code: -1, uid: '', nickname: '', avatar: '' };
                    }
                }"""
            )
            if isinstance(fetched, Mapping):
                raw_sc = fetched.get("status_code")
                if raw_sc is not None and not isinstance(raw_sc, bool):
                    try:
                        self._last_page_profile_status_code = int(raw_sc)
                    except (TypeError, ValueError):
                        self._last_page_profile_status_code = None
                uid = str(fetched.get("uid") or "").strip()
                nick = str(fetched.get("nickname") or "").strip()
                avatar = str(fetched.get("avatar") or "").strip()
                if uid:
                    self.self_uid = uid
                if nick:
                    self.self_nickname = nick
                if avatar:
                    self.self_avatar = avatar
                if uid or nick:
                    self.account_verified = True
        except Exception:
            pass
        return self.self_uid, self.self_nickname

    async def _capture_qr_core_locked(
        self,
        *,
        out_png_path: Path | None = None,
    ) -> tuple[bytes | None, DmLoginResult]:
        # Manual interactive QR login should never be blocked by a historical disconnect backoff.
        self._disconnect_cooldown_until = 0.0
        ctx = await self._ensure_context_locked(bypass_disconnect_cooldown=True)

        if await self._check_login_cookies_locked():
            page = await self._ensure_chat_page_locked(ensure_url=True)
            uid, nick = await self._read_self_user_info(page)
            if uid or nick:
                await self._check_login_cookies_locked()
            self._dm_pinned = True
            return None, DmLoginResult(
                ok=True,
                platform="douyin",
                self_uid=uid,
                self_nickname=nick,
                avatar=self.self_avatar,
                reason="already_logged_in",
            )

        if self._login_page is not None:
            try:
                await self._login_page.close()
            except Exception:
                pass
            self._login_page = None

        page = await ctx.new_page()
        self._login_page = page

        captured_qr_url = ""
        captured_qr_png: bytes | None = None
        qr_resp_tasks: set[asyncio.Task[Any]] = set()
        listener_attached = False

        async def _consume_qr_response(resp: Any) -> None:
            nonlocal captured_qr_url, captured_qr_png
            try:
                status_attr = getattr(resp, "status", 200)
                status = status_attr() if callable(status_attr) else status_attr
                if isinstance(status, int) and status >= 400:
                    return
                payload: Any = None
                json_fn = getattr(resp, "json", None)
                if callable(json_fn):
                    res = json_fn()
                    payload = await res if inspect.isawaitable(res) else res
                else:
                    text_fn = getattr(resp, "text", None)
                    if callable(text_fn):
                        res = text_fn()
                        raw_txt = await res if inspect.isawaitable(res) else res
                        if isinstance(raw_txt, str) and raw_txt.strip():
                            payload = json.loads(raw_txt)
                url_found, png_found = _extract_douyin_qr_payload(payload)
                if url_found:
                    captured_qr_url = url_found
                if png_found is not None and len(png_found) > 500:
                    captured_qr_png = png_found
                if url_found or png_found is not None:
                    logger.debug(
                        "Intercepted Douyin /get_qrcode response (has_url=%s, png_bytes=%d).",
                        bool(url_found),
                        len(png_found) if png_found is not None else 0,
                    )
            except Exception as exc:
                logger.debug("Failed to parse intercepted Douyin QR response: %s", exc)

        def _on_qr_response(resp: Any) -> None:
            try:
                resp_url = str(getattr(resp, "url", "") or "")
            except Exception:
                return
            if not _is_douyin_qrcode_response_url(resp_url):
                return
            try:
                task = asyncio.create_task(_consume_qr_response(resp))
            except RuntimeError:
                return
            qr_resp_tasks.add(task)
            task.add_done_callback(qr_resp_tasks.discard)

        async def _drain_qr_resp_tasks(timeout_s: float = 0.25) -> None:
            pending = [t for t in list(qr_resp_tasks) if not t.done()]
            if not pending:
                return
            try:
                await asyncio.wait(pending, timeout=max(0.02, float(timeout_s)))
            except Exception:
                pass

        on_fn = getattr(page, "on", None)
        if callable(on_fn):
            try:
                on_fn("response", _on_qr_response)
                listener_attached = True
            except Exception as exc:
                logger.debug("Could not attach Douyin QR response listener: %s", exc)

        try:
            nav_timeout_ms = min(
                20_000,
                max(12_000, int(float(self.config.browser_nav_timeout_s) * 1000)),
            )
            try:
                await page.goto(
                    DOUYIN_HOME_URL,
                    wait_until="domcontentloaded",
                    timeout=nav_timeout_ms,
                )
            except Exception as exc:
                if _is_timeout_error(exc):
                    logger.debug(
                        "Douyin QR page.goto timed out after %dms; inspecting DOM anyway: %s",
                        nav_timeout_ms,
                        exc,
                    )
                else:
                    raise

            start_mono = time.monotonic()
            deadline = start_mono + float(self._qr_capture_budget_s)
            png_bytes: bytes | None = None
            tried_synth_url = ""
            tried_login_trigger = False
            tried_qr_tab = False
            tried_chat_fallback = False

            while time.monotonic() < deadline:
                captcha_hit = await self._page_has_captcha(page)
                if captcha_hit:
                    self.mark_captcha(captcha_hit)
                    raise CaptchaError(captcha_hit)

                if await self._check_login_cookies_locked():
                    uid, nick = await self._read_self_user_info(page)
                    lp = self._login_page
                    self._login_page = None
                    if lp is not None:
                        try:
                            await lp.close()
                        except Exception:
                            pass
                    return None, DmLoginResult(
                        ok=True,
                        platform="douyin",
                        self_uid=uid,
                        self_nickname=nick,
                        avatar=self.self_avatar,
                        reason="already_logged_in",
                    )

                if qr_resp_tasks:
                    await _drain_qr_resp_tasks(0.15)
                if captured_qr_png is not None and len(captured_qr_png) > 500:
                    png_bytes = captured_qr_png
                    if out_png_path is not None:
                        out_png_path.write_bytes(png_bytes)
                    break
                if not png_bytes and captured_qr_url and captured_qr_url != tried_synth_url:
                    tried_synth_url = captured_qr_url
                    synth_png = await asyncio.to_thread(_render_qr_url_png, captured_qr_url)
                    if synth_png:
                        png_bytes = synth_png
                        if out_png_path is not None:
                            out_png_path.write_bytes(png_bytes)
                        break

                locator_fn = getattr(page, "locator", None)
                if callable(locator_fn):
                    for sel in _STRICT_QR_IMAGE_SELECTORS:
                        try:
                            loc = locator_fn(sel)
                            if await loc.count() <= 0:
                                continue
                            target = loc.first if hasattr(loc, "first") else loc
                            is_vis = getattr(target, "is_visible", None)
                            if callable(is_vis) and not await is_vis():
                                continue

                            # Fast-path direct base64 data:image extraction (zero screenshot hang)
                            src_attr = await _try_get_attr(target, "src", timeout_ms=1_500)
                            if src_attr:
                                fast_png = extract_data_uri_png(src_attr, min_bytes=500)
                                if fast_png:
                                    png_bytes = fast_png
                                    if out_png_path is not None:
                                        out_png_path.write_bytes(png_bytes)
                                    break

                            shot = await _safe_screenshot(
                                target,
                                out_png_path=out_png_path,
                                timeout_ms=8_000,
                            )
                            if shot:
                                png_bytes = shot
                                break
                        except Exception:
                            continue
                if png_bytes:
                    if qr_resp_tasks and not captured_qr_url:
                        await _drain_qr_resp_tasks(0.6)
                    break

                elapsed = time.monotonic() - start_mono
                if elapsed >= float(self._qr_login_trigger_delay_s):
                    if not tried_login_trigger:
                        tried_login_trigger = True
                        clicked_login = await _try_click_first_visible(
                            page, _LOGIN_TRIGGER_SELECTORS, timeout_ms=1_200
                        )
                        if clicked_login:
                            await asyncio.sleep(min(0.4, float(self._qr_poll_interval_s)))
                    if not tried_qr_tab:
                        tried_qr_tab = True
                        await _try_click_first_visible(
                            page, _QR_TAB_SELECTORS, timeout_ms=1_200
                        )

                if elapsed >= float(self._qr_chat_fallback_delay_s) and not tried_chat_fallback:
                    tried_chat_fallback = True
                    cur_url = str(getattr(page, "url", "") or "").lower()
                    if "/chat" not in cur_url:
                        rem_ms = max(
                            4_000,
                            min(10_000, int((deadline - time.monotonic()) * 1000)),
                        )
                        try:
                            await page.goto(
                                DOUYIN_CHAT_URL,
                                wait_until="domcontentloaded",
                                timeout=rem_ms,
                            )
                        except Exception as exc:
                            if not _is_timeout_error(exc):
                                logger.debug(
                                    "Douyin QR fallback navigation to /chat failed: %s", exc
                                )
                        tried_qr_tab = False

                await asyncio.sleep(max(0.02, float(self._qr_poll_interval_s)))

            if qr_resp_tasks and (not png_bytes or not captured_qr_url):
                await _drain_qr_resp_tasks(0.6)
            if not png_bytes and captured_qr_png is not None and len(captured_qr_png) > 500:
                png_bytes = captured_qr_png
                if out_png_path is not None:
                    out_png_path.write_bytes(png_bytes)
            if not png_bytes and captured_qr_url and captured_qr_url != tried_synth_url:
                tried_synth_url = captured_qr_url
                synth_png = await asyncio.to_thread(_render_qr_url_png, captured_qr_url)
                if synth_png:
                    png_bytes = synth_png
                    if out_png_path is not None:
                        out_png_path.write_bytes(png_bytes)

            if not png_bytes:
                locator_fn = getattr(page, "locator", None)
                if callable(locator_fn):
                    for sel in _BROAD_QR_CONTAINER_SELECTORS:
                        try:
                            loc = locator_fn(sel)
                            if await loc.count() <= 0:
                                continue
                            target = loc.first if hasattr(loc, "first") else loc
                            is_vis = getattr(target, "is_visible", None)
                            if callable(is_vis) and not await is_vis():
                                continue
                            shot = await _safe_screenshot(
                                target,
                                out_png_path=out_png_path,
                                timeout_ms=8_000,
                            )
                            if shot:
                                png_bytes = shot
                                break
                        except Exception:
                            continue

            if not png_bytes:
                try:
                    png_bytes = await _safe_screenshot(
                        page,
                        out_png_path=out_png_path,
                        timeout_ms=8_000,
                    )
                except Exception as exc:
                    logger.debug("Douyin QR fallback full-page screenshot failed: %s", exc)
                    png_bytes = None
                if png_bytes and len(png_bytes) > 250 * 1024:
                    downscaled = _downscale_png_bytes(png_bytes, max_width=640)
                    if downscaled != png_bytes:
                        png_bytes = downscaled
                        if out_png_path is not None:
                            out_png_path.write_bytes(png_bytes)

            if not png_bytes:
                lp = self._login_page
                self._login_page = None
                if lp is not None:
                    try:
                        await lp.close()
                    except Exception:
                        pass
                return None, DmLoginResult(
                    ok=False, platform="douyin", reason="qr_capture_failed"
                )

            return png_bytes, DmLoginResult(
                ok=True,
                platform="douyin",
                reason="qr_captured",
                qr_path=str(out_png_path) if out_png_path is not None else "",
                qr_url=captured_qr_url,
            )
        except BaseException:
            lp = self._login_page
            self._login_page = None
            if lp is not None:
                try:
                    await lp.close()
                except Exception:
                    pass
            raise
        finally:
            if listener_attached:
                remove_fn = getattr(page, "remove_listener", None) or getattr(page, "off", None)
                if callable(remove_fn):
                    try:
                        remove_fn("response", _on_qr_response)
                    except Exception:
                        pass
            for task in list(qr_resp_tasks):
                if not task.done():
                    task.cancel()
            qr_resp_tasks.clear()

    async def _run_qr_capture_serialized(
        self,
        *,
        out_png_path: Path | None,
    ) -> tuple[bytes | None, DmLoginResult]:
        await self.cancel_active_qr_capture(wait_s=2.5)
        try:
            await asyncio.wait_for(
                self.lock.acquire(), timeout=float(self._qr_lock_timeout_s)
            )
        except asyncio.TimeoutError as exc:
            holder = self._lock_holder
            suffix = f"（当前操作：{holder}）" if holder else ""
            raise BrowserUnavailableError(
                f"内置浏览器当前正忙{suffix}，请等待几秒后重试"
            ) from exc
        current = asyncio.current_task()
        prev_holder = self._lock_holder
        self._lock_holder = "qr_capture"
        self._active_qr_task = current
        try:
            self._cancel_idle_timer()
            return await self._capture_qr_core_locked(out_png_path=out_png_path)
        finally:
            if self._active_qr_task is current:
                self._active_qr_task = None
            self._lock_holder = prev_holder
            self.lock.release()

    async def capture_login_qr_bytes(self) -> tuple[bytes | None, DmLoginResult]:
        """Capture Douyin login QR as in-memory PNG bytes for WebUI base64 rendering."""
        return await self._run_qr_capture_serialized(out_png_path=None)

    async def capture_login_qr(self, out_png_path: str | Path) -> DmLoginResult:
        """Capture Douyin login QR screenshot to `out_png_path`."""
        target_png = Path(out_png_path)
        target_png.parent.mkdir(parents=True, exist_ok=True)
        _bytes, res = await self._run_qr_capture_serialized(out_png_path=target_png)
        return res

    async def poll_login_once(self) -> DmLoginResult:
        """Single non-blocking login poll step (ideal for WebUI `GET auth/douyin/qr/poll`)."""
        async with self.lock:
            prev_holder = self._lock_holder
            self._lock_holder = "qr_poll"
            try:
                if self._context is None:
                    return DmLoginResult(ok=False, platform="douyin", reason="browser_closed")
                if self._login_page is not None:
                    captcha_hit = await self._page_has_captcha(self._login_page)
                    if captcha_hit:
                        self.mark_captcha(captcha_hit)
                        raise CaptchaError(captcha_hit)

                if await self._check_login_cookies_locked():
                    if self._login_page is not None:
                        try:
                            btn = self._login_page.locator(TRUST_LOGIN_CANCEL_SEL)
                            if await btn.count() > 0:
                                first = btn.first if hasattr(btn, "first") else btn
                                await first.click(timeout=3000)
                        except Exception:
                            pass
                        try:
                            await self._login_page.close()
                        except Exception:
                            pass
                        self._login_page = None

                    chat_page = await self._ensure_chat_page_locked(ensure_url=True)
                    uid, nick = await self._read_self_user_info(chat_page)
                    if uid or nick:
                        await self._check_login_cookies_locked()
                    self.clear_captcha()
                    self._dm_pinned = True
                    return DmLoginResult(
                        ok=True,
                        platform="douyin",
                        self_uid=uid,
                        self_nickname=nick,
                        avatar=self.self_avatar,
                        reason="logged_in",
                    )
                return DmLoginResult(ok=False, platform="douyin", reason="waiting")
            finally:
                self._lock_holder = prev_holder

    async def wait_for_login_session(
        self,
        *,
        timeout_s: int | None = None,
        poll_interval_s: float = 2.0,
    ) -> DmLoginResult:
        limit_s = (
            self.config.dm_login_timeout_s if timeout_s is None else max(1, int(timeout_s))
        )
        deadline = time.monotonic() + float(limit_s)

        while time.monotonic() < deadline:
            res = await self.poll_login_once()
            if res.ok or res.reason == "browser_closed":
                return res
            await asyncio.sleep(max(0.05, float(poll_interval_s)))

        async with self.lock:
            if self._login_page is not None:
                try:
                    await self._login_page.close()
                except Exception:
                    pass
                self._login_page = None
        return DmLoginResult(ok=False, platform="douyin", reason="login_timeout")

    async def import_cookies(self, raw_cookie_str: str) -> DmLoginResult:
        cookies = parse_cookies(raw_cookie_str)
        if not cookies:
            return DmLoginResult(
                ok=False, platform="douyin", reason="no_valid_cookies_parsed"
            )
        if not _has_valid_sessionid(cookies):
            return DmLoginResult(
                ok=False,
                platform="douyin",
                reason="missing_non_empty_sessionid_cookie",
            )

        start_epoch = self._logout_epoch
        await self.cancel_active_qr_capture(wait_s=2.5)

        probe = await self._probe_douyin_account_http(cookies)
        probe_state = str(probe.get("state") or "unverified")
        if probe_state == "invalid":
            return DmLoginResult(
                ok=False,
                platform="douyin",
                reason="cookie_expired_or_invalid",
            )

        http_verified = probe_state == "verified"
        http_uid = str(probe.get("uid") or "").strip()
        http_nick = str(probe.get("nickname") or "").strip()
        http_avatar = str(probe.get("avatar") or "").strip()
        account_meta = {
            "uid": http_uid,
            "nickname": http_nick,
            "avatar": http_avatar,
            "verified": http_verified,
            "verified_at": round(time.time(), 3) if http_verified else 0.0,
        }

        try:
            await asyncio.wait_for(self.lock.acquire(), timeout=12.0)
        except asyncio.TimeoutError:
            if self._logout_epoch != start_epoch:
                return DmLoginResult(
                    ok=False, platform="douyin", reason="logout_interrupted"
                )
            self._save_cookie_cache(cookies, account=account_meta)
            self.is_logged_in = True
            self.self_uid = http_uid
            self.self_nickname = http_nick
            self.self_avatar = http_avatar
            self.account_verified = http_verified
            self.clear_captcha()
            return DmLoginResult(
                ok=True,
                platform="douyin",
                self_uid=self.self_uid,
                self_nickname=self.self_nickname,
                avatar=self.self_avatar,
                reason="cookies_cached_browser_unavailable",
            )

        prev_holder = self._lock_holder
        self._lock_holder = "import_cookies"
        try:
            if self._logout_epoch != start_epoch:
                return DmLoginResult(
                    ok=False, platform="douyin", reason="logout_interrupted"
                )
            self._cancel_idle_timer()
            self._pending_cookie_wipe = False
            self.self_uid = http_uid
            self.self_nickname = http_nick
            self.self_avatar = http_avatar
            self.account_verified = http_verified
            self._save_cookie_cache(cookies, account=account_meta)
            try:
                ctx = await self._ensure_context_locked()
            except BrowserUnavailableError as exc:
                logger.info(
                    "Douyin cookies cached offline while browser is unavailable: %s",
                    str(exc)[:160],
                )
                self.is_logged_in = True
                self.clear_captcha()
                return DmLoginResult(
                    ok=True,
                    platform="douyin",
                    self_uid=self.self_uid,
                    self_nickname=self.self_nickname,
                    avatar=self.self_avatar,
                    reason="cookies_cached_browser_unavailable",
                )

            await ctx.add_cookies(cookies)
            if not await self._check_login_cookies_locked():
                return DmLoginResult(
                    ok=False,
                    platform="douyin",
                    reason="missing_non_empty_sessionid_cookie",
                )

            page_reported_invalid = False
            try:
                chat_page = await asyncio.wait_for(
                    self._ensure_chat_page_locked(ensure_url=True), timeout=12.0
                )
                poll_deadline = time.monotonic() + max(0.0, float(self._import_hydrate_wait_s))
                while True:
                    uid, nick = await self._read_self_user_info(chat_page)
                    if uid or nick:
                        break
                    if self._last_page_profile_status_code == 8 and not http_verified:
                        page_reported_invalid = True
                        break
                    if time.monotonic() >= poll_deadline:
                        break
                    await asyncio.sleep(0.25)
            except Exception as exc:
                logger.debug("Douyin post-import chat hydration skipped: %s", exc)

            if page_reported_invalid:
                self._dm_pinned = False
                self.is_logged_in = False
                self.self_uid = ""
                self.self_nickname = ""
                self.self_avatar = ""
                self.account_verified = False
                self._clear_cookie_cache()
                clear_fn = getattr(ctx, "clear_cookies", None)
                if callable(clear_fn):
                    try:
                        await asyncio.wait_for(clear_fn(), timeout=3.0)
                    except Exception:
                        pass
                return DmLoginResult(
                    ok=False,
                    platform="douyin",
                    reason="cookie_expired_or_invalid",
                )

            if self.self_uid or self.self_nickname:
                self.account_verified = True
            updated_meta = {
                "uid": self.self_uid,
                "nickname": self.self_nickname,
                "avatar": self.self_avatar,
                "verified": bool(self.account_verified),
                "verified_at": round(time.time(), 3) if self.account_verified else 0.0,
            }
            self._save_cookie_cache(cookies, account=updated_meta)
            self.clear_captcha()
            self._dm_pinned = True
            return DmLoginResult(
                ok=True,
                platform="douyin",
                self_uid=self.self_uid,
                self_nickname=self.self_nickname,
                avatar=self.self_avatar,
                reason="cookies_imported",
            )
        finally:
            self._lock_holder = prev_holder
            self.lock.release()

    async def logout(self) -> None:
        """Clear Douyin cookies cleanly & reset login state without ever deadlocking."""
        # Immediate optimistic state reset + cache wipe + cancel active QR task
        self._dm_pinned = False
        self.is_logged_in = False
        self.self_uid = ""
        self.self_nickname = ""
        self.self_avatar = ""
        self.account_verified = False
        self._logout_epoch += 1
        self._clear_cookie_cache()
        await self.cancel_active_qr_capture(wait_s=2.5)

        try:
            await asyncio.wait_for(
                self.lock.acquire(), timeout=max(0.02, float(self._logout_lock_timeout_s))
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Douyin logout timed out waiting for browser lock (holder=%s); "
                "deferring cookie wipe via _pending_cookie_wipe=True.",
                self._lock_holder or "unknown",
            )
            self._pending_cookie_wipe = True
            self._clear_cookie_cache()
            return

        prev_holder = self._lock_holder
        self._lock_holder = "logout"
        try:
            self._dm_pinned = False
            self.is_logged_in = False
            self.self_uid = ""
            self.self_nickname = ""
            self.self_avatar = ""
            self.account_verified = False
            self._pending_cookie_wipe = False
            self._clear_cookie_cache()
            if self._context is not None:
                clear_fn = getattr(self._context, "clear_cookies", None)
                if callable(clear_fn):
                    try:
                        await asyncio.wait_for(clear_fn(), timeout=3.0)
                    except Exception as exc:
                        logger.debug("clear_cookies error during Douyin logout: %s", exc)
            else:
                self._wipe_persisted_profile_cookies()
            if self._login_page is not None:
                try:
                    await self._login_page.close()
                except Exception:
                    pass
                self._login_page = None
            if self._chat_page is not None:
                try:
                    await self._chat_page.close()
                except Exception:
                    pass
                self._chat_page = None
            self._clear_cookie_cache()
            self._schedule_idle_close()
        finally:
            self._lock_holder = prev_holder
            self.lock.release()

    async def recycle(self) -> None:
        async with self.lock:
            self._disconnect_cooldown_until = 0.0
            await self._teardown_locked()
            if self._dm_pinned and not self.is_shutting_down:
                await self._ensure_chat_page_locked(ensure_url=True)

    async def close(self) -> None:
        self.is_shutting_down = True
        self._dm_pinned = False
        async with self.lock:
            await self._teardown_locked()

    async def health_check(self) -> HealthStatus:
        started = time.perf_counter()
        if not self.config.browser_enabled:
            return HealthStatus(
                ok=False,
                component="shared_browser",
                message="Disabled by config (browser_enabled=False)",
            )
        try:
            async with self.temp_tab() as page:
                await page.goto("about:blank", timeout=5000)
                await self._check_login_cookies_locked()
            latency_ms = (time.perf_counter() - started) * 1000.0
            active_ch = self.active_browser_channel or self.config.browser_channel
            eff_hl = (
                self._effective_headless
                if self._effective_headless is not None
                else self.config.browser_headless
            )
            details = self.status_snapshot()
            details["logged_in"] = bool(self.is_logged_in)
            return HealthStatus(
                ok=True,
                component="shared_browser",
                message=(
                    f"OK (Patchright + {active_ch}, "
                    f"headless={eff_hl}, logged_in={self.is_logged_in})"
                ),
                latency_ms=round(latency_ms, 1),
                details=details,
            )
        except Exception as exc:
            latency_ms = (time.perf_counter() - started) * 1000.0
            return HealthStatus(
                ok=False,
                component="shared_browser",
                message=str(exc),
                latency_ms=round(latency_ms, 1),
            )

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "channel": self.config.browser_channel,
            "active_browser_channel": self.active_browser_channel,
            "headless": self.config.browser_headless,
            "effective_headless": (
                self._effective_headless
                if self._effective_headless is not None
                else self.config.browser_headless
            ),
            "context_open": self._context is not None,
            "chat_tab_open": self._chat_page is not None,
            "dm_pinned": self._dm_pinned,
            "is_logged_in": self.is_logged_in,
            "account_verified": bool(self.account_verified),
            "lock_holder": self._lock_holder,
            "self_uid": self.self_uid,
            "self_nickname": self.self_nickname,
            "self_avatar": self.self_avatar,
            "captcha_tripped": self.captcha_tripped,
            "captcha_reason": self.captcha_reason,
            "is_shutting_down": self.is_shutting_down,
            "runs_since_start": self.runs_since_start,
            "last_recycle_at": self.last_recycle_at,
            "rss_mb": round(self._estimate_rss_mb(), 1),
            "context_generation": self.context_generation,
            "disconnect_recycle_count": self.disconnect_recycle_count,
            "recent_disconnect_count": self._prune_disconnect_timestamps(),
            "cdp_reconnected_count": self.cdp_reconnected_count,
            "disconnect_cooldown_remaining_s": round(self.disconnect_cooldown_remaining_s(), 1),
        }

    async def __aenter__(self) -> SharedBrowserManager:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()
