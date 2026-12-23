# ============================================================
# YouTube 视频处理工具 V1.5
# Windows 本地版
# Gradio 6 + yt-dlp + FFmpeg
#
# 本版重点：
# 1. 按日期保存完整日志，保留最近7天
# 2. 任务记录持久化
# 3. 网页刷新后重新加载历史任务
# 4. 程序异常退出后扫描未完成任务
# 5. yt-dlp 下载断点续传
# 6. 下载暂停、继续、停止
# 7. 下载线程1-6，调整后安全重启下载进程
# 8. 完成后清理任务临时目录
# 9. 新任务启动前可选择清理已完成任务的媒体文件
# 10. FFmpeg转码进度、暂停、继续
# 11. 音频转码、视频转码、音视频合并
# ============================================================

import os
import sys
import re
import importlib
import importlib.util
import urllib.request
import tempfile
import zipfile
import json
import time
import uuid
import glob
import queue
import shutil
import hashlib
import logging
import threading
import subprocess
import traceback
import urllib.parse

from pathlib import Path
from datetime import datetime, timedelta

# ============================================================
# 1. 路径和目录
# ============================================================

ROOT = Path(__file__).resolve().parent

COMPONENTS = ROOT / "Components"
PACKAGES = COMPONENTS / "Packages"
TOOLS = COMPONENTS / "Tools"

LOG_DIR = ROOT / "Logs"
RECORD_DIR = ROOT / "Records"
VIDEO_DIR = ROOT / "Downloads"
AUDIO_DIR = ROOT / "Audio"
OUTPUT_DIR = ROOT / "Output"
TEMP_DIR = ROOT / "Temp"
PREVIEW_DIR = TEMP_DIR / "Preview"
CONFIG_DIR = ROOT / "Config"
# Cookie 文件独立放在程序根目录下的 Cookies 文件夹，不再放入 Config\Private。
COOKIE_DIR = ROOT / "Cookies"
COOKIE_FILE = COOKIE_DIR / "youtube_cookies.txt"
COOKIE_STATE_FILE = CONFIG_DIR / "youtube_cookie_state.json"
LEGACY_COOKIE_FILE = CONFIG_DIR / "Private" / "youtube_cookies.txt"
# 独立的 Chrome 登录配置目录名（位于 Chrome 默认 User Data 下）
YT_LOGIN_PROFILE = "YTDownloader_Login"

for folder in [
    COMPONENTS, PACKAGES, TOOLS,
    LOG_DIR, RECORD_DIR, VIDEO_DIR,
    AUDIO_DIR, OUTPUT_DIR, TEMP_DIR,
    PREVIEW_DIR, CONFIG_DIR, COOKIE_DIR
]:
    folder.mkdir(parents=True, exist_ok=True)

# 兼容旧版本：首次升级时把 Config\Private 中的 Cookie 迁移到根目录 Cookies 文件夹。
if LEGACY_COOKIE_FILE.is_file() and not COOKIE_FILE.is_file():
    try:
        shutil.copy2(LEGACY_COOKIE_FILE, COOKIE_FILE)
        try:
            os.chmod(COOKIE_FILE, 0o600)
        except Exception:
            pass
    except Exception:
        pass

if str(PACKAGES) not in sys.path:
    sys.path.insert(0, str(PACKAGES))

# ============================================================
# 2. 运行依赖自动检查 / 自动安装
# ============================================================

BOOTSTRAP_LOG = LOG_DIR / ("Component-" + datetime.now().strftime("%Y-%m-%d") + ".log")


def bootstrap_log(message):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [组件管理] {message}"
    print(line, flush=True)
    try:
        with open(BOOTSTRAP_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass



def _format_bytes(value):
    try:
        value = float(value)
    except Exception:
        return "未知"
    units = ("B", "KB", "MB", "GB")
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def run_pip_with_progress(command, package_name, source_name, timeout=1800):
    """运行 pip 并实时转发 tqdm 进度；即使 pip 不提供总大小，也持续显示心跳。"""
    from collections import deque

    output_queue = queue.Queue()
    recent_lines = deque(maxlen=80)
    state = {
        "item": package_name,
        "percent": None,
        "downloaded": None,
        "total": None,
        "speed": None,
        "eta": None,
    }
    started = time.monotonic()
    last_report = 0.0
    current_line = []
    timed_out = False

    def reader(pipe):
        try:
            while True:
                char = pipe.read(1)
                if not char:
                    break
                output_queue.put(char)
        except Exception as exc:
            output_queue.put(f"\n[读取pip输出异常] {exc}\n")
        finally:
            output_queue.put(None)

    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1
    )
    threading.Thread(target=reader, args=(process.stdout,), daemon=True).start()

    def parse_progress(line):
        clean = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line).strip()
        if not clean:
            return
        recent_lines.append(clean)
        # pip 下载项名称
        m_item = re.search(r"(?:Downloading|Using cached)\s+(.+?)(?:\s+\(|$)", clean, re.I)
        if m_item:
            state["item"] = m_item.group(1).strip()
        # tqdm：45%|...| 1.2M/2.6M [00:01<00:02, 1.0MB/s]
        m = re.search(r"(\d{1,3})%\|.*?\|\s*([0-9.]+\s*[KMG]?i?B?)/([0-9.]+\s*[KMG]?i?B?)\s*\[[^]]*?(?:,\s*([^,\]]+/s))?", clean, re.I)
        if m:
            state["percent"] = min(100, int(m.group(1)))
            state["downloaded"] = m.group(2)
            state["total"] = m.group(3)
            state["speed"] = m.group(4) or state["speed"]
        else:
            m_pct = re.search(r"(\d{1,3})%", clean)
            if m_pct:
                state["percent"] = min(100, int(m_pct.group(1)))
            m_size = re.search(r"([0-9.]+\s*[KMG]?i?B)/([0-9.]+\s*[KMG]?i?B)", clean, re.I)
            if m_size:
                state["downloaded"], state["total"] = m_size.groups()
            m_speed = re.search(r"([0-9.]+\s*[KMG]?i?B/s)", clean, re.I)
            if m_speed:
                state["speed"] = m_speed.group(1)
        # 独立解析速度，避免 tqdm 的逗号分隔字段被前面的括号表达式吞掉。
        m_speed = re.search(r"([0-9.]+\s*[KMG]?i?B/s)", clean, re.I)
        if m_speed:
            state["speed"] = m_speed.group(1)
        m_eta = re.search(r"<([0-9:]+)", clean)
        if m_eta:
            state["eta"] = m_eta.group(1)

    def report(force=False):
        nonlocal last_report
        now = time.monotonic()
        if not force and now - last_report < 2:
            return
        last_report = now
        elapsed = int(now - started)
        percent = f"{state['percent']}%" if state["percent"] is not None else "未知（pip未提供总大小）"
        size = (f"{state['downloaded']}/{state['total']}" if state["downloaded"] and state["total"] else "总大小未知")
        speed = state["speed"] or "暂不可用"
        eta = state["eta"] or "暂不可用"
        line = (
            f"安装进度 | {package_name} | {source_name} | {percent} | "
            f"{size} | 速度 {speed} | 已用 {elapsed}s | 剩余 {eta}"
        )
        print("\r" + line[:220].ljust(220), end="", flush=True)
        bootstrap_log(line)

    reader_done = False
    try:
        while not reader_done or process.poll() is None:
            try:
                char = output_queue.get(timeout=0.25)
                if char is None:
                    reader_done = True
                else:
                    if char in ("\r", "\n"):
                        line = "".join(current_line)
                        current_line.clear()
                        parse_progress(line)
                        if line.strip():
                            report()
                    else:
                        current_line.append(char)
                        if len(current_line) > 20000:
                            parse_progress("".join(current_line[-20000:]))
                            current_line.clear()
            except queue.Empty:
                pass
            if time.monotonic() - started > timeout:
                timed_out = True
                process.kill()
                break
            if process.poll() is None:
                report()
        if current_line:
            parse_progress("".join(current_line))
        return_code = process.wait(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        print("", flush=True)

    output = "\n".join(recent_lines)
    if timed_out:
        raise subprocess.TimeoutExpired(command, timeout, output=output)
    class PipResult:
        pass
    result = PipResult()
    result.returncode = return_code
    result.stdout = output
    result.stderr = ""
    return result


def install_python_component(module_name, package_name, required=True):
    """
    组件可正常导入时直接复用，不因其位于全局 site-packages 而强制覆盖。
    真正缺失时安装到独立隔离目录，绝不对正在运行的 Components/Packages
    执行 pip --upgrade / --ignore-installed，避免删除正在使用的 .pyd 文件。
    """
    first_import_error = None
    try:
        module = importlib.import_module(module_name)
        origin = getattr(module, "__file__", None)
        bootstrap_log(
            f"Python组件 {package_name} 已可正常导入"
            f"（来源：{origin or '内置/命名空间'}），跳过重复安装。"
        )
        return module
    except Exception as exc:
        # Python 会在 except 代码块结束时清理异常变量；必须另存，
        # 否则后面的异常链引用会触发 UnboundLocalError。
        first_import_error = exc
        bootstrap_log(
            f"Python组件 {package_name} 导入失败：{first_import_error}；"
            "准备安装到独立组件目录。"
        )

    isolated_root = PACKAGES / "_isolated"
    isolated_root.mkdir(parents=True, exist_ok=True)

    # 每次安装使用全新目录，pip 不会清理或覆盖已加载的 psutil/gradio 等组件。
    install_dir = isolated_root / (
        re.sub(r"[^A-Za-z0-9_.-]", "_", module_name)
        + "_"
        + datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    )
    staging_dir = Path(tempfile.mkdtemp(
        prefix=f"{module_name}_",
        dir=str(COMPONENTS / "Cache") if (COMPONENTS / "Cache").exists() else str(COMPONENTS)
    ))

    try:
        bootstrap_log(
            f"Python组件 {package_name} 缺失或导入异常；"
            f"安装到隔离目录：{install_dir}"
        )
        # PyPI 连接超时后自动切换镜像；每个源单独重试，避免默认15秒超时。
        # 每次都安装到全新的 staging 目录，不覆盖正在运行的组件文件。
        index_sources = [
            ("PyPI官方源", "https://pypi.org/simple"),
            ("清华大学镜像", "https://pypi.tuna.tsinghua.edu.cn/simple"),
            ("阿里云镜像", "https://mirrors.aliyun.com/pypi/simple/"),
            ("华为云镜像", "https://repo.huaweicloud.com/repository/pypi/simple"),
        ]
        install_errors = []
        installed = False
        for source_name, source_url in index_sources:
            bootstrap_log(
                f"开始安装 {package_name}；当前软件源：{source_name}；"
                "网络超时：120秒；失败重试：2次。"
            )
            command = [
                sys.executable, "-m", "pip", "install",
                "--disable-pip-version-check",
                "--no-warn-script-location",
                "--timeout", "120",
                "--retries", "2",
                "--progress-bar", "on",
                "--index-url", source_url,
                "--target", str(staging_dir),
                package_name
            ]
            try:
                result = run_pip_with_progress(
                    command, package_name, source_name, timeout=1800
                )
            except subprocess.TimeoutExpired as exc:
                detail = f"{source_name}整体安装超时（30分钟）"
                install_errors.append(detail)
                bootstrap_log(detail)
                continue

            if result.returncode == 0:
                bootstrap_log(f"{package_name} 已从 {source_name} 下载并安装到临时目录。")
                installed = True
                break

            detail = (result.stderr or result.stdout or "pip安装失败")[-5000:]
            install_errors.append(f"{source_name}：{detail}")
            bootstrap_log(f"{source_name} 安装失败，准备切换下一个软件源：{detail[-1200:]}")
            # 清空本次失败留下的临时安装内容，再换源，避免残留文件影响下一次。
            shutil.rmtree(staging_dir, ignore_errors=True)
            staging_dir.mkdir(parents=True, exist_ok=True)

        if not installed:
            raise RuntimeError("所有 Python 软件源均安装失败：\n" + "\n".join(install_errors)[-8000:])

        install_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(staging_dir), str(install_dir))
        if str(install_dir) not in sys.path:
            sys.path.insert(0, str(install_dir))

        importlib.invalidate_caches()
        sys.modules.pop(module_name, None)
        module = importlib.import_module(module_name)
        bootstrap_log(
            f"Python组件 {package_name} 已安装到隔离目录并通过导入测试。"
        )
        return module

    except Exception as repair_error:
        bootstrap_log(
            f"Python组件 {package_name} 自动修复失败：{repair_error}"
        )
        if required:
            raise RuntimeError(
                f"缺少或损坏的Python组件：{package_name}。"
                f"自动安装失败：{repair_error}"
            ) from first_import_error
        return None
    finally:
        try:
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)
        except Exception:
            pass


# Gradio 是网页启动的必要组件；其他组件也自动补齐，避免功能运行到一半才报缺失。
gr = install_python_component("gradio", "gradio==6.34.0", required=True)
yt_dlp = install_python_component("yt_dlp", "yt-dlp", required=True)
psutil = install_python_component("psutil", "psutil", required=False)
imageio_ffmpeg = install_python_component("imageio_ffmpeg", "imageio-ffmpeg", required=False)

# ============================================================
# 3. FFmpeg / FFprobe 检测
# ============================================================

