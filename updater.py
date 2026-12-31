from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import unquote, urljoin, urlparse

import requests

from config import APP_VERSION

_VERSION_NUM_RE = re.compile(r"v?(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?", re.IGNORECASE)
_EXE_VERSION_RE = re.compile(r"v?(\d+\.\d+(?:\.\d+)*)", re.IGNORECASE)
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_GITHUB_REPO_RE = re.compile(r"^https?://(?:www\.)?github\.com/([^/]+)/([^/?#]+)", re.IGNORECASE)
_GITEE_REPO_RE = re.compile(r"^https?://(?:www\.)?gitee\.com/([^/]+)/([^/?#]+)", re.IGNORECASE)


@dataclass
class UpdateInfo:
    version: str
    download_url: str
    release_notes: str = ""
    published_at: str = ""
    sha256: str = ""
    file_size: int = 0
    source_type: str = "http_json"  # "http_json" | "github" | "gitee" | "folder"


@dataclass
class UpdateCheckResult:
    has_update: bool
    current_version: str
    latest: Optional[UpdateInfo] = None
    error: str = ""


def normalize_version(ver: str) -> str:
    s = (ver or "").strip()
    if s.lower().startswith("v") and len(s) > 1 and s[1].isdigit():
        s = s[1:]
    return s


def parse_version(ver: str) -> tuple[tuple[int, ...], int, str]:
    """Return sortable tuple: (numeric_parts, is_stable_flag, prerelease_tag).
    Stable releases sort strictly higher than prereleases of the same base version."""
    s = normalize_version(ver)
    m = _VERSION_NUM_RE.search(s)
    if not m:
        return ((0,), 0, s)
    nums = tuple(int(p) for p in m.group(1).split("."))
    # Strip trailing zeros beyond 3 components for consistent comparison (1.2 == 1.2.0)
    parts = list(nums)
    while len(parts) < 3:
        parts.append(0)
    pre = (m.group(2) or "").strip().lower()
    is_stable = 0 if pre else 1
    return (tuple(parts), is_stable, pre)


def is_newer_version(candidate: str, current: str = APP_VERSION) -> bool:
    cand_norm = normalize_version(candidate)
    if not cand_norm:
        return False
    return parse_version(cand_norm) > parse_version(current)


def _is_local_or_lan_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return (
        host in ("localhost", "127.0.0.1", "::1")
        or host.startswith("192.168.")
        or host.startswith("10.")
        or any(host.startswith(f"172.{i}.") for i in range(16, 32))
    )


def _proxies_for(url: str) -> dict | None:
    if _is_local_or_lan_url(url):
        return {"http": None, "https": None}
    return None


def _is_filesystem_source(source: str) -> bool:
    s = source.strip()
    if not s:
        return False
    if s.startswith("\\\\") or s.startswith("//") or s.lower().startswith("file://"):
        return True
    if _WIN_DRIVE_RE.match(s):
        return True
    if not s.lower().startswith(("http://", "https://")) and Path(s).exists():
        return True
    return False


def _to_fs_path(source: str) -> Path:
    s = source.strip()
    if s.lower().startswith("file://"):
        parsed = urlparse(s)
        if parsed.netloc:
            # file://server/share/path -> \\server\share\path
            return Path(f"\\\\{parsed.netloc}{unquote(parsed.path).replace('/', os.sep)}")
        raw = unquote(parsed.path)
        if raw.startswith("/") and len(raw) >= 3 and raw[2] == ":":
            raw = raw[1:]
        return Path(raw)
    return Path(s)