def locate_program(name):
    candidates = [
        TOOLS / f"{name}.exe",
        COMPONENTS / f"{name}.exe",
        ROOT / f"{name}.exe",
    ]

    for path in candidates:
        if path.exists():
            return str(path)

    return shutil.which(name)


def locate_ffmpeg():
    path = locate_program("ffmpeg")
    if path:
        return path

    if imageio_ffmpeg:
        try:
            path = imageio_ffmpeg.get_ffmpeg_exe()
            if Path(path).exists():
                return str(path)
        except Exception:
            pass

    return None


FFMPEG = locate_ffmpeg()
FFPROBE = locate_program("ffprobe")



def _download_file_with_resume(url, destination, label):
    """带断点续传和重试的下载器。"""
    destination = Path(destination)
    partial = destination.with_suffix(destination.suffix + ".part")
    destination.parent.mkdir(parents=True, exist_ok=True)

    last_error = None
    for attempt in range(1, 4):
        try:
            offset = partial.stat().st_size if partial.exists() else 0
            headers = {"User-Agent": "YouTubeVideoTool/1.5"}
            if offset:
                headers["Range"] = f"bytes={offset}-"

            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=90) as response:
                status = getattr(response, "status", response.getcode())
                if offset and status != 206:
                    # 服务器不支持 Range，清除旧的部分文件重新下载。
                    offset = 0
                    mode = "wb"
                else:
                    mode = "ab" if offset else "wb"

                content_length = int(
                    response.headers.get("Content-Length", "0") or 0
                )
                total = offset + content_length if content_length else 0
                downloaded = offset
                last_bucket = -1

                with open(partial, mode) as output:
                    while True:
                        chunk = response.read(1024 * 1024)
                        if not chunk:
                            break
                        output.write(chunk)
                        downloaded += len(chunk)

                        if total:
                            percent = int(downloaded * 100 / total)
                            bucket = percent // 5
                            if bucket != last_bucket:
                                last_bucket = bucket
                                bootstrap_log(
                                    f"{label}下载进度：{percent}% "
                                    f"({downloaded / 1024 / 1024:.1f}/"
                                    f"{total / 1024 / 1024:.1f} MB)"
                                )
                        elif downloaded and downloaded % (20 * 1024 * 1024) < 1024 * 1024:
                            bootstrap_log(
                                f"{label}已下载：{downloaded / 1024 / 1024:.1f} MB"
                            )

            if not partial.exists() or partial.stat().st_size < 10 * 1024 * 1024:
                raise RuntimeError("下载文件过小，可能是错误页面或下载不完整。")

            os.replace(partial, destination)
            bootstrap_log(
                f"{label}下载完成，大小："
                f"{destination.stat().st_size / 1024 / 1024:.1f} MB"
            )
            return destination

        except Exception as exc:
            last_error = exc
            bootstrap_log(
                f"{label}下载第 {attempt}/3 次失败：{exc}"
            )
            time.sleep(attempt * 2)

    raise RuntimeError(f"{label}下载失败（已重试3次）：{last_error}")


def ensure_full_ffmpeg_bundle(force=False):
    """
    缺少 FFmpeg/FFprobe 或无法启动时，下载 Windows x64 GPL 静态 ZIP。
    使用 Python 自带 zipfile，不依赖 py7zr，也不修改正在运行的 Python 包。
    """
    global FFMPEG, FFPROBE

    def executable_ok(path, args):
        if not path or not Path(path).exists():
            return False
        try:
            result = subprocess.run(
                [str(path)] + args,
                capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30,
                creationflags=(
                    subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
                )
            )
            return result.returncode == 0
        except Exception:
            return False

    ffmpeg_ok = executable_ok(FFMPEG, ["-hide_banner", "-version"])
    ffprobe_ok = executable_ok(FFPROBE, ["-hide_banner", "-version"])

    if ffmpeg_ok and ffprobe_ok and not force:
        bootstrap_log("FFmpeg 与 FFprobe 均可正常运行，无需下载。")
        return True

    if os.name != "nt" or sys.maxsize <= 2**32:
        bootstrap_log("自动下载完整 FFmpeg 包目前仅针对 Windows 64 位环境。")
        return bool(ffmpeg_ok and ffprobe_ok)

    bootstrap_log(
        "检测到 FFmpeg/FFprobe 缺失或无法运行；"
        "开始自动下载 Windows x64 GPL 静态 ZIP 完整组件包。"
    )

    cache_dir = COMPONENTS / "Cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    archive = cache_dir / "ffmpeg-master-latest-win64-gpl.zip"
    extract_dir = cache_dir / "ffmpeg-full-extract"

    # GitHub 官方项目的 latest 发布资产；静态 GPL 包同时包含 ffmpeg/ffprobe。
    download_sources = [
        (
            "GitHub FFmpeg-Builds",
            "https://github.com/FFmpeg-Builds/FFmpeg-Builds/"
            "releases/download/latest/ffmpeg-master-latest-win64-gpl.zip"
        )
    ]

    try:
        download_error = None
        for label, url in download_sources:
            try:
                _download_file_with_resume(url, archive, label)
                with zipfile.ZipFile(archive, "r") as zf:
                    bad_member = zf.testzip()
                    if bad_member:
                        raise RuntimeError(f"ZIP完整性检查失败：{bad_member}")
                download_error = None
                break
            except Exception as exc:
                download_error = exc
                bootstrap_log(f"{label} 下载或校验失败：{exc}")

        if download_error is not None:
            raise RuntimeError(f"所有下载源均失败：{download_error}")

        shutil.rmtree(extract_dir, ignore_errors=True)
        extract_dir.mkdir(parents=True, exist_ok=True)

        bootstrap_log("ZIP完整性检查通过，开始解压 FFmpeg/FFprobe。")
        with zipfile.ZipFile(archive, "r") as zf:
            zf.extractall(extract_dir)

        ffmpeg_candidates = list(extract_dir.rglob("ffmpeg.exe"))
        ffprobe_candidates = list(extract_dir.rglob("ffprobe.exe"))
        if not ffmpeg_candidates or not ffprobe_candidates:
            raise RuntimeError(
                "ZIP解压后未同时找到 ffmpeg.exe 和 ffprobe.exe。"
            )

        # 优先选择同时含有两个可执行文件的 bin 目录。
        common_dirs = [
            item.parent for item in ffmpeg_candidates
            if any(probe.parent == item.parent for probe in ffprobe_candidates)
        ]
        if not common_dirs:
            raise RuntimeError("FFmpeg 与 FFprobe 不在同一组件目录，拒绝不完整部署。")

        bin_dir = common_dirs[0]
        TOOLS.mkdir(parents=True, exist_ok=True)

        # 静态包通常不需要外部 DLL；若 bin 目录带有 DLL，也一起部署。
        for item in bin_dir.iterdir():
            if item.is_file():
                shutil.copy2(item, TOOLS / item.name)

        new_ffmpeg = TOOLS / "ffmpeg.exe"
        new_ffprobe = TOOLS / "ffprobe.exe"

        if not executable_ok(new_ffmpeg, ["-hide_banner", "-version"]):
            raise RuntimeError("新部署的 ffmpeg.exe 无法启动。")
        if not executable_ok(new_ffprobe, ["-hide_banner", "-version"]):
            raise RuntimeError("新部署的 ffprobe.exe 无法启动。")

        FFMPEG = str(new_ffmpeg)
        FFPROBE = str(new_ffprobe)

        # 验证成功后再删除下载缓存；失败则保留 ZIP 便于诊断和重试。
        archive.unlink(missing_ok=True)
        shutil.rmtree(extract_dir, ignore_errors=True)
        bootstrap_log(
            "完整 FFmpeg 组件安装成功：ffmpeg.exe、ffprobe.exe "
            "均已通过启动测试。"
        )
        return True

    except Exception as exc:
        bootstrap_log(f"完整 FFmpeg 组件自动下载/修复失败：{exc}")
        bootstrap_log(
            "保留当前可用 FFmpeg；FFprobe仍缺失时，涉及媒体信息读取/"
            "合并校验的功能会明确提示，不会误报安装成功。"
        )
        return bool(
            executable_ok(FFMPEG, ["-hide_banner", "-version"])
            and executable_ok(FFPROBE, ["-hide_banner", "-version"])
        )


ensure_full_ffmpeg_bundle()


def ensure_ffmpeg_ready(required_encoder=None):
    """每项媒体功能启动前检查 FFmpeg；缺失/损坏/缺少编码器时自动修复。"""
    global FFMPEG, FFPROBE

    def probe():
        if not FFMPEG or not Path(FFMPEG).exists():
            return False, "FFmpeg文件不存在"
        try:
            version = subprocess.run(
                [FFMPEG, "-hide_banner", "-version"],
                capture_output=True, text=True, timeout=20
            )
            if version.returncode != 0:
                return False, (version.stderr or version.stdout or "FFmpeg启动失败")[-2000:]
            if required_encoder:
                enc = subprocess.run(
                    [FFMPEG, "-hide_banner", "-encoders"],
                    capture_output=True, text=True, timeout=30
                )
                if required_encoder not in (enc.stdout + enc.stderr):
                    return False, f"当前FFmpeg缺少编码器：{required_encoder}"
            return True, "OK"
        except Exception as exc:
            return False, str(exc)

    ok, reason = probe()
    if ok:
        return True

    bootstrap_log(f"功能启动前检测到 FFmpeg 组件异常：{reason}；尝试自动修复。")
    ensure_full_ffmpeg_bundle(force=True)
    ok, reason = probe()
    if not ok:
        bootstrap_log(f"FFmpeg自动修复后仍不可用：{reason}")
        raise gr.Error(
            f"FFmpeg组件异常且自动修复未成功：{reason}。请检查网络，并查看组件管理日志。"
        )
    bootstrap_log("FFmpeg组件自动修复后复检通过。")
    return True


# ============================================================
# 4. 日期日志系统
# ============================================================

LOG_LOCK = threading.RLock()
RECENT_LOGS = []
RECENT_ERRORS = []

def today_log_file():
    return LOG_DIR / (datetime.now().strftime("%Y-%m-%d") + ".log")


def today_error_file():
    return LOG_DIR / (
        "Errors-" + datetime.now().strftime("%Y-%m-%d") + ".log"
    )


def prune_old_logs():
    """
    保留最近7天日志。
    当前日期及之前6天保留。
    不删除任务记录、组件、下载文件或其他目录。
    """
    cutoff = datetime.now().date() - timedelta(days=6)

    for path in LOG_DIR.glob("*.log"):
        try:
            match = re.search(r"(\d{4}-\d{2}-\d{2})", path.name)
            if not match:
                continue

            log_date = datetime.strptime(
                match.group(1), "%Y-%m-%d"
            ).date()

            if log_date < cutoff:
                path.unlink(missing_ok=True)

        except Exception:
            pass


def log(message, level="INFO"):
    message = str(message)
    now = datetime.now()
    line = (
        f"[{now.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]}]"
        f" [{level}] {message}"
    )

    with LOG_LOCK:
        try:
            with open(today_log_file(), "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass

        RECENT_LOGS.append(line)
        if len(RECENT_LOGS) > 3000:
            del RECENT_LOGS[:500]

    print(line, flush=True)


def error_log(message):
    message = str(message)
    now = datetime.now()
    line = (
        f"[{now.strftime('%Y-%m-%d %H:%M:%S')}]"
        f" [ERROR]\n{message}\n"
        + "=" * 90
        + "\n"
    )

    with LOG_LOCK:
        try:
            with open(today_error_file(), "a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            pass

        RECENT_ERRORS.append(line)
        if len(RECENT_ERRORS) > 500:
            del RECENT_ERRORS[:100]

    log(message, "ERROR")


prune_old_logs()

# ============================================================
# 5. 任务数据和运行时对象
# ============================================================

TASKS = {}
TASK_LOCK = threading.RLock()

TASK_EVENTS = {}
TASK_PROCESSES = {}
TASK_WORKERS = {}
TASK_PROCESS_LOCK = threading.RLock()


def task_record_path(task_id):
    return RECORD_DIR / f"{task_id}.json"


def save_task(task):
    """
    只保存可序列化数据。
    运行中的进程、线程、Event不写入JSON。
    """
    data = {}

    for key, value in task.items():
        if key.startswith("_"):
            continue

        try:
            json.dumps(value, ensure_ascii=False)
            data[key] = value
        except Exception:
            continue

    path = task_record_path(task["id"])
    temp_path = path.with_suffix(".json.tmp")

    try:
        temp_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8"
        )
        os.replace(temp_path, path)
    except Exception as exc:
        log(f"任务记录保存失败：{exc}", "ERROR")


def task_log(task, message, level="INFO"):
    now = datetime.now()
    line = (
        f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] "
        f"{message}"
    )

    task.setdefault("logs", []).append(line)

    # 完整日志始终保存在按日期建立的日志文件中。
    # JSON任务记录只保存最近1000条，避免无限膨胀。
    if len(task["logs"]) > 1000:
        task["logs"] = task["logs"][-1000:]

    log(f"任务[{task['id']}] {message}", level)
    save_task(task)


def make_task(task_type, title=""):
    task_id = uuid.uuid4().hex[:12]

    task = {
        "id": task_id,
        "type": task_type,
        "title": title,
        "created": datetime.now().isoformat(timespec="seconds"),
        "updated": datetime.now().isoformat(timespec="seconds"),
        "status": "准备中",
        "progress": 0.0,
        "speed": "",
        "eta": "",
        "logs": [],
        "error": "",
        "paused": False,
        "stop": False,
        "resumable": False,
        "resume_note": "",
        "operation": {},
        "outputs": [],
        "video_file": "",
        "audio_file": "",
        "video_status": "等待",
        "audio_status": "等待",
        "video_progress": 0.0,
        "audio_progress": 0.0,
        "video_threads": 1,
        "audio_threads": 1,
        "desired_threads": {"video": 1, "audio": 1},
        "finished": {"video": False, "audio": False},
        "process_returncodes": {},
    }

    with TASK_LOCK:
        TASKS[task_id] = task
        TASK_EVENTS[task_id] = threading.Event()
        TASK_EVENTS[task_id].set()

    save_task(task)
    return task


def load_task_records():
    """
    从磁盘读取所有任务。
    正在执行状态不代表进程仍然存在。
    如果本次程序刚启动，旧进程必然已经不存在，
    所以将旧的运行状态改成可恢复状态。
    """
    loaded = 0

    for path in RECORD_DIR.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            task_id = data.get("id")

            if not task_id:
                continue

            if data.get("status") in [
                "运行中", "下载中", "处理中",
                "暂停中", "继续中", "准备中"
            ]:
                data["status"] = "程序中断，待恢复"
                data["paused"] = True

                if data.get("type") == "download":
                    data["resumable"] = True
                    data["resume_note"] = (
                        "下载任务：将检查断点文件，"
                        "尝试从已有进度继续。"
                    )
                else:
                    data["resumable"] = False
                    data["resume_note"] = (
                        "媒体处理任务：通常无法从任意进度续接，"
                        "继续时将从头执行。"
                    )

                data["updated"] = datetime.now().isoformat(
                    timespec="seconds"
                )

            TASKS[task_id] = data

            event = threading.Event()
            if data.get("status") not in [
                "程序中断，待恢复", "已暂停"
            ]:
                event.set()

            TASK_EVENTS[task_id] = event
            save_task(data)
            loaded += 1

        except Exception as exc:
            log(f"读取任务记录失败：{path.name}：{exc}", "ERROR")

    log(f"历史任务扫描完成，共加载 {loaded} 条记录。")
    return loaded


def get_task(task_id):
    if not task_id:
        return None
    return TASKS.get(str(task_id))


# ============================================================
# 6. 通用文件工具
# ============================================================

def format_size(size):
    size = float(size or 0)

    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size < 1024:
            return f"{size:.2f} {unit}"
        size /= 1024

    return f"{size:.2f} PB"


def file_size(path):
    try:
        return Path(path).stat().st_size
    except Exception:
        return 0


def file_sha256(path):
    sha = hashlib.sha256()

    with open(path, "rb") as f:
        while True:
            block = f.read(1024 * 1024)
            if not block:
                break
            sha.update(block)

    return sha.hexdigest()


def safe_filename(name):
    name = re.sub(r'[\\/:*?"<>|]', "_", str(name))
    return name[:150].strip() or "media"


def clean_task_temp(task_id):
    """
    只清理当前任务专属临时目录。
    不清理Downloads、Audio、Output、Records、Logs、Components。
    """
    folder = TEMP_DIR / str(task_id)

    if folder.exists():
        try:
            shutil.rmtree(folder)
            log(f"已清理任务临时目录：{folder}")
        except Exception as exc:
            log(f"任务临时目录清理失败：{exc}", "ERROR")


def cleanup_completed_media():
    """
    仅删除任务记录明确标记为完成的媒体文件。
    不按文件夹整体删除。
    不删除未完成任务引用的文件。
    """
    protected = set()
    completed_files = set()

    for task in TASKS.values():
        paths = []

        for key in ["video_file", "audio_file"]:
            if task.get(key):
                paths.append(task[key])

        paths.extend(task.get("outputs", []) or [])

        status = str(task.get("status", ""))

        if status in [
            "运行中", "下载中", "处理中",
            "暂停中", "已暂停", "程序中断，待恢复",
            "程序中断", "准备中", "继续中"
        ]:
            for item in paths:
                try:
                    protected.add(str(Path(item).resolve()))
                except Exception:
                    pass

        elif status in [
            "下载完成", "处理完成", "合并完成", "完成"
        ]:
            for item in paths:
                try:
                    completed_files.add(str(Path(item).resolve()))
                except Exception:
                    pass

    deleted = []
    skipped = []

    for item in completed_files:
        if item in protected:
            skipped.append(item)
            continue

        path = Path(item)

        # 只允许删除程序自己的媒体目录中的文件。
        allowed = [
            VIDEO_DIR.resolve(),
            AUDIO_DIR.resolve(),
            OUTPUT_DIR.resolve()
        ]

        try:
            resolved = path.resolve()
            if not any(
                resolved.parent == base
                for base in allowed
            ):
                skipped.append(item)
                continue

            if resolved.exists() and resolved.is_file():
                resolved.unlink()
                deleted.append(str(resolved))

        except Exception as exc:
            log(f"清理文件失败：{item}：{exc}", "ERROR")

    log(
        f"遗留媒体清理结束：删除 {len(deleted)} 个文件，"
        f"保护/跳过 {len(skipped)} 个文件。"
    )

    return (
        f"清理完成。\n删除文件：{len(deleted)} 个\n"
        f"受保护或跳过：{len(skipped)} 个"
    )


# ============================================================
# 7. YouTube 解析
# ============================================================

def find_chrome_executable():
    """查找本机 Chrome；不读取日常浏览器的 Cookie。"""
    candidates = [
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
    ]
    found = shutil.which("chrome.exe") or shutil.which("chrome")
    if found:
        return str(found)
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return ""


def open_youtube_login():
    """打开专用 Chrome 配置登录；标记下一次解析需要从该配置刷新 Cookie。"""
    chrome = find_chrome_executable()
    if not chrome:
        return (
            "没有找到 Google Chrome。请安装 Chrome，或使用下面的 Cookie 文件上传方式。",
            gr.update()
        )

    user_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Google" / "Chrome" / "User Data"
    try:
        user_data.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(
            [chrome, f"--user-data-dir={user_data}", f"--profile-directory={YT_LOGIN_PROFILE}", "https://www.youtube.com/"],
            close_fds=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        state = load_cookie_state()
        state["force_browser_refresh"] = True
        save_cookie_state(
            state.get("cookie_browser", "不使用"),
            state.get("cookie_file", ""),
            force_browser_refresh=True
        )
        log(f"已启动 YouTube 专用登录浏览器配置：{YT_LOGIN_PROFILE}")
        return (
            "已打开独立的 YouTube 登录窗口。请在其中完成登录，然后关闭专用窗口并回到页面解析。只有本次重新登录会读取浏览器；验证成功后会导出并保存 Cookie，后续自动使用保存的 Cookie 文件。",
            gr.update(value="专用Chrome登录")
        )
    except Exception as exc:
        log(f"启动 YouTube 专用登录窗口失败：{exc}", "ERROR")
        return (f"启动 Chrome 失败：{exc}", gr.update())


def load_cookie_state():
    """读取上次成功验证的 Cookie 状态；状态文件不保存 Cookie 内容。"""
    try:
        if COOKIE_STATE_FILE.is_file():
            data = json.loads(COOKIE_STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                saved_file = str(data.get("cookie_file") or "")
                # 旧版状态可能仍指向 Config\Private；优先使用/迁移到根目录 Cookies。
                if saved_file and Path(saved_file).name.lower() == COOKIE_FILE.name.lower():
                    old_path = Path(saved_file)
                    if old_path.is_file() and not COOKIE_FILE.is_file():
                        shutil.copy2(old_path, COOKIE_FILE)
                    if COOKIE_FILE.is_file():
                        data["cookie_file"] = str(COOKIE_FILE)
                        temp_file = COOKIE_STATE_FILE.with_suffix(".tmp")
                        temp_file.write_text(
                            json.dumps(data, ensure_ascii=False, indent=2),
                            encoding="utf-8"
                        )
                        temp_file.replace(COOKIE_STATE_FILE)
                elif not saved_file and COOKIE_FILE.is_file():
                    data["cookie_file"] = str(COOKIE_FILE)
                    temp_file = COOKIE_STATE_FILE.with_suffix(".tmp")
                    temp_file.write_text(
                        json.dumps(data, ensure_ascii=False, indent=2),
                        encoding="utf-8"
                    )
                    temp_file.replace(COOKIE_STATE_FILE)
                return data
    except Exception as exc:
        log(f"读取 Cookie 状态记录失败，将尝试重新选择：{exc}", "WARNING")
    return {}


def save_cookie_state(cookie_browser="不使用", cookie_file="", force_browser_refresh=False):
    """持久保存已验证 Cookie 的文件路径及状态，不保存 Cookie 明文到状态 JSON。"""
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        data = {
            "cookie_browser": cookie_browser or "不使用",
            "cookie_file": str(cookie_file or ""),
            "verified_at": datetime.now().isoformat(timespec="seconds"),
            "force_browser_refresh": bool(force_browser_refresh),
        }
        temp_file = COOKIE_STATE_FILE.with_suffix(".tmp")
        temp_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        temp_file.replace(COOKIE_STATE_FILE)
        log("已保存 Cookie 状态；后续解析将自动沿用持久 Cookie 文件。")
    except Exception as exc:
        log(f"保存 Cookie 状态失败（不影响本次解析）：{exc}", "WARNING")


def persist_ydl_cookiejar(ydl):
    """将本次成功使用的 yt-dlp CookieJar 导出为持久 Netscape Cookie 文件。"""
    try:
        jar = ydl.cookiejar
        saver = getattr(jar, "save", None)
        if not callable(saver):
            raise RuntimeError("当前 yt-dlp CookieJar 不支持导出")
        COOKIE_DIR.mkdir(parents=True, exist_ok=True)
        saver(str(COOKIE_FILE), ignore_discard=True, ignore_expires=True)
        if not COOKIE_FILE.is_file() or COOKIE_FILE.stat().st_size == 0:
            raise RuntimeError("Cookie 导出文件不存在或为空")
        try:
            os.chmod(COOKIE_FILE, 0o600)
        except Exception:
            pass
        return str(COOKIE_FILE)
    except Exception as exc:
        log(f"持久保存 Cookie 文件失败：{exc}", "WARNING")
        return ""


def prepare_cookie_settings(cookie_browser="自动沿用已验证Cookie", uploaded_cookie_file=None):
    """优先沿用上次验证成功的 Cookie 文件；仅用户重新登录时才读取浏览器。"""
    settings = {}
    browser_map = {
        "Chrome": "chrome",
        "Edge": "edge",
        "Firefox": "firefox",
        "Brave": "brave",
        "专用Chrome登录": "chrome",
    }

    if uploaded_cookie_file:
        source = Path(str(uploaded_cookie_file))
        if not source.exists() or not source.is_file():
            raise ValueError("上传的 Cookie 文件不存在，请重新选择。")
        COOKIE_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, COOKIE_FILE)
        try:
            os.chmod(COOKIE_FILE, 0o600)
        except Exception:
            pass
        settings["cookiefile"] = str(COOKIE_FILE)
        settings["_cookie_file"] = str(COOKIE_FILE)
        settings["_cookie_browser"] = "不使用"
        settings["_cookie_source"] = "文件"
        log("已载入用户提供的 Cookie 文件（内容不会写入日志）。")
        return settings

    selected = cookie_browser or "自动沿用已验证Cookie"
    state = load_cookie_state()
    saved_file = str(state.get("cookie_file") or "")
    force_refresh = bool(state.get("force_browser_refresh"))

    # 登录按钮设置 force_browser_refresh=True；否则即使下拉框仍显示专用Chrome，
    # 也优先用已验证的本地 Cookie 文件，不再反复读取被 Chrome 占用的数据库。
    if selected == "自动沿用已验证Cookie" or (selected == "专用Chrome登录" and not force_refresh):
        if saved_file and Path(saved_file).is_file():
            settings["cookiefile"] = saved_file
            settings["_cookie_file"] = saved_file
            settings["_cookie_browser"] = "不使用"
            settings["_cookie_source"] = "文件"
            log("自动沿用上次成功验证并保存的 Cookie 文件。")
            return settings
        saved_browser = str(state.get("cookie_browser") or "不使用")
        if selected == "自动沿用已验证Cookie" and saved_browser in browser_map:
            selected = saved_browser
        elif selected == "自动沿用已验证Cookie":
            selected = "不使用"
            log("尚无已验证的 Cookie 文件，本次将不使用 Cookie。", "WARNING")

    browser = browser_map.get(selected)
    if browser:
        if selected == "专用Chrome登录":
            settings["cookiesfrombrowser"] = ("chrome", YT_LOGIN_PROFILE)
            settings["_cookie_browser"] = "专用Chrome登录"
            log("本次从下载器专用 Chrome 配置读取 Cookie；请先关闭专用登录窗口。")
        else:
            settings["cookiesfrombrowser"] = (browser,)
            settings["_cookie_browser"] = selected
            log(f"本次从 {selected} 浏览器读取 Cookie。")
        settings["_cookie_file"] = ""
        settings["_cookie_source"] = "浏览器"
    else:
        settings["_cookie_browser"] = "不使用"
        settings["_cookie_file"] = ""
        settings["_cookie_source"] = "无"

    return settings


def parse_video(url, cookie_browser="不使用", uploaded_cookie_file=None):
    global yt_dlp
    if yt_dlp is None:
        yt_dlp = install_python_component("yt_dlp", "yt-dlp", required=True)

    if not url or not url.strip():
        raise gr.Error("请先输入 YouTube 地址。")

    url = url.strip()
    parsed_url = urllib.parse.urlparse(url)
    host = (parsed_url.hostname or "").lower()
    valid_hosts = ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "www.youtube-nocookie.com")
    if parsed_url.scheme not in ("http", "https") or not any(host == item or host.endswith("." + item) for item in valid_hosts):
        raise gr.Error("请输入完整的 YouTube 视频网址，例如 https://www.youtube.com/watch?v=... 或 https://youtu.be/...。账号、密码和普通文字不能填在视频地址框。")
    log(f"开始解析视频：{url}")

    try:
        cookie_settings = prepare_cookie_settings(
            cookie_browser, uploaded_cookie_file
        )
    except Exception as exc:
        raise gr.Error(f"Cookie 设置失败：{exc}")

    options = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 3,
    }
    options.update({
        key: value for key, value in cookie_settings.items()
        if not key.startswith("_")
    })

    ydl_for_cookie_export = None
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)
            ydl_for_cookie_export = ydl
            # 必须在 YoutubeDL 对象关闭前导出 CookieJar。
            exported_cookie_file = ""
            if cookie_settings.get("_cookie_source") == "浏览器":
                exported_cookie_file = persist_ydl_cookiejar(ydl)

    except Exception as exc:
        error_text = str(exc)
        lowered = error_text.lower()
        if "could not copy chrome cookie database" in lowered or "permissionerror" in lowered:
            message = (
                "读取 Chrome Cookie 失败：浏览器 Cookie 数据库可能正在被占用，或当前 Windows 用户无权读取。\n\n"
                "如果使用‘专用Chrome登录’，请关闭刚才打开的专用登录窗口（确认其 chrome.exe 进程已退出），再重新解析。\n"
                "如果使用日常 Chrome，请先完全退出 Chrome；也可以改用专用登录窗口。"
            )
            log("Chrome Cookie 数据库读取失败。", "ERROR")
            error_log(message + "\n" + traceback.format_exc())
            raise gr.Error(message)

        if "sign in to confirm" in lowered or "not a bot" in lowered:
            message = (
                "YouTube 再次要求登录验证，当前保存的 Cookie 未能通过验证。\n\n"
                "程序保留原有 Cookie，不会因普通解析失败而清除。请点击‘打开 YouTube 登录窗口’，"
                "在专用 Chrome 配置中重新登录，关闭登录窗口后再解析；成功后会自动更新持久 Cookie。\n"
                "也可以上传新的 Netscape 格式 Cookie 文件。"
            )
            log("YouTube 要求登录验证；请提供有效的登录 Cookie。", "ERROR")
            error_log(message + "\n" + traceback.format_exc())
            raise gr.Error(message)

        error_log(traceback.format_exc())
        raise gr.Error(f"解析失败：{error_text[:700]}")

    # 本次解析成功，说明当前 Cookie 来源至少通过了本次 YouTube 请求。
    # 持久保存来源，后续任务和程序重启后自动沿用，直到再次遇到验证失败。
    active_cookie_browser = cookie_settings.get("_cookie_browser", "不使用")
    active_cookie_file = cookie_settings.get("_cookie_file", "")
    if cookie_settings.get("_cookie_source") == "浏览器":
        if exported_cookie_file:
            active_cookie_file = exported_cookie_file
            active_cookie_browser = "不使用"
            save_cookie_state("不使用", active_cookie_file, force_browser_refresh=False)
        else:
            # 若 yt-dlp 版本不支持 CookieJar 导出，则至少记住浏览器来源；
            # 但不会谎称已持久化 Cookie 文件。
            save_cookie_state(active_cookie_browser, "", force_browser_refresh=False)
    elif active_cookie_file:
        save_cookie_state("不使用", active_cookie_file, force_browser_refresh=False)

    # 下载任务只使用固定的持久 Cookie 文件，不再依赖浏览器数据库是否被占用。
    info["_cookie_browser"] = active_cookie_browser
    info["_cookie_file"] = active_cookie_file

    video_choices = []
    audio_choices = []

    for item in info.get("formats", []):
        format_id = str(item.get("format_id", ""))
        if not format_id:
            continue

        vcodec = item.get("vcodec", "none")
        acodec = item.get("acodec", "none")
        ext = item.get("ext", "")
        height = item.get("height") or 0
        fps = item.get("fps") or 0
        # 体积估算逻辑保持 V1.4 原样，不修改。
        size = item.get("filesize") or item.get("filesize_approx") or 0

        if vcodec != "none" and height:
            label = (
                f"{height}P | {fps}fps | {ext} | "
                f"{format_size(size)} | ID:{format_id}"
            )
            video_choices.append((label, format_id))

        if acodec != "none" and vcodec == "none":
            abr = item.get("abr") or 0
            label = (
                f"音频 | {abr}kbps | {ext} | "
                f"{format_size(size)} | ID:{format_id}"
            )
            audio_choices.append((label, format_id))

    video_choices = list(dict.fromkeys(video_choices))
    audio_choices = list(dict.fromkeys(audio_choices))

    if not video_choices:
        raise gr.Error("没有找到独立视频格式。")

    if not audio_choices:
        raise gr.Error("没有找到独立音频格式。")

    duration = info.get("duration") or 0
    duration_text = time.strftime("%H:%M:%S", time.gmtime(duration))

    info_text = (
        f"标题：{info.get('title', '')}\n"
        f"作者：{info.get('uploader', '')}\n"
        f"时长：{duration_text}\n"
        f"视频格式：{len(video_choices)} 种\n"
        f"音频格式：{len(audio_choices)} 种\n"
        f"视频ID：{info.get('id', '')}\n"
        f"Cookie：{info.get('_cookie_browser') if info.get('_cookie_browser') != '不使用' else ('已载入文件' if info.get('_cookie_file') else '未使用')}"
    )

    log(f"视频解析完成：{info.get('title', '')}")

    return (
        info_text,
        gr.update(
            choices=video_choices,
            value=video_choices[-1][1]
        ),
        gr.update(
            choices=audio_choices,
            value=audio_choices[-1][1]
        ),
        info
    )