def _parse_manifest_dict(data: dict, base_ref: str, source_type: str) -> UpdateInfo:
    version = normalize_version(str(data.get("version") or data.get("tag_name") or ""))
    if not version:
        raise ValueError("更新清单缺少 version 字段。")

    dl = str(
        data.get("download_url")
        or data.get("url")
        or data.get("exe_url")
        or data.get("asset_url")
        or ""
    ).strip()
    if not dl:
        raise ValueError("更新清单缺少 download_url 字段。")

    # Resolve relative download path against manifest location
    if source_type == "folder":
        if not _is_filesystem_source(dl) and not dl.lower().startswith(("http://", "https://")):
            base_dir = Path(base_ref)
            if base_dir.is_file():
                base_dir = base_dir.parent
            dl = str(base_dir / dl)
    else:
        if not dl.lower().startswith(("http://", "https://")) and not _is_filesystem_source(dl):
            dl = urljoin(base_ref, dl)

    notes = str(
        data.get("notes")
        or data.get("release_notes")
        or data.get("changelog")
        or data.get("body")
        or ""
    ).strip()
    published_at = str(data.get("published_at") or data.get("date") or "").strip()
    sha256 = str(data.get("sha256") or "").strip().lower()
    try:
        file_size = int(data.get("file_size") or data.get("size") or 0)
    except (TypeError, ValueError):
        file_size = 0

    return UpdateInfo(
        version=version,
        download_url=dl,
        release_notes=notes,
        published_at=published_at,
        sha256=sha256,
        file_size=file_size,
        source_type=source_type,
    )


def _pick_release_asset(assets: list[dict]) -> tuple[str, int]:
    """Select the best Windows executable (or zip fallback) from GitHub/Gitee release assets."""
    exe_assets: list[tuple[int, str, int]] = []
    zip_assets: list[tuple[int, str, int]] = []
    for asset in assets or []:
        name = str(asset.get("name") or "")
        dl = str(asset.get("browser_download_url") or asset.get("download_url") or "").strip()
        if not dl:
            continue
        size = int(asset.get("size") or 0)
        low = name.lower()
        priority = 0 if "selectiontranslator" in low else 1
        if low.endswith(".exe"):
            exe_assets.append((priority, dl, size))
        elif low.endswith(".zip"):
            zip_assets.append((priority, dl, size))

    if exe_assets:
        exe_assets.sort(key=lambda item: item[0])
        return exe_assets[0][1], exe_assets[0][2]
    if zip_assets:
        zip_assets.sort(key=lambda item: item[0])
        return zip_assets[0][1], zip_assets[0][2]
    return "", 0


def _check_folder_source(source: str) -> UpdateInfo:
    path = _to_fs_path(source)
    if not path.exists():
        raise FileNotFoundError(f"无法访问共享路径或文件：{path}")

    # 1. Explicit manifest JSON file
    if path.is_file():
        if path.suffix.lower() == ".json":
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            return _parse_manifest_dict(data, str(path), source_type="folder")
        raise ValueError("更新路径不是有效的目录或 JSON 清单文件。")

    # 2. Directory containing version.json / latest.json
    for manifest_name in ("version.json", "latest.json"):
        manifest_path = path / manifest_name
        if manifest_path.is_file():
            data = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            info = _parse_manifest_dict(data, str(manifest_path), source_type="folder")
            if info.file_size == 0 and _is_filesystem_source(info.download_url):
                dl_p = _to_fs_path(info.download_url)
                if dl_p.is_file():
                    info.file_size = dl_p.stat().st_size
            return info

    # 3. Fallback: scan directory for versioned executables like SelectionTranslator_v1.2.0.exe
    candidates: list[tuple[tuple[tuple[int, ...], int, str], str, Path]] = []
    for entry in path.iterdir():
        if not entry.is_file() or entry.suffix.lower() != ".exe":
            continue
        m = _EXE_VERSION_RE.search(entry.stem)
        if not m:
            continue
        ver = normalize_version(m.group(1))
        candidates.append((parse_version(ver), ver, entry))

    if not candidates:
        raise FileNotFoundError(
            f"目录中未找到 version.json 或带版本号的 .exe（如 SelectionTranslator_v1.2.0.exe）：{path}"
        )

    candidates.sort(key=lambda item: item[0], reverse=True)
    _, best_ver, best_file = candidates[0]
    return UpdateInfo(
        version=best_ver,
        download_url=str(best_file),
        release_notes=f"在共享目录检测到版本 v{best_ver}（{best_file.name}）",
        file_size=best_file.stat().st_size,
        source_type="folder",
    )