# ============================================================
# 8. 下载命令
# ============================================================

def build_download_command(task, kind, threads):
    if kind == "video":
        folder = VIDEO_DIR
        format_id = task["video_format"]
    else:
        folder = AUDIO_DIR
        format_id = task["audio_format"]

    output = str(
        folder / "%(title).150B [%(id)s].%(ext)s"
    )

    command = [
        sys.executable,
        "-m", "yt_dlp",
        "--newline",
        "--no-warnings",
        "--no-playlist",
        "--continue",
        "--no-overwrites",
        "--part",
        "--no-mtime",
        "--concurrent-fragments", str(threads),
        "-f", str(format_id),
        "-o", output,
        "--progress",
    ]

    cookie_file = task.get("cookie_file") or ""
    cookie_browser = task.get("cookie_browser") or "不使用"
    browser_cli = {
        "Chrome": "chrome",
        "Edge": "edge",
        "Firefox": "firefox",
        "Brave": "brave",
        "专用Chrome登录": f"chrome:{YT_LOGIN_PROFILE}",
    }
    if cookie_file and Path(cookie_file).exists():
        command += ["--cookies", cookie_file]
    elif cookie_browser in browser_cli:
        command += ["--cookies-from-browser", browser_cli[cookie_browser]]

    if kind == "audio":
        mode = task.get("audio_mode", "原始格式")
        bitrate = int(task.get("audio_bitrate", 192))

        if mode == "MP3":
            command += [
                "-x",
                "--audio-format", "mp3",
                "--audio-quality", f"{bitrate}K"
            ]

        elif mode == "AAC/M4A":
            command += [
                "-x",
                "--audio-format", "m4a",
                "--audio-quality", f"{bitrate}K"
            ]

    command.append(task["url"])
    return command


def find_downloaded_file(folder, video_id):
    files = []

    for path in Path(folder).iterdir():
        if not path.is_file():
            continue

        if path.name.endswith((".part", ".ytdl", ".tmp")):
            continue

        if video_id and video_id not in path.name:
            continue

        files.append(path)

    if not files:
        return ""

    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return str(files[0])


# ============================================================
# 9. 下载工作线程
# ============================================================

def download_worker(task_id, kind):
    task = get_task(task_id)
    if not task:
        return

    folder = VIDEO_DIR if kind == "video" else AUDIO_DIR
    previous_threads = None

    try:
        while not task.get("stop"):
            event = TASK_EVENTS[task_id]
            event.wait()

            if task.get("stop"):
                break

            threads = int(
                task.get("desired_threads", {}).get(kind, 1)
            )
            threads = max(1, min(6, threads))

            command = build_download_command(
                task, kind, threads
            )

            task[kind + "_status"] = f"下载中（{threads}线程）"
            task["status"] = "下载中"
            task["updated"] = datetime.now().isoformat()

            task_log(
                task,
                f"{kind} 下载进程启动，分片线程设置：{threads}"
            )

            task_log(
                task,
                "执行命令：" + subprocess.list2cmdline(command)
            )

            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=(
                    subprocess.CREATE_NO_WINDOW
                    if os.name == "nt" else 0
                )
            )

            with TASK_PROCESS_LOCK:
                TASK_PROCESSES[(task_id, kind)] = process

            restart_requested = False
            pause_requested = False
            output_queue = queue.Queue()

            def reader():
                try:
                    for line in process.stdout:
                        output_queue.put(line)
                finally:
                    output_queue.put(None)

            reader_thread = threading.Thread(
                target=reader,
                daemon=True
            )
            reader_thread.start()

            while True:
                if task.get("stop"):
                    try:
                        process.terminate()
                    except Exception:
                        pass
                    break

                if not TASK_EVENTS[task_id].is_set():
                    pause_requested = True
                    try:
                        process.terminate()
                    except Exception:
                        pass
                    break

                current_threads = int(
                    task.get("desired_threads", {}).get(kind, 1)
                )

                if current_threads != threads:
                    restart_requested = True
                    try:
                        process.terminate()
                    except Exception:
                        pass
                    break

                try:
                    line = output_queue.get(timeout=0.4)
                except queue.Empty:
                    if process.poll() is not None:
                        break
                    continue

                if line is None:
                    break

                line = line.strip()

                match = re.search(
                    r"(\d+(?:\.\d+)?)%",
                    line
                )

                if match:
                    task[kind + "_progress"] = float(match.group(1))
                    task["progress"] = (
                        task["video_progress"] +
                        task["audio_progress"]
                    ) / 2
                    task["updated"] = datetime.now().isoformat()
                    save_task(task)

                if line:
                    # yt-dlp进度行也进入完整日期日志。
                    log(f"[{task_id}][{kind}] {line}")

            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

            reader_thread.join(timeout=3)

            with TASK_PROCESS_LOCK:
                TASK_PROCESSES.pop((task_id, kind), None)

            if task.get("stop"):
                break

            if pause_requested:
                task[kind + "_status"] = "已暂停"
                task["status"] = "已暂停"
                task["paused"] = True
                task["resumable"] = True
                task_log(
                    task,
                    f"{kind} 已暂停，保留 .part/.ytdl 断点文件。"
                )
                continue

            if restart_requested:
                previous_threads = threads
                task_log(
                    task,
                    f"{kind} 线程设置发生变化，"
                    "保留断点并重新启动下载进程。"
                )
                continue

            if process.returncode == 0:
                result = find_downloaded_file(
                    folder, task.get("video_id", "")
                )

                if not result:
                    raise RuntimeError(
                        f"{kind} 下载进程返回成功，但未找到输出文件。"
                    )

                task[kind + "_file"] = result
                task[kind + "_progress"] = 100
                task[kind + "_status"] = "完成"

                task_log(
                    task,
                    f"{kind} 下载完成：{result}"
                )
                break

            raise RuntimeError(
                f"{kind} 下载失败，返回代码：{process.returncode}"
            )

        if task.get("stop"):
            task[kind + "_status"] = "已停止"
            task_log(task, f"{kind} 下载已停止，断点文件保留。")

    except Exception as exc:
        task[kind + "_status"] = "失败"
        task["error"] = str(exc)
        task_log(task, f"{kind} 下载失败：{exc}", "ERROR")
        error_log(traceback.format_exc())

    finally:
        task["finished"][kind] = True

        if (
            task["finished"]["video"]
            and task["finished"]["audio"]
        ):
            video_ok = task["video_status"] == "完成"
            audio_ok = task["audio_status"] == "完成"

            if video_ok and audio_ok:
                task["status"] = "下载完成"
                task["progress"] = 100
                task["resumable"] = False
                task_log(task, "视频和音频均已完成。")
                clean_task_temp(task_id)

            elif task.get("stop"):
                task["status"] = "已停止"

            elif task.get("paused"):
                task["status"] = "已暂停"

            else:
                task["status"] = "存在失败步骤"
                task["resumable"] = True

        task["updated"] = datetime.now().isoformat()
        save_task(task)