def _check_github_or_gitee(url: str, timeout: int) -> Optional[UpdateInfo]:
    s = url.strip()
    headers = {"User-Agent": f"SelectionTranslator/{APP_VERSION}"}
    api_url = ""
    source_type = ""

    if "api.github.com/repos/" in s.lower() and "/releases" in s.lower():
        api_url = s
        source_type = "github"
        headers["Accept"] = "application/vnd.github+json"
    elif _GITHUB_REPO_RE.match(s):
        m = _GITHUB_REPO_RE.match(s)
        assert m is not None
        owner = m.group(1)
        repo = m.group(2).removesuffix(".git")
        api_url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
        source_type = "github"
        headers["Accept"] = "application/vnd.github+json"
    elif "gitee.com/api/v5/repos/" in s.lower() and "/releases" in s.lower():
        api_url = s
        source_type = "gitee"
    elif _GITEE_REPO_RE.match(s):
        m = _GITEE_REPO_RE.match(s)
        assert m is not None
        owner = m.group(1)
        repo = m.group(2).removesuffix(".git")
        api_url = f"https://gitee.com/api/v5/repos/{owner}/{repo}/releases/latest"
        source_type = "gitee"
    else:
        return None

    with requests.get(api_url, headers=headers, timeout=timeout, proxies=_proxies_for(api_url)) as resp:
        if resp.status_code == 404:
            raise RuntimeError("未找到 Release 发布记录（404），请确认仓库地址及是否已发布 Release。")
        if resp.status_code != 200:
            raise RuntimeError(f"获取 Release 失败 (HTTP {resp.status_code})。")
        data = resp.json()

    if isinstance(data, list):
        if not data:
            raise RuntimeError("仓库尚未发布任何 Release。")
        data = data[0]

    version = normalize_version(str(data.get("tag_name") or data.get("name") or ""))
    if not version:
        raise RuntimeError("Release 缺少有效的版本号（tag_name）。")

    dl_url, size = _pick_release_asset(data.get("assets") or [])
    if not dl_url:
        raise RuntimeError(f"Release v{version} 中未找到可下载的 .exe 或 .zip 安装包。")

    published = str(data.get("published_at") or data.get("created_at") or "")[:10]
    notes = str(data.get("body") or "").strip()
    return UpdateInfo(
        version=version,
        download_url=dl_url,
        release_notes=notes,
        published_at=published,
        file_size=size,
        source_type=source_type,
    )


def _check_http_manifest(url: str, timeout: int) -> UpdateInfo:
    s = url.strip()
    if s.endswith("/"):
        s = s + "version.json"
    headers = {"User-Agent": f"SelectionTranslator/{APP_VERSION}", "Cache-Control": "no-cache"}
    with requests.get(s, headers=headers, timeout=timeout, proxies=_proxies_for(s)) as resp:
        if resp.status_code != 200:
            raise RuntimeError(f"请求更新清单失败 (HTTP {resp.status_code})。")
        try:
            data = resp.json()
        except ValueError as exc:
            raise RuntimeError("更新地址返回的内容不是有效的 JSON 清单（请指向 version.json 或仓库地址）。") from exc
    return _parse_manifest_dict(data, s, source_type="http_json")


def check_for_update(
    source: str,
    current_version: str = APP_VERSION,
    timeout: int = 12,
) -> UpdateCheckResult:
    """Check HTTP JSON manifest, LAN SMB folder, or GitHub/Gitee Releases for a newer version."""
    src = (source or "").strip()
    if not src:
        return UpdateCheckResult(
            has_update=False,
            current_version=current_version,
            error="尚未配置更新源地址，请先在「常规与启动」中填写更新地址或选择局域网共享目录。",
        )
    try:
        if _is_filesystem_source(src):
            info = _check_folder_source(src)
        else:
            if not src.lower().startswith(("http://", "https://")):
                raise ValueError("更新地址格式无效：请填写 http(s):// 地址或 \\\\服务器\\共享目录 路径。")
            info = _check_github_or_gitee(src, timeout=timeout) or _check_http_manifest(src, timeout=timeout)
        has_new = is_newer_version(info.version, current_version)
        return UpdateCheckResult(has_update=has_new, current_version=current_version, latest=info)
    except requests.exceptions.Timeout:
        return UpdateCheckResult(
            has_update=False,
            current_version=current_version,
            error="检查更新超时，请检查网络或内网服务连通性。",
        )
    except requests.exceptions.ConnectionError:
        return UpdateCheckResult(
            has_update=False,
            current_version=current_version,
            error="无法连接到更新服务器，请检查地址是否正确。",
        )
    except Exception as exc:
        return UpdateCheckResult(
            has_update=False,
            current_version=current_version,
            error=str(exc),
        )


def compute_sha256(file_path: Path) -> str:
    h = hashlib.sha256()
    with file_path.open("rb") as f:
        while True:
            chunk = f.read(128 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _verify_pe_header(exe_path: Path) -> bool:
    try:
        with exe_path.open("rb") as f:
            return f.read(2) == b"MZ"
    except OSError:
        return False


def _extract_exe_from_zip(zip_path: Path, dest_dir: Path) -> Path:
    with zipfile.ZipFile(zip_path, "r") as zf:
        exe_members = [
            info
            for info in zf.infolist()
            if not info.is_dir() and info.filename.lower().endswith(".exe")
        ]
        if not exe_members:
            raise RuntimeError("下载的压缩包中未找到 .exe 可执行文件。")
        exe_members.sort(key=lambda i: 0 if "selectiontranslator" in i.filename.lower() else 1)
        chosen = exe_members[0]
        target_path = dest_dir / "SelectionTranslator_new.exe"
        with zf.open(chosen, "r") as src_f, target_path.open("wb") as dst_f:
            shutil.copyfileobj(src_f, dst_f, length=64 * 1024)
        return target_path


def download_update(
    info: UpdateInfo,
    on_progress: Optional[Callable[[int, int], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    timeout: int = 30,
) -> Path:
    """Download/copy the update package to a temp staging folder, verify integrity, and return the .exe path."""
    staging_dir = Path(tempfile.gettempdir()) / "SelectionTranslator_update"
    staging_dir.mkdir(parents=True, exist_ok=True)

    url = info.download_url.strip()
    is_zip = urlparse(url).path.lower().endswith(".zip") or url.lower().endswith(".zip")
    raw_file = staging_dir / (
        f"SelectionTranslator_v{info.version}.zip" if is_zip else f"SelectionTranslator_v{info.version}.exe"
    )
    part_file = raw_file.with_suffix(raw_file.suffix + ".part")

    try:
        if _is_filesystem_source(url):
            src_path = _to_fs_path(url)
            if not src_path.is_file():
                raise FileNotFoundError(f"找不到更新文件：{src_path}")
            total = src_path.stat().st_size
            copied = 0
            with src_path.open("rb") as src_f, part_file.open("wb") as dst_f:
                while True:
                    if cancel_event and cancel_event.is_set():
                        raise RuntimeError("已取消下载")
                    buf = src_f.read(64 * 1024)
                    if not buf:
                        break
                    dst_f.write(buf)
                    copied += len(buf)
                    if on_progress:
                        on_progress(copied, total)
        else:
            headers = {"User-Agent": f"SelectionTranslator/{APP_VERSION}"}
            with requests.get(
                url,
                headers=headers,
                stream=True,
                timeout=timeout,
                proxies=_proxies_for(url),
            ) as resp:
                if resp.status_code != 200:
                    raise RuntimeError(f"下载失败 (HTTP {resp.status_code})。")
                total = int(resp.headers.get("Content-Length") or info.file_size or 0)
                downloaded = 0
                with part_file.open("wb") as dst_f:
                    for chunk in resp.iter_content(chunk_size=64 * 1024):
                        if cancel_event and cancel_event.is_set():
                            raise RuntimeError("已取消下载")
                        if not chunk:
                            continue
                        dst_f.write(chunk)
                        downloaded += len(chunk)
                        if on_progress:
                            on_progress(downloaded, total)

        os.replace(part_file, raw_file)

        if raw_file.stat().st_size < 1024:
            raise RuntimeError("下载的文件异常过小，已中止更新。")

        if info.sha256:
            actual_hash = compute_sha256(raw_file)
            if actual_hash != info.sha256.lower():
                raise RuntimeError(
                    f"文件 SHA-256 校验不匹配（期望 {info.sha256[:12]}…，实际 {actual_hash[:12]}…），已中止更新。"
                )

        if is_zip:
            exe_path = _extract_exe_from_zip(raw_file, staging_dir)
            try:
                raw_file.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            exe_path = raw_file

        if not _verify_pe_header(exe_path):
            raise RuntimeError("下载的文件不是有效的 Windows 可执行程序（PE 校验失败）。")

        return exe_path
    except Exception:
        try:
            part_file.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def can_self_replace_exe() -> tuple[bool, str]:
    """Check whether we are running as a frozen .exe in a writable directory."""
    if not getattr(sys, "frozen", False):
        return False, "当前为源码开发运行模式，不会自动覆盖 .py 文件。"
    target_exe = Path(sys.executable).resolve()
    probe = target_exe.parent / ".update_write_test.tmp"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True, ""
    except OSError as exc:
        return False, f"当前目录（{target_exe.parent}）无写入权限：{exc}"


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _clean_pyinstaller_env() -> dict[str, str]:
    """Strip PyInstaller --onefile bootloader env vars so the relaunched new .exe extracts cleanly."""
    env = os.environ.copy()
    meipass = getattr(sys, "_MEIPASS", "")
    for key in list(env.keys()):
        upper = key.upper()
        if upper.startswith(("_MEI", "_PYI_")) or upper in ("TCL_LIBRARY", "TK_LIBRARY", "TCLLIBPATH"):
            env.pop(key, None)
    if meipass and "PATH" in env:
        mei_norm = os.path.normcase(os.path.normpath(meipass))
        parts = [
            p
            for p in env["PATH"].split(os.pathsep)
            if p and os.path.normcase(os.path.normpath(p)) != mei_norm
        ]
        env["PATH"] = os.pathsep.join(parts)
    return env


def apply_update_and_restart(new_exe_path: Path) -> tuple[bool, str]:
    """Launch a hidden UTF-8 PowerShell script to safely replace the running .exe and relaunch it."""
    ok, reason = can_self_replace_exe()
    if not ok:
        return False, reason

    target_exe = Path(sys.executable).resolve()
    new_exe = new_exe_path.resolve()
    if not new_exe.is_file() or not _verify_pe_header(new_exe):
        return False, "待更新的 .exe 文件不存在或已损坏。"

    pids = [os.getpid()]
    try:
        ppid = os.getppid()
        if ppid and ppid != os.getpid():
            pids.append(ppid)
    except Exception:
        pass

    staging_dir = Path(tempfile.gettempdir()) / "SelectionTranslator_update"
    staging_dir.mkdir(parents=True, exist_ok=True)
    script_path = staging_dir / "apply_update.ps1"
    log_path = staging_dir / "update.log"
    pid_list_ps = ", ".join(str(p) for p in pids)
    ps_content = f"""$ErrorActionPreference = 'Stop'
$TargetExe = {_ps_quote(str(target_exe))}
$TargetDir = [System.IO.Path]::GetDirectoryName($TargetExe)
$TargetName = [System.IO.Path]::GetFileNameWithoutExtension($TargetExe)
$NewExe = {_ps_quote(str(new_exe))}
$BackupExe = "$TargetExe.bak"
$SelfScript = {_ps_quote(str(script_path))}
$LogFile = {_ps_quote(str(log_path))}
$WaitPids = @({pid_list_ps})

function Write-Log([string]$msg) {{
    try {{
        $ts = Get-Date -Format 'yyyy-MM-dd HH:mm:ss.fff'
        Add-Content -LiteralPath $LogFile -Value "[$ts] $msg" -Encoding UTF8
    }} catch {{}}
}}

Write-Log "Updater started: target=$TargetExe new=$NewExe wait_pids=$($WaitPids -join ',')"

# Ensure no PyInstaller onefile env vars leak into the newly launched version
Get-ChildItem Env: | Where-Object {{ $_.Name -like '_MEI*' -or $_.Name -like '_PYI_*' }} | ForEach-Object {{
    Remove-Item "Env:$($_.Name)" -ErrorAction SilentlyContinue
}}

foreach ($p in $WaitPids) {{
    try {{
        $proc = Get-Process -Id $p -ErrorAction SilentlyContinue
        if ($proc -and $proc.ProcessName -ieq $TargetName) {{
            Write-Log "Waiting for PID $p ($($proc.ProcessName)) to exit..."
            Wait-Process -Id $p -Timeout 12 -ErrorAction SilentlyContinue
        }}
    }} catch {{}}
}}
Start-Sleep -Milliseconds 500

$replaced = $false
$lastErr = ''
for ($i = 0; $i -lt 35; $i++) {{
    try {{
        if (Test-Path -LiteralPath $BackupExe) {{
            Remove-Item -LiteralPath $BackupExe -Force -ErrorAction SilentlyContinue
        }}
        if (Test-Path -LiteralPath $TargetExe) {{
            Move-Item -LiteralPath $TargetExe -Destination $BackupExe -Force
        }}
        Copy-Item -LiteralPath $NewExe -Destination $TargetExe -Force
        $replaced = $true
        Write-Log "Replaced successfully on attempt $($i + 1)"
        break
    }} catch {{
        $lastErr = $_.Exception.Message
        if (-not (Test-Path -LiteralPath $TargetExe) -and (Test-Path -LiteralPath $BackupExe)) {{
            try {{ Move-Item -LiteralPath $BackupExe -Destination $TargetExe -Force }} catch {{}}
        }}
        Start-Sleep -Milliseconds 400
    }}
}}

if ($replaced) {{
    Remove-Item -LiteralPath $BackupExe -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $NewExe -Force -ErrorAction SilentlyContinue
    Write-Log "Relaunching updated EXE: $TargetExe --updated"
    Start-Process -FilePath $TargetExe -ArgumentList '--updated' -WorkingDirectory $TargetDir
}} else {{
    Write-Log "Replace FAILED after retries: $lastErr"
    if (-not (Test-Path -LiteralPath $TargetExe) -and (Test-Path -LiteralPath $BackupExe)) {{
        try {{ Move-Item -LiteralPath $BackupExe -Destination $TargetExe -Force }} catch {{}}
    }}
    Start-Process -FilePath $TargetExe -WorkingDirectory $TargetDir
}}

Start-Sleep -Milliseconds 300
Remove-Item -LiteralPath $SelfScript -Force -ErrorAction SilentlyContinue
"""
    # Write with UTF-8 BOM so Windows PowerShell 5.1 reads Chinese paths accurately
    script_path.write_text(ps_content, encoding="utf-8-sig")

    # CRITICAL: NEVER combine CREATE_NO_WINDOW (0x08000000) with DETACHED_PROCESS (0x00000008)!
    # On Windows they are mutually exclusive and cause powershell.exe to exit immediately without running.
    creation_flags = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-File",
            str(script_path),
        ],
        creationflags=creation_flags,
        env=_clean_pyinstaller_env(),
        cwd=str(staging_dir),
        close_fds=True,
    )
    return True, ""


def build_version_manifest(
    exe_path: Path,
    version: str = APP_VERSION,
    notes: str = "",
    download_url: str = "",
    published_at: str = "",
) -> dict:
    """Build a version.json manifest dict for colleagues to auto-update from HTTP or SMB share."""
    exe = exe_path.resolve()
    if not exe.is_file():
        raise FileNotFoundError(f"找不到文件：{exe}")
    return {
        "version": normalize_version(version),
        "download_url": download_url or exe.name,
        "notes": notes.strip(),
        "published_at": published_at,
        "sha256": compute_sha256(exe),
        "file_size": exe.stat().st_size,
    }