def start_download_workers(task_id):
    task = get_task(task_id)
    if not task:
        return

    task["stop"] = False
    task["paused"] = False
    task["status"] = "下载中"
    TASK_EVENTS[task_id].set()

    for kind in ["video", "audio"]:
        if task.get(kind + "_status") == "完成":
            task["finished"][kind] = True
            continue

        worker_key = (task_id, kind)
        existing = TASK_WORKERS.get(worker_key)

        if existing and existing.is_alive():
            continue

        worker = threading.Thread(
            target=download_worker,
            args=(task_id, kind),
            daemon=True
        )

        TASK_WORKERS[worker_key] = worker
        worker.start()

    save_task(task)


# ============================================================
# 10. 创建下载任务
# ============================================================

def start_download(
    url,
    video_format,
    audio_format,
    video_threads,
    audio_threads,
    audio_mode,
    audio_bitrate,
    info,
    clear_old
):
    global yt_dlp
    if yt_dlp is None:
        yt_dlp = install_python_component("yt_dlp", "yt-dlp", required=True)

    if not url:
        raise gr.Error("请先输入 YouTube 地址。")

    if not video_format or not audio_format:
        raise gr.Error("请先解析并选择视频和音频格式。")

    if not isinstance(info, dict):
        raise gr.Error("请先解析视频。")

    if clear_old:
        cleanup_message = cleanup_completed_media()
        log(cleanup_message)

    task = make_task("download", info.get("title", ""))

    task.update({
        "url": url.strip(),
        "video_id": info.get("id", ""),
        "video_format": str(video_format),
        "audio_format": str(audio_format),
        "video_threads": int(video_threads),
        "audio_threads": int(audio_threads),
        "desired_threads": {
            "video": int(video_threads),
            "audio": int(audio_threads)
        },
        "audio_mode": audio_mode,
        "audio_bitrate": int(audio_bitrate),
        "cookie_browser": info.get("_cookie_browser", "不使用"),
        "cookie_file": info.get("_cookie_file", ""),
        "status": "下载中",
        "operation": {
            "url": url.strip(),
            "video_format": str(video_format),
            "audio_format": str(audio_format),
            "audio_mode": audio_mode,
            "audio_bitrate": int(audio_bitrate)
        }
    })

    task_log(task, "新下载任务创建。")
    task_log(
        task,
        f"视频线程：{video_threads}；音频线程：{audio_threads}"
    )

    start_download_workers(task["id"])

    return (
        task["id"],
        f"任务已启动：{task['id']}"
    )


# ============================================================
# 11. 线程调整
# ============================================================

def update_threads(task_id, video_threads, audio_threads):
    task = get_task(task_id)

    if not task:
        return "请先选择一个下载任务。"

    video_threads = max(1, min(6, int(video_threads)))
    audio_threads = max(1, min(6, int(audio_threads)))

    task["desired_threads"] = {
        "video": video_threads,
        "audio": audio_threads
    }

    task_log(
        task,
        f"线程设置更新：视频 {video_threads}，"
        f"音频 {audio_threads}。"
    )

    return (
        "线程设置已提交。正在运行的下载会安全结束当前进程，"
        "保留断点，再按新线程数重新启动。"
    )


# ============================================================
# 12. 暂停、继续、停止
# ============================================================

def pause_task(task_id):
    task = get_task(task_id)
    if not task:
        return "没有选择任务。"

    task["paused"] = True
    TASK_EVENTS[task_id].clear()

    # 下载进程：结束当前进程，保留yt-dlp断点。
    if task.get("type") == "download":
        with TASK_PROCESS_LOCK:
            processes = [
                p for (tid, _), p in TASK_PROCESSES.items()
                if tid == task_id
            ]

        for process in processes:
            try:
                process.terminate()
            except Exception:
                pass

        task["status"] = "暂停中"
        task["resumable"] = True
        task_log(task, "收到暂停请求，正在保存下载断点。")
        save_task(task)
        return "已发送暂停请求，正在保存下载断点。"

    # FFmpeg进程：使用psutil暂停同一个进程。
    if task.get("type") == "ffmpeg":
        if psutil is None:
            return "当前没有 psutil，无法安全暂停 FFmpeg 进程。"

        process = TASK_PROCESSES.get((task_id, "ffmpeg"))

        if not process or process.poll() is not None:
            return "FFmpeg 进程不存在或已经结束。"

        try:
            psutil.Process(process.pid).suspend()
            task["status"] = "已暂停"
            task_log(task, "FFmpeg进程已暂停，保留当前进程。")
            save_task(task)
            return "FFmpeg 已暂停。"
        except Exception as exc:
            task_log(task, f"FFmpeg暂停失败：{exc}", "ERROR")
            return f"暂停失败：{exc}"

    return "该任务类型暂不支持暂停。"


def resume_task(task_id):
    task = get_task(task_id)
    if not task:
        return "没有选择任务。"

    # 当前进程仍存在的FFmpeg任务，恢复原进程。
    if task.get("type") == "ffmpeg":
        process = TASK_PROCESSES.get((task_id, "ffmpeg"))

        if process and process.poll() is None and psutil:
            try:
                psutil.Process(process.pid).resume()
                task["status"] = "处理中"
                task["paused"] = False
                TASK_EVENTS[task_id].set()
                task_log(task, "FFmpeg进程继续运行。")
                save_task(task)
                return "FFmpeg 已继续。"
            except Exception as exc:
                return f"恢复 FFmpeg 失败：{exc}"

        # 程序重启后的FFmpeg任务不能从原进度续接。
        task_log(
            task,
            "原FFmpeg进程已不存在，重新执行该任务。"
        )
        return restart_media_task(task)

    if task.get("type") == "download":
        task["stop"] = False
        task["paused"] = False
        task["status"] = "继续中"
        task["resumable"] = True
        TASK_EVENTS[task_id].set()

        task_log(
            task,
            "下载任务继续，yt-dlp 将检查已有断点文件。"
        )

        start_download_workers(task_id)
        return "已提交继续请求，正在检查断点并恢复下载。"

    return "该任务无法自动继续。"


def download_button_action(
    task_id,
    url,
    video_format,
    audio_format,
    video_threads,
    audio_threads,
    audio_mode,
    audio_bitrate,
    info,
    clear_old
):
    """单按钮控制下载：开始、暂停、继续；不再分别显示暂停/继续按钮。"""
    task = get_task(task_id)

    active_statuses = {
        "准备中", "下载中", "继续中", "运行中", "处理中"
    }
    paused_statuses = {
        "暂停中", "已暂停", "程序中断，待恢复"
    }

    if task and task.get("type") == "download":
        status = str(task.get("status", ""))

        if status in active_statuses and not task.get("paused"):
            message = pause_task(task_id)
            return task_id, message, gr.update(value="继续下载")

        if status in paused_statuses or task.get("paused"):
            message = resume_task(task_id)
            refreshed = get_task(task_id)
            if refreshed and refreshed.get("status") in {
                "继续中", "下载中", "运行中"
            }:
                return task_id, message, gr.update(value="暂停下载")
            return task_id, message, gr.update(value="继续下载")

        # 已完成、已停止或失败的旧任务：点击后创建新下载任务。

    new_task_id, message = start_download(
        url,
        video_format,
        audio_format,
        video_threads,
        audio_threads,
        audio_mode,
        audio_bitrate,
        info,
        clear_old
    )
    return new_task_id, message, gr.update(value="暂停下载")


def stop_task(task_id):
    task = get_task(task_id)
    if not task:
        return "没有选择任务。"

    task["stop"] = True
    task["paused"] = False
    TASK_EVENTS[task_id].set()

    with TASK_PROCESS_LOCK:
        processes = [
            p for (tid, _), p in TASK_PROCESSES.items()
            if tid == task_id
        ]

    for process in processes:
        try:
            process.terminate()
        except Exception:
            pass

    task["status"] = "停止中"
    task_log(task, "收到停止请求，保留未完成任务文件和断点。")
    save_task(task)

    return "已发送停止请求。"


# ============================================================
# 13. FFprobe
# ============================================================

def probe_media(path):
    """优先使用 FFprobe；未安装时用 FFmpeg -i 回退读取流信息。"""
    path = Path(path)

    if FFPROBE:
        command = [
            FFPROBE,
            "-v", "error",
            "-show_streams",
            "-show_format",
            "-of", "json",
            str(path)
        ]
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60
        )
        if result.returncode == 0:
            return json.loads(result.stdout)
        raise RuntimeError(result.stderr[-5000:] or "FFprobe读取媒体信息失败。")

    if not FFMPEG:
        raise RuntimeError("FFprobe 和 FFmpeg 均未找到，无法读取媒体信息。")

    # FFmpeg 的 -i 在只探测、不指定输出时通常返回代码 1，
    # 但会在 stderr 中输出 Duration 和 Stream 信息，这是预期行为。
    result = subprocess.run(
        [FFMPEG, "-hide_banner", "-i", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60
    )
    output = (result.stderr or "") + "\n" + (result.stdout or "")
    if "Input #" not in output and "Stream #" not in output:
        raise RuntimeError(output[-5000:] or "FFmpeg无法识别该媒体文件。")

    streams = []
    for line in output.splitlines():
        if "Stream #" not in line:
            continue
        if re.search(r"\bVideo:", line):
            codec_match = re.search(r"Video:\s*([^,\s]+)", line)
            streams.append({"codec_type": "video", "codec_name": codec_match.group(1) if codec_match else "unknown"})
        elif re.search(r"\bAudio:", line):
            codec_match = re.search(r"Audio:\s*([^,\s]+)", line)
            streams.append({"codec_type": "audio", "codec_name": codec_match.group(1) if codec_match else "unknown"})

    duration = 0.0
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", output)
    if match:
        hours, minutes, seconds = match.groups()
        duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)

    if not streams:
        raise RuntimeError("FFmpeg未能识别视频流或音频流。详细信息：\n" + output[-5000:])

    return {
        "streams": streams,
        "format": {"duration": str(duration), "filename": str(path)},
        "_probe_backend": "ffmpeg-fallback"
    }


def media_summary(path):
    info = probe_media(path)
    streams = info.get("streams", [])

    has_video = any(
        x.get("codec_type") == "video"
        for x in streams
    )

    has_audio = any(
        x.get("codec_type") == "audio"
        for x in streams
    )

    duration = info.get("format", {}).get("duration", 0)

    return {
        "has_video": has_video,
        "has_audio": has_audio,
        "duration": float(duration or 0),
        "streams": streams
    }


# ============================================================
# 14. FFmpeg 任务进度
# ============================================================

def ffmpeg_progress_worker(task_id, command, duration, output):
    task = get_task(task_id)
    if not task:
        return

    if not FFMPEG:
        task["status"] = "失败"
        task["error"] = "未找到 FFmpeg。"
        save_task(task)
        return

    command = [
        FFMPEG,
        "-y",
        "-nostats",
        "-progress", "pipe:1"
    ] + command[1:]

    task["status"] = "处理中"
    task["progress"] = 0
    task["resumable"] = False

    task_log(task, "FFmpeg任务启动。")
    task_log(
        task,
        "FFmpeg命令：" + subprocess.list2cmdline(command)
    )

    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=(
                subprocess.CREATE_NO_WINDOW
                if os.name == "nt" else 0
            )
        )

        TASK_PROCESSES[(task_id, "ffmpeg")] = process

        output_queue = queue.Queue()

        def reader():
            try:
                for line in process.stdout:
                    output_queue.put(line)
            finally:
                output_queue.put(None)

        reader_thread = threading.Thread(
            target=reader,
            daemon=True
        )
        reader_thread.start()

        last_save = time.time()

        while True:
            if task.get("stop"):
                try:
                    process.terminate()
                except Exception:
                    pass
                break

            try:
                line = output_queue.get(timeout=0.5)
            except queue.Empty:
                if process.poll() is not None:
                    break
                continue

            if line is None:
                break

            line = line.strip()

            if line.startswith("out_time_ms="):
                try:
                    out_ms = int(line.split("=", 1)[1])
                    if duration > 0:
                        percent = min(
                            99.9,
                            max(0, out_ms / 1000000 / duration * 100)
                        )
                        task["progress"] = round(percent, 2)
                except Exception:
                    pass

            elif line.startswith("progress=end"):
                task["progress"] = 100

            elif line and not line.startswith("frame="):
                log(f"[{task_id}][FFmpeg] {line}")

            if time.time() - last_save >= 1:
                task["updated"] = datetime.now().isoformat()
                save_task(task)
                last_save = time.time()

        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

        reader_thread.join(timeout=3)

        if task.get("stop"):
            task["status"] = "已停止"
            task_log(task, "FFmpeg任务已停止。")
            return

        if process.returncode != 0:
            raise RuntimeError(
                f"FFmpeg返回代码：{process.returncode}"
            )

        if not output.exists() or output.stat().st_size <= 0:
            raise RuntimeError("FFmpeg输出文件不存在或为空。")

        # 音视频合并任务必须验证最终文件同时包含视频流和音频流。
        if str(task.get("title", "")).startswith("音视频合并："):
            merged_info = media_summary(output)
            if not merged_info.get("has_video"):
                raise RuntimeError("合并输出校验失败：输出文件没有视频流。")
            if not merged_info.get("has_audio"):
                raise RuntimeError("合并输出校验失败：输出文件没有音频流。")
            task_log(task, "合并输出校验通过：视频流和音频流均存在。")

        task["progress"] = 100
        task["status"] = "处理完成"
        task["outputs"] = [str(output)]
        task["resumable"] = False

        task_log(task, f"FFmpeg处理完成：{output}")
        task_log(task, f"输出大小：{format_size(file_size(output))}")
        task_log(task, f"SHA256：{file_sha256(output)}")

        # 视频转码或音视频合并成功后，自动打开最终输出文件所在文件夹。
        task_title = str(task.get("title", ""))
        if task_title.startswith(("视频转码：", "音视频合并：")):
            try:
                if os.name == "nt":
                    os.startfile(str(output.parent))
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", str(output.parent)])
                else:
                    subprocess.Popen(["xdg-open", str(output.parent)])
                task_log(task, f"已自动打开完成文件夹：{output.parent}")
            except Exception as open_exc:
                # 打开文件夹失败不影响已经完成的转码/合并任务。
                task_log(task, f"自动打开完成文件夹失败：{open_exc}", "WARNING")

        clean_task_temp(task_id)

    except Exception as exc:
        task["status"] = "失败"
        task["error"] = str(exc)
        task_log(task, f"FFmpeg处理失败：{exc}", "ERROR")
        error_log(traceback.format_exc())

    finally:
        TASK_PROCESSES.pop((task_id, "ffmpeg"), None)
        task["updated"] = datetime.now().isoformat()
        save_task(task)


def launch_ffmpeg_task(title, command, duration, output):
    task = make_task("ffmpeg", title)
    task["operation"] = {
        "command": command,
        "duration": duration,
        "output": str(output)
    }
    task["status"] = "处理中"
    save_task(task)

    worker = threading.Thread(
        target=ffmpeg_progress_worker,
        args=(task["id"], command, duration, Path(output)),
        daemon=True
    )

    TASK_WORKERS[(task["id"], "ffmpeg")] = worker
    worker.start()

    return task["id"]


def restart_media_task(task):
    operation = task.get("operation", {})
    command = operation.get("command")
    duration = float(operation.get("duration", 0))
    output = operation.get("output")

    if not command or not output:
        return "任务缺少完整参数，无法重新执行。"

    task["progress"] = 0
    task["status"] = "处理中"
    task["stop"] = False
    task["paused"] = False
    task["error"] = ""

    # 删除上次中断留下的不完整输出。
    try:
        Path(output).unlink(missing_ok=True)
    except Exception:
        pass

    task_log(
        task,
        "程序重启后重新执行媒体处理任务。"
        "FFmpeg不能保证从上次百分比继续。"
    )

    worker = threading.Thread(
        target=ffmpeg_progress_worker,
        args=(task["id"], command, duration, Path(output)),
        daemon=True
    )

    TASK_WORKERS[(task["id"], "ffmpeg")] = worker
    worker.start()

    return "媒体任务已从头重新执行。"


# ============================================================
# 15. 媒体文件扫描
# ============================================================

AUDIO_EXTENSIONS = [
    ".mp3", ".m4a", ".aac", ".opus",
    ".webm", ".ogg", ".wav", ".flac"
]

VIDEO_EXTENSIONS = [
    ".mp4", ".mkv", ".webm",
    ".mov", ".avi", ".flv"
]


def scan_folder(folder, extensions):
    choices = []

    for path in sorted(
        Path(folder).glob("*"),
        key=lambda p: p.stat().st_mtime if p.exists() else 0,
        reverse=True
    ):
        if not path.is_file():
            continue

        if path.suffix.lower() not in extensions:
            continue

        label = (
            f"{path.name} "
            f"({format_size(file_size(path))})"
        )
        choices.append((label, str(path)))

    return choices


def scan_audio():
    choices = scan_folder(AUDIO_DIR, AUDIO_EXTENSIONS)

    return (
        gr.update(
            choices=choices,
            value=choices[0][1] if choices else None
        ),
        f"找到 {len(choices)} 个音频文件。"
    )


def scan_video():
    choices = scan_folder(VIDEO_DIR, VIDEO_EXTENSIONS)

    return (
        gr.update(
            choices=choices,
            value=choices[0][1] if choices else None
        ),
        f"找到 {len(choices)} 个视频文件。"
    )



def refresh_media_lists_on_entry(current_video=None, current_audio=None):
    """进入媒体处理中心时刷新视频/音频列表，并保留仍然有效的选择。"""
    video_choices = scan_folder(VIDEO_DIR, VIDEO_EXTENSIONS)
    audio_choices = scan_folder(AUDIO_DIR, AUDIO_EXTENSIONS)

    video_values = [item[1] for item in video_choices]
    audio_values = [item[1] for item in audio_choices]

    selected_video = current_video if current_video in video_values else (
        video_values[0] if video_values else None
    )
    selected_audio = current_audio if current_audio in audio_values else (
        audio_values[0] if audio_values else None
    )

    return (
        gr.update(choices=video_choices, value=selected_video),
        f"找到 {len(video_choices)} 个视频文件。",
        gr.update(choices=audio_choices, value=selected_audio),
        f"找到 {len(audio_choices)} 个音频文件。"
    )


def refresh_merge_lists_on_entry(current_video=None, current_audio=None):
    """进入音视频合并页时刷新视频/音频列表，并保留仍然有效的选择。"""
    video_choices = scan_folder(VIDEO_DIR, VIDEO_EXTENSIONS)
    audio_choices = scan_folder(AUDIO_DIR, AUDIO_EXTENSIONS)

    video_values = [item[1] for item in video_choices]
    audio_values = [item[1] for item in audio_choices]

    selected_video = current_video if current_video in video_values else (
        video_values[0] if video_values else None
    )
    selected_audio = current_audio if current_audio in audio_values else (
        audio_values[0] if audio_values else None
    )

    return (
        gr.update(choices=video_choices, value=selected_video),
        gr.update(choices=audio_choices, value=selected_audio)
    )


# ============================================================
# 16. 音频转码
# ============================================================

def process_audio(source, mode, bitrate):
    if not source:
        raise gr.Error("请先选择音频文件。")

    source = Path(source).resolve()

    if not source.exists():
        raise gr.Error("音频文件不存在。")

    if source.parent != AUDIO_DIR.resolve():
        raise gr.Error("请选择 Audio 文件夹中的音频。")

    if mode == "原始格式":
        return (
            str(source),
            "原始格式：不重新编码，保留源文件。"
        )

    bitrate = int(bitrate)

    if mode == "MP3":
        extension = ".mp3"
        codec = "libmp3lame"
    elif mode == "AAC/M4A":
        extension = ".m4a"
        codec = "aac"
    else:
        raise gr.Error("未知音频格式。")

    ensure_ffmpeg_ready(codec)

    output = OUTPUT_DIR / (
        safe_filename(source.stem)
        + f"_{bitrate}kbps"
        + extension
    )

    try:
        info = probe_media(source)
        duration = float(
            info.get("format", {}).get("duration", 0) or 0
        )
    except Exception:
        duration = 0

    command = [
        FFMPEG,
        "-i", str(source),
        "-vn",
        "-c:a", codec,
        "-b:a", f"{bitrate}k",
        str(output)
    ]

    task_id = launch_ffmpeg_task(
        f"音频转码：{source.name}",
        command,
        duration,
        output
    )

    return (
        str(output),
        f"音频转码任务已启动：{task_id}\n"
        "请在任务管理页面查看实时进度。"
    )


# ============================================================
# 17. 视频转码
# ============================================================

def transcode_video(
    source,
    enabled,
    codec,
    bitrate,
    preset
):
    if not source:
        raise gr.Error("请先选择视频文件。")

    source = Path(source).resolve()

    if not source.exists():
        raise gr.Error("视频文件不存在。")

    if source.parent != VIDEO_DIR.resolve():
        raise gr.Error("视频源文件必须位于 Downloads 文件夹。")

    if not enabled:
        return (
            str(source),
            "未启用转码，保留原始视频。"
        )

    codec_map = {
        "H.264": "libx264",
        "H.265": "libx265"
    }

    preset_map = {
        "快速": "ultrafast",
        "均衡": "medium",
        "高质量": "slow"
    }
    ensure_ffmpeg_ready(codec_map.get(codec))

    encoder = codec_map[codec]
    ffmpeg_preset = preset_map[preset]
    bitrate = int(bitrate)

    if bitrate < 300 or bitrate > 100000:
        raise gr.Error("视频码率范围为300-100000 kbps。")

    output = OUTPUT_DIR / (
        safe_filename(source.stem)
        + "_"
        + codec.replace(".", "")
        + "_"
        + datetime.now().strftime("%Y%m%d_%H%M%S")
        + ".mp4"
    )

    info = probe_media(source)
    duration = float(
        info.get("format", {}).get("duration", 0) or 0
    )

    command = [
        FFMPEG,
        "-i", str(source),
        "-map", "0:v:0",
        "-map", "0:a?",
        "-c:v", encoder,
        "-preset", ffmpeg_preset,
        "-b:v", f"{bitrate}k",
        "-c:a", "copy",
        "-movflags", "+faststart",
        str(output)
    ]

    task_id = launch_ffmpeg_task(
        f"视频转码：{source.name}",
        command,
        duration,
        output
    )

    return (
        str(output),
        f"视频转码任务已启动：{task_id}\n"
        "请在任务管理页面查看实时进度。"
    )


# ============================================================
# 18. 音视频合并
# ============================================================

def merge_media(video_file, audio_file):
    if not video_file or not audio_file:
        raise gr.Error("请选择视频和音频文件。")

    ensure_ffmpeg_ready()

    video = Path(video_file).resolve()
    audio = Path(audio_file).resolve()

    if not video.exists() or not audio.exists():
        raise gr.Error("视频或音频文件不存在。")

    if video.parent != VIDEO_DIR.resolve():
        raise gr.Error("视频文件必须来自 Downloads 文件夹。")

    if audio.parent != AUDIO_DIR.resolve():
        raise gr.Error("音频文件必须来自 Audio 文件夹。")

    video_info = media_summary(video)
    audio_info = media_summary(audio)

    if not video_info["has_video"]:
        raise gr.Error("视频文件不包含视频流。")

    if not audio_info["has_audio"]:
        raise gr.Error("音频文件不包含音频流。")

    output = OUTPUT_DIR / (
        safe_filename(video.stem)
        + "_merged_"
        + datetime.now().strftime("%Y%m%d_%H%M%S")
        + ".mkv"
    )

    duration = video_info["duration"]

    command = [
        FFMPEG,
        "-i", str(video),
        "-i", str(audio),
        "-map", "0:v:0",
        "-map", "1:a:0",
        "-c:v", "copy",
        "-c:a", "copy",
        str(output)
    ]

    task_id = launch_ffmpeg_task(
        f"音视频合并：{video.name}",
        command,
        duration,
        output
    )

    return (
        str(output),
        f"合并任务已启动：{task_id}\n"
        "采用视频和音频直接复制模式，不重新编码。\n"
        "源文件不会删除。"
    )


# ============================================================
# 19. 历史任务列表
# ============================================================

def task_choices():
    choices = []

    for task in sorted(
        TASKS.values(),
        key=lambda x: x.get("created", ""),
        reverse=True
    ):
        label = (
            f"{task.get('created', '')} | "
            f"{task.get('title') or task.get('type')} | "
            f"{task.get('status')} | "
            f"{task.get('id')}"
        )
        choices.append((label, task["id"]))

    return choices


def refresh_task_list():
    return gr.update(
        choices=task_choices(),
        value=(
            task_choices()[0][1]
            if task_choices() else None
        )
    )


def task_detail(task_id):
    task = get_task(task_id)

    if not task:
        return (
            "未选择任务",
            0,
            "",
            ""
        )

    lines = [
        f"任务ID：{task.get('id')}",
        f"任务类型：{task.get('type')}",
        f"标题：{task.get('title')}",
        f"创建时间：{task.get('created')}",
        f"更新时间：{task.get('updated')}",
        f"状态：{task.get('status')}",
        f"进度：{task.get('progress', 0)}%",
        f"是否可续传：{task.get('resumable')}",
        f"恢复说明：{task.get('resume_note', '')}",
        f"错误：{task.get('error', '')}",
        "",
        "视频状态：" + str(task.get("video_status")),
        "视频进度：" + str(task.get("video_progress")) + "%",
        "视频文件：" + str(task.get("video_file")),
        "",
        "音频状态：" + str(task.get("audio_status")),
        "音频进度：" + str(task.get("audio_progress")) + "%",
        "音频文件：" + str(task.get("audio_file")),
    ]

    logs = "\n".join(task.get("logs", [])[-200:])

    return (
        "\n".join(lines),
        float(task.get("progress", 0)),
        logs,
        task.get("status", "")
    )


def resume_selected(task_id):
    return resume_task(task_id)


def pause_selected(task_id):
    return pause_task(task_id)


def stop_selected(task_id):
    return stop_task(task_id)


# ============================================================
# 20. 日志中心
# ============================================================

def read_today_logs():
    path = today_log_file()

    if not path.exists():
        return "今天还没有日志。"

    return path.read_text(
        encoding="utf-8",
        errors="replace"
    )[-100000:]


def read_today_errors():
    path = today_error_file()

    if not path.exists():
        return "今天没有错误日志。"

    return path.read_text(
        encoding="utf-8",
        errors="replace"
    )[-100000:]


def read_all_log_files():
    result = []

    for path in sorted(LOG_DIR.glob("*.log")):
        try:
            result.append(
                f"{path.name} | {format_size(file_size(path))}"
            )
        except Exception:
            pass

    return "\n".join(result) if result else "暂无日志文件。"


def read_recent_logs():
    with LOG_LOCK:
        return "\n".join(RECENT_LOGS[-500:])


def read_current_task_logs():
    """只返回当前最新任务的任务日志，不混入其他任务日志。"""
    with TASK_LOCK:
        tasks = list(TASKS.values())
    if not tasks:
        return "当前没有任务。"
    active_status = {
        "准备中", "下载中", "处理中", "运行中", "暂停中", "已暂停",
        "继续中", "停止中", "程序中断，待恢复"
    }
    active = [t for t in tasks if str(t.get("status", "")) in active_status]
    pool = active if active else tasks
    pool.sort(key=lambda t: str(t.get("updated", t.get("created", ""))))
    task = pool[-1]
    lines = [
        f"当前任务：{task.get('title', '')}",
        f"任务ID：{task.get('id', '')}",
        f"状态：{task.get('status', '')}",
        f"进度：{task.get('progress', 0)}%",
        "",
    ]
    lines.extend(task.get("logs", [])[-500:])
    return "\n".join(lines)


def read_current_error_logs():
    """只显示最近一次错误详情，避免用户在整日错误日志中翻找。"""
    with LOG_LOCK:
        if RECENT_ERRORS:
            return RECENT_ERRORS[-1].strip()
    path = today_error_file()
    if not path.exists():
        # 程序可能刚跨日启动，回退到最近一份错误日志文件。
        candidates = sorted(LOG_DIR.glob("Errors-*.log"), key=lambda x: x.stat().st_mtime)
        if not candidates:
            return "当前没有错误。"
        path = candidates[-1]
    try:
        content = path.read_text(encoding="utf-8", errors="replace").strip()
        blocks = [x.strip() for x in re.split(r"\n={20,}\n", content) if x.strip()]
        return blocks[-1] if blocks else "当前没有错误。"
    except Exception as exc:
        return f"读取当前错误日志失败：{exc}"


# ============================================================
# 21. 环境检测
# ============================================================

def environment_check():
    lines = [
        "YouTube 视频处理工具 V1.5",
        "",
        f"Python：{sys.version}",
        f"Gradio：{gr.__version__}",
        f"yt-dlp：{yt_dlp.version.__version__ if yt_dlp else '未安装'}",
        f"psutil：{'可用' if psutil else '未安装'}",
        f"FFmpeg：{FFMPEG or '未找到'}",
        f"FFprobe：{FFPROBE or '未找到（完整组件自动下载失败时将尝试回退）'}",
        f"完整组件目录：{TOOLS}",
        f"组件自动修复日志：{BOOTSTRAP_LOG}",
        "",
        f"程序目录：{ROOT}",
        f"组件目录：{COMPONENTS}",
        f"视频目录：{VIDEO_DIR}",
        f"音频目录：{AUDIO_DIR}",
        f"输出目录：{OUTPUT_DIR}",
        f"任务记录：{RECORD_DIR}",
        f"日志目录：{LOG_DIR}",
        "",
        "日志策略：按日期建立文件，保留最近7天。",
        "任务策略：JSON持久化，启动时自动扫描未完成任务。",
    ]

    if FFMPEG:
        try:
            result = subprocess.run(
                [FFMPEG, "-hide_banner", "-encoders"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20
            )

            encoder_text = result.stdout + result.stderr

            lines.append("")
            lines.append("编码器检测：")

            for name in [
                "libx264", "libx265",
                "h264_nvenc", "hevc_nvenc",
                "h264_qsv", "hevc_qsv",
                "h264_amf", "hevc_amf"
            ]:
                lines.append(
                    f"{name}："
                    + ("可用" if name in encoder_text else "未检测到")
                )

            filter_result = subprocess.run(
                [FFMPEG, "-hide_banner", "-filters"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20
            )

            filter_text = filter_result.stdout + filter_result.stderr

            lines.append("")
            lines.append(
                "libvmaf滤镜："
                + ("可用" if "libvmaf" in filter_text else "未检测到")
            )
            lines.append(
                "SSIM滤镜："
                + ("可用" if "ssim" in filter_text else "未检测到")
            )
            lines.append(
                "PSNR滤镜："
                + ("可用" if "psnr" in filter_text else "未检测到")
            )

        except Exception as exc:
            lines.append(f"FFmpeg检测失败：{exc}")

    return "\n".join(lines)


# ============================================================
# 22. 任务自动刷新
# ============================================================

def auto_refresh(task_id):
    return task_detail(task_id)


def latest_task_id(task_type=None, title_prefix=None):
    candidates = []
    for item in TASKS.values():
        if task_type and item.get("type") != task_type:
            continue
        if title_prefix and not str(item.get("title", "")).startswith(title_prefix):
            continue
        candidates.append(item)
    if not candidates:
        return ""
    candidates.sort(key=lambda x: x.get("created", ""), reverse=True)
    return candidates[0].get("id", "")


def category_task_detail(category, task_id=""):
    """为功能页面提供独立的任务状态、进度和最近日志。"""
    if not task_id:
        if category == "download":
            task_id = latest_task_id("download")
        elif category == "merge":
            task_id = latest_task_id("ffmpeg", "音视频合并：")
        elif category == "audio":
            task_id = latest_task_id("ffmpeg", "音频转码：")
        elif category == "video":
            task_id = latest_task_id("ffmpeg", "视频转码：")
    task = get_task(task_id) if task_id else None
    if not task:
        return "暂无任务", 0, ""

    if category == "download":
        details = (
            f"任务：{task.get('title', '')}\n状态：{task.get('status', '')}\n"
            f"视频：{task.get('video_status', '')}  {task.get('video_progress', 0)}%\n"
            f"音频：{task.get('audio_status', '')}  {task.get('audio_progress', 0)}%\n"
            f"总进度：{task.get('progress', 0)}%"
        )
        progress = float(task.get("progress", 0) or 0)
    else:
        details = (
            f"任务：{task.get('title', '')}\n状态：{task.get('status', '')}\n"
            f"进度：{task.get('progress', 0)}%\n"
            f"错误：{task.get('error', '')}"
        )
        progress = float(task.get("progress", 0) or 0)
    logs = "\n".join(task.get("logs", [])[-12:])
    return details, progress, logs


def download_panel_refresh(task_id=""):
    """刷新下载信息，并根据真实任务状态同步主按钮文字。"""
    details, progress, logs = category_task_detail("download", task_id)

    if not task_id:
        task_id = latest_task_id("download")
    task = get_task(task_id) if task_id else None

    active_statuses = {"准备中", "下载中", "继续中", "运行中", "处理中"}
    paused_statuses = {"暂停中", "已暂停", "程序中断，待恢复"}

    if not task:
        button_label = "开始下载"
    else:
        status = str(task.get("status", ""))
        if status in active_statuses and not task.get("paused"):
            button_label = "暂停下载"
        elif status in paused_statuses or task.get("paused"):
            button_label = "继续下载"
        else:
            # 下载完成、失败、停止或取消后，恢复初始按钮文字。
            button_label = "开始下载"

    return details, progress, logs, gr.update(value=button_label)


# ============================================================
# 23. 网页界面
# ============================================================

CSS = """
.gradio-container {
    max-width: 1550px !important;
}
"""

with gr.Blocks(
    title="YouTube 视频处理工具 V1.5",
    theme=gr.themes.Soft(),
    css=CSS
) as demo:

    info_state = gr.State(None)
    task_state = gr.State("")

    gr.Markdown(
        """
# YouTube 视频处理工具 V1.5

Windows 本地视频下载、音频下载、媒体转码与合并工具

**任务记录自动保存 · 日志按日期归档 · 下载断点续传**
        """
    )

    with gr.Tabs():

        # ====================================================
        # 下载中心
        # ====================================================

        with gr.Tab("下载中心"):

            gr.Markdown("## 视频地址解析")

            url_input = gr.Textbox(
                label="YouTube 视频地址",
                placeholder="粘贴 YouTube 视频 URL"
            )

            gr.Markdown(
                "如果 YouTube 提示需要登录，可以使用下面的独立登录窗口。"
                "它使用单独的 Chrome 配置，不读取你日常 Chrome 的 Default 配置。"
            )
            with gr.Row():
                youtube_login_button = gr.Button(
                    "打开 YouTube 登录窗口",
                    variant="primary"
                )
                login_status = gr.Textbox(
                    label="登录状态与操作提示",
                    value="尚未启动专用登录窗口。",
                    interactive=False,
                    lines=3,
                    scale=3
                )
            with gr.Row():
                cookie_browser_input = gr.Dropdown(
                    choices=["自动沿用已验证Cookie", "不使用", "专用Chrome登录", "Chrome", "Edge", "Firefox", "Brave"],
                    value="自动沿用已验证Cookie",
                    label="Cookie 使用方式"
                )
                cookie_file_input = gr.File(
                    label="或上传 YouTube Cookie 文件（Netscape 格式 .txt）",
                    file_types=[".txt"],
                    type="filepath"
                )

            youtube_login_button.click(
                open_youtube_login,
                inputs=[],
                outputs=[login_status, cookie_browser_input]
            )

            parse_button = gr.Button(
                "解析视频",
                variant="primary"
            )

            video_info = gr.Textbox(
                label="视频信息",
                lines=6,
                interactive=False
            )

            with gr.Row():
                video_format = gr.Dropdown(
                    label="视频格式",
                    choices=[]
                )

                audio_format = gr.Dropdown(
                    label="音频格式",
                    choices=[]
                )

            parse_button.click(
                parse_video,
                inputs=[url_input, cookie_browser_input, cookie_file_input],
                outputs=[
                    video_info,
                    video_format,
                    audio_format,
                    info_state
                ]
            )

            gr.Markdown("## 下载设置")

            with gr.Row():
                video_threads = gr.Slider(
                    minimum=1,
                    maximum=6,
                    step=1,
                    value=1,
                    label="视频下载线程"
                )

                audio_threads = gr.Slider(
                    minimum=1,
                    maximum=6,
                    step=1,
                    value=1,
                    label="音频下载线程"
                )

            with gr.Row():
                audio_mode = gr.Radio(
                    choices=["原始格式", "MP3", "AAC/M4A"],
                    value="原始格式",
                    label="音频输出格式"
                )

                audio_bitrate = gr.Dropdown(
                    choices=[64, 96, 128, 192, 256, 320],
                    value=192,
                    label="音频码率 kbps"
                )

            gr.Markdown(
                """
线程调整说明：

- 视频和音频分别控制，默认均为1。
- 范围为1～6。
- yt-dlp不能在线修改正在运行进程的分片线程数。
- 调整后会结束对应下载进程，保留断点，再按新线程数启动。
- 多线程效果取决于对应格式和服务器是否支持分片。
                """
            )

            clear_old_files = gr.Checkbox(
                label=(
                    "开始新任务前，清理之前已完成任务的下载视频、"
                    "音频和输出文件（保留组件、日志、任务记录及未完成任务文件）"
                ),
                value=False
            )

            # 下载操作集中放在同一行：主按钮负责开始/暂停/继续，
            # 停止按钮紧邻主按钮，不再放在进度和日志区域下方。
            with gr.Row():
                start_button = gr.Button(
                    "开始下载",
                    variant="primary"
                )
                stop_download_button = gr.Button("停止下载")

            download_message = gr.Textbox(
                label="启动结果",
                interactive=False
            )

            gr.Markdown("### 下载任务实时进度（无需打开任务管理）")
            download_live_info = gr.Textbox(label="下载状态", lines=5, interactive=False)
            download_live_progress = gr.Slider(minimum=0, maximum=100, value=0, label="下载总进度", interactive=False)
            download_live_logs = gr.Textbox(label="当前下载任务日志（点击右上角复制）", lines=6, interactive=False, buttons=["copy"])
            download_live_timer = gr.Timer(2)
            download_live_timer.tick(
                download_panel_refresh,
                inputs=[task_state],
                outputs=[
                    download_live_info,
                    download_live_progress,
                    download_live_logs,
                    start_button
                ]
            )

            start_button.click(
                download_button_action,
                inputs=[
                    task_state,
                    url_input,
                    video_format,
                    audio_format,
                    video_threads,
                    audio_threads,
                    audio_mode,
                    audio_bitrate,
                    info_state,
                    clear_old_files
                ],
                outputs=[task_state, download_message, start_button]
            )

            video_threads.change(
                update_threads,
                inputs=[task_state, video_threads, audio_threads],
                outputs=[download_message]
            )

            audio_threads.change(
                update_threads,
                inputs=[task_state, video_threads, audio_threads],
                outputs=[download_message]
            )

            stop_download_button.click(
                stop_task,
                inputs=[task_state],
                outputs=[download_message]
            )

        # ====================================================
        # 媒体处理中心
        # ====================================================

        with gr.Tab("媒体处理中心") as media_tab:

            gr.Markdown("## 视频文件")

            scan_video_button = gr.Button("扫描 Downloads 视频")

            video_select = gr.Dropdown(
                choices=[],
                label="选择视频文件"
            )

            video_scan_status = gr.Textbox(
                label="扫描状态",
                interactive=False
            )

            scan_video_button.click(
                scan_video,
                inputs=[],
                outputs=[video_select, video_scan_status]
            )

            gr.Markdown("## 音频文件")

            scan_audio_button = gr.Button("扫描 Audio 音频")

            audio_select = gr.Dropdown(
                choices=[],
                label="选择音频文件"
            )

            audio_scan_status = gr.Textbox(
                label="扫描状态",
                interactive=False
            )

            scan_audio_button.click(
                scan_audio,
                inputs=[],
                outputs=[audio_select, audio_scan_status]
            )

            gr.Markdown("## 音频转码")

            process_audio_mode = gr.Radio(
                choices=["原始格式", "MP3", "AAC/M4A"],
                value="原始格式",
                label="音频输出格式"
            )

            process_audio_bitrate = gr.Dropdown(
                choices=[64, 96, 128, 192, 256, 320],
                value=192,
                label="音频码率"
            )

            audio_process_button = gr.Button(
                "处理所选音频",
                variant="primary"
            )

            audio_process_result = gr.Textbox(
                label="音频处理结果",
                lines=5
            )

            audio_process_button.click(
                process_audio,
                inputs=[
                    audio_select,
                    process_audio_mode,
                    process_audio_bitrate
                ],
                outputs=[
                    gr.Textbox(visible=False),
                    audio_process_result
                ]
            )

            audio_live_info = gr.Textbox(label="最近音频转码状态", lines=3, interactive=False)
            audio_live_progress = gr.Slider(minimum=0, maximum=100, value=0, label="音频转码进度", interactive=False)
            audio_live_logs = gr.Textbox(label="当前音频转码任务日志（点击右上角复制）", lines=5, interactive=False, buttons=["copy"])
            audio_live_timer = gr.Timer(2)
            audio_live_timer.tick(
                lambda: category_task_detail("audio"),
                inputs=[],
                outputs=[audio_live_info, audio_live_progress, audio_live_logs]
            )

            gr.Markdown("## 视频转码")

            video_enabled = gr.Checkbox(
                label="启用视频重新编码",
                value=False
            )

            video_codec = gr.Radio(
                choices=["H.264", "H.265"],
                value="H.264",
                label="视频编码"
            )

            video_bitrate = gr.Number(
                value=8000,
                precision=0,
                label="目标视频码率 kbps"
            )

            video_preset = gr.Radio(
                choices=["快速", "均衡", "高质量"],
                value="均衡",
                label="转码预设"
            )

            video_process_button = gr.Button(
                "执行视频处理",
                variant="primary"
            )

            video_process_result = gr.Textbox(
                label="视频处理结果",
                lines=5
            )

            video_process_button.click(
                transcode_video,
                inputs=[
                    video_select,
                    video_enabled,
                    video_codec,
                    video_bitrate,
                    video_preset
                ],
                outputs=[
                    gr.Textbox(visible=False),
                    video_process_result
                ]
            )

            gr.Markdown("### 转码任务实时进度")
            media_live_info = gr.Textbox(label="最近转码任务状态", lines=4, interactive=False)
            media_live_progress = gr.Slider(minimum=0, maximum=100, value=0, label="转码进度", interactive=False)
            media_live_logs = gr.Textbox(label="当前视频转码任务日志（点击右上角复制）", lines=6, interactive=False, buttons=["copy"])
            media_live_timer = gr.Timer(2)
            media_live_timer.tick(
                lambda: category_task_detail("video"),
                inputs=[],
                outputs=[media_live_info, media_live_progress, media_live_logs]
            )

        # ====================================================
        # 音视频合并
        # ====================================================

        with gr.Tab("音视频合并") as merge_tab:

            gr.Markdown(
                """
## 手动选择视频和音频

默认直接复制，不重新编码：

- 视频：`-c:v copy`
- 音频：`-c:a copy`

合并前检查输入媒体流，优先使用 FFprobe；未安装时自动回退到 FFmpeg 探测。
合并完成后再次检查输出流。
源文件不会删除。
                """
            )

            merge_video = gr.Dropdown(
                choices=[],
                label="选择视频文件"
            )

            merge_video_button = gr.Button("刷新视频列表")

            merge_video_button.click(
                scan_video,
                inputs=[],
                outputs=[merge_video, video_scan_status]
            )

            merge_audio = gr.Dropdown(
                choices=[],
                label="选择音频文件"
            )

            merge_audio_button = gr.Button("刷新音频列表")

            merge_audio_button.click(
                scan_audio,
                inputs=[],
                outputs=[merge_audio, audio_scan_status]
            )

            merge_button = gr.Button(
                "开始合并",
                variant="primary"
            )

            merge_result = gr.Textbox(
                label="合并结果",
                lines=6
            )

            gr.Markdown("### 合并任务实时进度")
            merge_live_info = gr.Textbox(label="合并状态", lines=4, interactive=False)
            merge_live_progress = gr.Slider(minimum=0, maximum=100, value=0, label="合并进度", interactive=False)
            merge_live_logs = gr.Textbox(label="当前合并任务日志（点击右上角复制）", lines=6, interactive=False, buttons=["copy"])
            merge_live_timer = gr.Timer(2)
            merge_live_timer.tick(
                lambda: category_task_detail("merge"),
                inputs=[],
                outputs=[merge_live_info, merge_live_progress, merge_live_logs]
            )

            merge_button.click(
                merge_media,
                inputs=[merge_video, merge_audio],
                outputs=[
                    gr.Textbox(visible=False),
                    merge_result
                ]
            )

        # 进入页面时自动扫描文件列表；不使用定时刷新。
        # 原有“扫描/刷新”手动按钮继续保留。
        media_tab.select(
            refresh_media_lists_on_entry,
            inputs=[video_select, audio_select],
            outputs=[
                video_select, video_scan_status,
                audio_select, audio_scan_status
            ]
        )

        merge_tab.select(
            refresh_merge_lists_on_entry,
            inputs=[merge_video, merge_audio],
            outputs=[merge_video, merge_audio]
        )

        # ====================================================
        # 任务管理
        # ====================================================

        with gr.Tab("任务管理"):

            gr.Markdown(
                """
## 所有任务

这里显示当前任务和历史任务。

网页刷新后会重新读取任务记录。
程序异常退出后，下次启动会扫描未完成任务。
下载任务会检查 yt-dlp 断点文件。
FFmpeg 任务在原进程不存在时需要从头执行。
                """
            )

            refresh_tasks_button = gr.Button("刷新任务列表")

            task_selector = gr.Dropdown(
                choices=task_choices(),
                label="选择任务",
                interactive=True
            )

            refresh_tasks_button.click(
                refresh_task_list,
                inputs=[],
                outputs=[task_selector]
            )

            task_information = gr.Textbox(
                label="任务详情",
                lines=16,
                interactive=False
            )

            task_progress = gr.Slider(
                minimum=0,
                maximum=100,
                value=0,
                label="任务进度",
                interactive=False
            )

            task_status_text = gr.Textbox(
                label="任务状态",
                interactive=False
            )

            task_log_output = gr.Textbox(
                label="所选任务日志（点击右上角复制）",
                lines=15,
                interactive=False,
                buttons=["copy"]
            )

            task_detail_button = gr.Button("刷新所选任务详情")

            task_detail_button.click(
                task_detail,
                inputs=[task_selector],
                outputs=[
                    task_information,
                    task_progress,
                    task_log_output,
                    task_status_text
                ]
            )

            with gr.Row():
                task_pause_button = gr.Button("暂停选中任务")
                task_resume_button = gr.Button(
                    "继续 / 恢复选中任务",
                    variant="primary"
                )
                task_stop_button = gr.Button("停止选中任务")

            task_pause_button.click(
                pause_selected,
                inputs=[task_selector],
                outputs=[task_status_text]
            )

            task_resume_button.click(
                resume_selected,
                inputs=[task_selector],
                outputs=[task_status_text]
            )

            task_stop_button.click(
                stop_selected,
                inputs=[task_selector],
                outputs=[task_status_text]
            )

            # 每3秒自动刷新任务详情。
            timer = gr.Timer(3)

            timer.tick(
                auto_refresh,
                inputs=[task_selector],
                outputs=[
                    task_information,
                    task_progress,
                    task_log_output,
                    task_status_text
                ]
            )

        # ====================================================
        # 文件管理
        # ====================================================

        with gr.Tab("文件管理"):

            gr.Markdown(
                """
## 文件目录

- Components：组件
- Downloads：视频下载
- Audio：音频下载
- Output：处理后的输出文件
- Records：任务记录
- Logs：运行日志
- Temp：临时文件
                """
            )

            file_scan_button = gr.Button("刷新文件列表")

            video_file_list = gr.Textbox(
                label="Downloads",
                lines=12
            )

            audio_file_list = gr.Textbox(
                label="Audio",
                lines=12
            )

            output_file_list = gr.Textbox(
                label="Output",
                lines=12
            )

            def refresh_file_lists():
                def show(folder):
                    lines = []
                    for path in sorted(
                        Path(folder).glob("*"),
                        key=lambda p: p.stat().st_mtime if p.exists() else 0,
                        reverse=True
                    ):
                        if path.is_file():
                            lines.append(
                                f"{path.name} | "
                                f"{format_size(file_size(path))}"
                            )
                    return "\n".join(lines) if lines else "文件夹为空。"

                return (
                    show(VIDEO_DIR),
                    show(AUDIO_DIR),
                    show(OUTPUT_DIR)
                )

            file_scan_button.click(
                refresh_file_lists,
                inputs=[],
                outputs=[
                    video_file_list,
                    audio_file_list,
                    output_file_list
                ]
            )

        # ====================================================
        # 组件与系统
        # ====================================================

        with gr.Tab("组件与系统"):

            gr.Markdown(
                """
## 当前组件状态

本版启动脚本负责便携 Python 和网页运行依赖。
FFmpeg、FFprobe、yt-dlp 的可用性由本页实际检测。

FFmpeg 可以放在：

`Components/Tools/ffmpeg.exe`

FFprobe 可以放在：

`Components/Tools/ffprobe.exe`

注意：imageio-ffmpeg 自带的 FFmpeg 不保证包含 NVENC、QSV、AMF 或 libvmaf。
                """
            )

            env_button = gr.Button("检查组件和编码器")

            env_output = gr.Textbox(
                label="检测结果（点击右上角复制）",
                lines=28,
                interactive=False,
                buttons=["copy"]
            )

            env_button.click(
                environment_check,
                inputs=[],
                outputs=[env_output]
            )

        # ====================================================
        # 日志中心
        # ====================================================

        # 日志中心固定放在全部标签页下方，始终可见。
        with gr.Column():

            gr.Markdown(
                """
## 日志中心

这里只显示当前最新任务的日志和最近一次错误日志，避免整日混合日志影响排查。
完整日期日志仍按日期保存在 Logs 文件夹中，保留最近7天。
每个日志框右上角均有复制按钮。
                """
            )

            current_task_refresh_button = gr.Button("刷新当前任务日志")
            current_task_log_view = gr.Textbox(
                label="当前任务日志（点击右上角复制）",
                lines=18,
                interactive=False,
                buttons=["copy"]
            )
            current_task_refresh_button.click(
                read_current_task_logs,
                inputs=[],
                outputs=[current_task_log_view]
            )

            current_error_refresh_button = gr.Button("刷新当前错误日志")
            current_error_view = gr.Textbox(
                label="当前错误日志（点击右上角复制）",
                lines=14,
                interactive=False,
                buttons=["copy"]
            )
            current_error_refresh_button.click(
                read_current_error_logs,
                inputs=[],
                outputs=[current_error_view]
            )

            # 自动刷新当前任务和错误信息，用户无需手动翻找日期文件。
            log_live_timer = gr.Timer(3)
            log_live_timer.tick(
                lambda: (read_current_task_logs(), read_current_error_logs()),
                inputs=[],
                outputs=[current_task_log_view, current_error_view]
            )

            log_files_button = gr.Button("查看最近7天日志文件")
            log_files_view = gr.Textbox(
                label="日志文件列表",
                lines=6,
                interactive=False,
                buttons=["copy"]
            )
            log_files_button.click(
                read_all_log_files,
                inputs=[],
                outputs=[log_files_view]
            )

    gr.Markdown(
        """
---

### 数据保护规则

程序不会自动删除：

- Components 组件目录
- Records 任务记录
- Logs 日志
- 未完成任务的文件
- 下载断点文件 `.part`、`.ytdl`
- 原始源文件

任务完成后，只清理该任务专属的临时目录。
开始新任务时，只有勾选清理选项才会清理已完成任务关联的媒体文件。
        """
    )


# ============================================================
# 24. 启动
# ============================================================

if __name__ == "__main__":

    log("=" * 70)
    log("YouTube 视频处理工具 V1.5 启动。")
    log(f"Python：{sys.version}")
    log(f"Gradio：{gr.__version__}")
    log(f"yt-dlp：{yt_dlp.version.__version__ if yt_dlp else '未安装'}")
    log(f"FFmpeg：{FFMPEG or '未找到'}")
    log(f"FFprobe：{FFPROBE or '未找到'}")
    log(f"psutil：{'可用' if psutil else '未安装'}")

    load_task_records()

    log("日志保留策略：最近7天。")
    log("历史任务扫描结束。")
    log("网页服务正在启动。")

    demo.queue(
        default_concurrency_limit=16,
        max_size=64
    )

    demo.launch(
        server_name="127.0.0.1",
        server_port=7860,
        share=False,
        inbrowser=True,
        show_error=True
    )