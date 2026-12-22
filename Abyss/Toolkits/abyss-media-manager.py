#!/usr/bin/env python3
"""
Abyss Media Manager - PyQt6 frontend for preparing and uploading videos / comics.

Integrates the local preparation workflows from update-video.py and image-creator.py,
and invokes abyss-upload.py to upload through the Abyss Task Web API.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import importlib.util
import threading
import types
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Optional

from PyQt6.QtCore import (
    QObject,
    QProcess,
    QRunnable,
    QSettings,
    QSize,
    Qt,
    QThread,
    QThreadPool,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import QIcon, QImage, QImageReader, QPixmap
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

VIDEO_EXTENSIONS = [".mp4", ".mkv", ".webm", ".mov", ".ogg", ".ts", ".m2ts"]
IMAGE_EXTENSIONS = [".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff"]
SCRIPT_DIR = Path(__file__).resolve().parent
UPLOAD_SCRIPT = SCRIPT_DIR / "abyss-upload.py"


def natural_sort_key(s: str) -> list[Any]:
    return [int(text) if text.isdigit() else text.lower() for text in re.split(r"([0-9]+)", s)]


def scan_images(directory: Path) -> list[str]:
    if not directory.is_dir():
        return []
    files = [
        p.name for p in directory.iterdir()
        if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS
    ]
    files.sort(key=natural_sort_key)
    return files


def make_editable_combo(placeholder: str) -> QComboBox:
    combo = QComboBox()
    combo.setEditable(True)
    combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
    combo.setMaxVisibleItems(15)
    combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    combo.setMinimumContentsLength(8)
    if combo.lineEdit() is not None:
        combo.lineEdit().setPlaceholderText(placeholder)
    return combo


def populate_combo(combo: QComboBox, items: list[str]) -> None:
    current = combo.currentText().strip()
    unique = sorted({str(item).strip() for item in items if str(item).strip()}, key=natural_sort_key)
    combo.blockSignals(True)
    combo.clear()
    combo.addItems(unique)
    combo.setCurrentText(current)
    combo.blockSignals(False)


def parse_json_maybe_double_encoded(resp: Any) -> Any:
    text = (getattr(resp, "text", "") or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except Exception:
        return None
    if isinstance(data, str):
        try:
            return json.loads(data)
        except Exception:
            return data
    return data


def load_upload_module() -> Any:
    spec = importlib.util.spec_from_file_location("abyss_upload_client_for_manager", UPLOAD_SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载上传脚本: {UPLOAD_SCRIPT}")
    upload_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(upload_mod)
    return upload_mod


def fetch_remote_video_options(url: str, user: str, key_file: str,
                               log: Optional[Callable[[str], None]] = None) -> dict[str, list[str]]:
    upload_mod = load_upload_module()

    args = types.SimpleNamespace(
        session_file=None,
        url=url,
        user=user,
        key=None,
        key_file=key_file,
        insecure=False,
        crt=None,
        tunnel_port=4096,
    )
    client, _, _ = upload_mod.build_client(args)
    try:
        classes_resp = client.request("GET", "/api/Video", timeout=30)
        classes_data = parse_json_maybe_double_encoded(classes_resp)
        classes = [str(c).strip() for c in classes_data if str(c).strip()] if isinstance(classes_data, list) else []

        authors: set[str] = set()
        groups: set[str] = set()
        for klass in classes:
            enc = urllib.parse.quote(klass, safe="")
            ids_resp = client.request("GET", f"/api/Video/{enc}", timeout=30)
            ids_data = parse_json_maybe_double_encoded(ids_resp)
            ids = [str(x) for x in ids_data if isinstance(x, (str, int))] if isinstance(ids_data, list) else []
            if not ids:
                continue
            bulk_resp = client.request("POST", f"/api/Video/{enc}/bulkquery", json=ids, timeout=60)
            videos = parse_json_maybe_double_encoded(bulk_resp)
            if isinstance(videos, list):
                for video in videos:
                    if not isinstance(video, dict):
                        continue
                    author = video.get("author")
                    group = video.get("group")
                    if author is not None and str(author).strip():
                        authors.add(str(author).strip())
                    if group is not None and str(group).strip():
                        groups.add(str(group).strip())
            if log:
                log(f"已读取分类 {klass}: {len(ids)} 项")

        return {
            "klasses": sorted(set(classes), key=natural_sort_key),
            "authors": sorted(authors, key=natural_sort_key),
            "groups": sorted(groups, key=natural_sort_key),
        }
    finally:
        if client.endpoint.proxy is not None:
            client.endpoint.proxy.close()


def fetch_existing_videos_for_klass(
    url: str,
    user: str,
    key_file: str,
    klass: str,
    upload_mod: Optional[Any] = None,
) -> dict[tuple[str, str, str], tuple[str, str]]:
    mod = upload_mod or load_upload_module()
    args = types.SimpleNamespace(
        session_file=None,
        url=url,
        user=user,
        key=None,
        key_file=key_file,
        insecure=False,
        crt=None,
        tunnel_port=4096,
    )
    client, _, _ = mod.build_client(args)
    try:
        return mod.fetch_existing_video_keys(client, klass)
    finally:
        if client.endpoint.proxy is not None:
            client.endpoint.proxy.close()


def find_video_in_dir(base_path: Path) -> Optional[Path]:
    if not base_path.is_dir():
        return None
    for ext in VIDEO_EXTENSIONS:
        for p in sorted(base_path.iterdir(), key=lambda x: x.name):
            if p.is_file() and p.name.lower() == "video" + ext:
                return p
    for p in sorted(base_path.iterdir(), key=lambda x: x.name):
        if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS:
            return p
    return None


def probe_duration_seconds(video_path: Path) -> float:
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(video_path),
            ],
            capture_output=True, text=True, check=True,
        )
        return float(result.stdout.strip())
    except Exception as e:
        raise RuntimeError(f"ffprobe 读取时长失败: {e}") from e


def get_video_duration_ms(video_path: Path) -> int:
    try:
        return int(probe_duration_seconds(video_path) * 1000)
    except Exception:
        return 0


def create_cover(video_path: Path, output_path: Path, time_percent: float,
                 log: Optional[Callable[[str], None]] = None,
                 duration: Optional[float] = None) -> None:
    if duration is None:
        duration = probe_duration_seconds(video_path)
    if duration <= 0:
        raise RuntimeError("视频时长无效，无法生成封面")
    percent = max(0.0, min(1.0, time_percent))
    timestamp = duration * percent
    if log:
        log(f"生成封面 @ {timestamp:.2f}s ({percent * 100:.0f}%) -> {output_path.name}")
    try:
        result = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-threads", "1", "-ss", str(timestamp), "-i", str(video_path),
                "-vframes", "1", "-pix_fmt", "yuvj420p", str(output_path), "-y",
            ],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or f"exit {result.returncode}")
    except Exception as e:
        raise RuntimeError(f"生成封面失败: {e}") from e


def create_thumbnails(video_path: Path, gallery_path: Path, num_thumbnails: int = 10,
                      log: Optional[Callable[[str], None]] = None,
                      duration: Optional[float] = None,
                      executor: Optional[ThreadPoolExecutor] = None,
                      workers: Optional[int] = None) -> None:
    gallery_path.mkdir(parents=True, exist_ok=True)
    if num_thumbnails <= 0:
        return
    if duration is None:
        duration = probe_duration_seconds(video_path)
    if duration <= 0:
        return
    interval = duration / (num_thumbnails + 1)

    def extract_one(i: int) -> tuple[int, float]:
        timestamp = (i + 1) * interval
        output_thumbnail_path = gallery_path / f"{i}.jpg"
        result = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-threads", "1", "-ss", str(timestamp), "-i", str(video_path),
                "-vframes", "1", "-pix_fmt", "yuvj420p", "-q:v", "2",
                str(output_thumbnail_path), "-y",
            ],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"提取缩略图 {i + 1}/{num_thumbnails} 失败: "
                f"{result.stderr.strip() or f'exit {result.returncode}'}"
            )
        return i, timestamp

    if executor is None:
        worker_count = workers or max(1, min(4, os.cpu_count() or 1, num_thumbnails))
        with ThreadPoolExecutor(max_workers=worker_count) as own_executor:
            _run_thumbnail_tasks(num_thumbnails, log, own_executor, extract_one)
    else:
        _run_thumbnail_tasks(num_thumbnails, log, executor, extract_one)


def _run_thumbnail_tasks(num_thumbnails: int,
                         log: Optional[Callable[[str], None]], executor: ThreadPoolExecutor,
                         extract_one: Callable[[int], tuple[int, float]]) -> None:
    futures = {executor.submit(extract_one, i): i for i in range(num_thumbnails)}
    completed = 0
    try:
        for future in as_completed(futures):
            index, timestamp = future.result()
            completed += 1
            if log:
                log(f"提取缩略图 {completed}/{num_thumbnails} (#{index} @ {timestamp:.2f}s)")
    except Exception:
        for future in futures:
            future.cancel()
        raise


def copy_with_conflict_avoid(src: Path, dst: Path) -> Path:
    final = dst
    if not final.exists():
        shutil.copy2(src, final)
        return final
    stem, suffix = dst.stem, dst.suffix
    i = 1
    while True:
        candidate = dst.with_name(f"{stem}_{i}{suffix}")
        if not candidate.exists():
            shutil.copy2(src, candidate)
            return candidate
        i += 1


def next_numeric_directory(parent: Path) -> Path:
    parent.mkdir(parents=True, exist_ok=True)
    existing: set[int] = set()
    for item in parent.iterdir():
        if item.is_dir() and item.name.isdigit():
            existing.add(int(item.name))
    num = 1
    while num in existing:
        num += 1
    return parent / str(num)


def update_video_summary(project_dir: Path, name: Optional[str] = None,
                         author: Optional[str] = None,
                         group: Optional[str] = None) -> dict:
    summary_path = project_dir / "summary.json"
    existing: dict[str, Any] = {}
    if summary_path.exists():
        try:
            loaded = json.loads(summary_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}

    video_path = find_video_in_dir(project_dir)
    gallery_dir = project_dir / "gallery"
    gallery_files = sorted(
        [p.name for p in gallery_dir.iterdir() if p.is_file()],
        key=natural_sort_key,
    ) if gallery_dir.is_dir() else []

    summary = dict(existing)
    summary["name"] = name if name is not None else (existing.get("name") or (video_path.stem if video_path else project_dir.name))
    summary["author"] = author if author is not None else existing.get("author", "anonymous")
    if group is not None:
        summary["group"] = group
    elif "group" not in summary:
        summary["group"] = ""
    summary["duration"] = get_video_duration_ms(video_path) if video_path else 0
    summary["gallery"] = gallery_files
    summary.setdefault("comment", [])
    summary.setdefault("star", False)
    summary.setdefault("like", 0)

    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=4), encoding="utf-8")
    return summary


def prepare_video_project(
    source: Path,
    output_root: Path,
    name: str,
    author: str,
    group: str,
    make_thumbnails: bool = True,
    thumbnail_count: int = 10,
    cover_percent: float = 0.5,
    copy_subtitle: bool = True,
    log: Optional[Callable[[str], None]] = None,
) -> Path:
    if not source.exists():
        raise ValueError(f"源路径不存在: {source}")

    if source.is_file():
        video_source = source
        source_dir = None
    elif source.is_dir():
        source_dir = source
        video_source = find_video_in_dir(source_dir)
        if video_source is None:
            raise ValueError(f"源目录中没有找到受支持的视频文件: {source}")
    else:
        raise ValueError(f"无效的源路径: {source}")

    output_root.mkdir(parents=True, exist_ok=True)
    project_dir = next_numeric_directory(output_root)
    project_dir.mkdir(parents=True, exist_ok=True)
    gallery_dir = project_dir / "gallery"
    gallery_dir.mkdir(parents=True, exist_ok=True)

    dest_video = project_dir / ("video" + video_source.suffix.lower())
    if log:
        log(f"创建项目目录: {project_dir}")
        log(f"复制视频: {video_source.name} -> {dest_video.name}")
    shutil.copy2(video_source, dest_video)

    # Gallery images from source dir take precedence; otherwise generate thumbnails.
    copied_images = 0
    image_sources: list[Path] = []
    if source_dir is not None:
        image_sources = [source_dir / n for n in scan_images(source_dir)]
        if not image_sources and (source_dir / "gallery").is_dir():
            image_sources = [source_dir / "gallery" / n for n in scan_images(source_dir / "gallery")]
        for img in image_sources:
            if img.is_file():
                final = copy_with_conflict_avoid(img, gallery_dir / img.name)
                if log:
                    log(f"复制画廊图片: {img.name} -> {final.name}")
                copied_images += 1

    if copy_subtitle:
        for candidate in (
            video_source.with_suffix(".vtt"),
            video_source.with_suffix(".VTT"),
            project_dir / "subtitle.vtt",
        ):
            if candidate.exists() and candidate.is_file():
                if candidate.resolve() != (project_dir / "subtitle.vtt").resolve():
                    shutil.copy2(candidate, project_dir / "subtitle.vtt")
                    if log:
                        log(f"复制字幕: {candidate.name} -> subtitle.vtt")
                break

    need_thumbnails = copied_images == 0 and make_thumbnails and thumbnail_count > 0
    cover_path = project_dir / "cover.jpg"
    duration: Optional[float] = None
    try:
        duration = probe_duration_seconds(dest_video)
    except Exception as e:
        if log:
            log(f"警告: ffprobe 读取时长失败: {e}")

    if duration is not None and duration > 0:
        if need_thumbnails:
            worker_count = min(max(2, min(4, os.cpu_count() or 1)), thumbnail_count + 1)
        else:
            worker_count = 1
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            cover_future = executor.submit(
                create_cover, dest_video, cover_path, cover_percent, log, duration
            )
            try:
                if need_thumbnails:
                    create_thumbnails(
                        dest_video, gallery_dir, thumbnail_count,
                        log=log, duration=duration, executor=executor,
                    )
            except Exception:
                cover_future.cancel()
                raise
            try:
                cover_future.result()
            except Exception as e:
                if log:
                    log(f"警告: 自动生成封面失败: {e}")

    default_name = name.strip() or (video_source.stem if source.is_file() else source_dir.name)
    update_video_summary(
        project_dir,
        name=default_name,
        author=author.strip() or "Anonymous",
        group=group.strip(),
    )
    if log:
        log("视频项目准备完成")
    return project_dir


def get_comic_pages(directory: Path, summary: Optional[dict] = None) -> list[str]:
    existing = scan_images(directory)
    if not existing:
        return []
    existing_set = set(existing)
    if summary and isinstance(summary.get("list"), list):
        ordered = [str(name) for name in summary["list"] if str(name) in existing_set]
        seen = set(ordered)
        ordered.extend([name for name in existing if name not in seen])
        if ordered:
            return ordered
    return existing


def rename_comic_pages(directory: Path, pages: list[str]) -> tuple[list[str], dict[str, str]]:
    if not pages:
        return [], {}
    digits = len(str(len(pages)))
    mapping: dict[str, str] = {}
    temps: list[tuple[Path, str, str]] = []
    for i, old_name in enumerate(pages, start=1):
        old_path = directory / old_name
        if not old_path.is_file():
            raise ValueError(f"图片不存在: {old_path}")
        ext = old_path.suffix
        new_name = f"{i:0{digits}d}{ext}"
        mapping[old_name] = new_name
        if old_name != new_name:
            temp_name = f".__abyss_tmp_{i}_{os.getpid()}_{id(old_path)}"
            temps.append((old_path, temp_name, new_name))

    # Two-phase rename avoids collisions between existing and target names.
    renamed_to_temp: list[tuple[Path, Path]] = []
    try:
        for old_path, temp_name, _ in temps:
            temp_path = directory / temp_name
            old_path.rename(temp_path)
            renamed_to_temp.append((old_path, temp_path))
        for old_path, temp_name, new_name in temps:
            (directory / temp_name).rename(directory / new_name)
    except Exception:
        # Best-effort rollback for already moved files
        for old_path, temp_path in reversed(renamed_to_temp):
            if temp_path.exists():
                temp_path.rename(old_path)
        raise

    return [mapping.get(name, name) for name in pages], mapping


def write_comic_summary(
    directory: Path,
    comic_name: str,
    author: str,
    tags: list[str],
    bookmarks: list[dict[str, str]],
    pages: list[str],
    cover: str = "",
) -> dict:
    summary_path = directory / "summary.json"
    existing: dict[str, Any] = {}
    if summary_path.exists():
        try:
            loaded = json.loads(summary_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}

    page_set = set(pages)
    clean_bookmarks = [
        {"page": b["page"], "name": b["name"]}
        for b in bookmarks
        if b.get("page") in page_set and b.get("name")
    ]
    summary = dict(existing)
    summary.update({
        "comic_name": comic_name,
        "page_count": len(pages),
        "cover": cover if cover in page_set else "",
        "bookmarks": clean_bookmarks,
        "author": author,
        "tags": tags,
        "list": list(pages),
    })
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


class ThumbnailSignals(QObject):
    loaded = pyqtSignal(int, int, QImage)


class ThumbnailTask(QRunnable):
    def __init__(self, generation: int, index: int, path: Path, size: QSize,
                 signals: ThumbnailSignals):
        super().__init__()
        self.setAutoDelete(True)
        self.generation = generation
        self.index = index
        self.path = str(path)
        self.size = size
        self.signals = signals

    def run(self) -> None:
        reader = QImageReader(self.path)
        reader.setAutoTransform(True)
        img_size = reader.size()
        if img_size.isValid():
            reader.setScaledSize(img_size.scaled(self.size, Qt.AspectRatioMode.KeepAspectRatio))
        image = reader.read()
        if not image.isNull():
            try:
                self.signals.loaded.emit(self.generation, self.index, image)
            except RuntimeError:
                pass


class FunctionWorker(QThread):
    log = pyqtSignal(str)
    finishedWithResult = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, fn: Callable[[Callable[[str], None]], Any], parent: Optional[QObject] = None):
        super().__init__(parent)
        self._fn = fn

    def run(self) -> None:
        try:
            result = self._fn(lambda msg: self.log.emit(str(msg)))
            self.finishedWithResult.emit(result)
        except Exception as e:
            self.failed.emit(str(e))


def expand_video_batch_paths(paths: list[Path]) -> list[Path]:
    """Expand dropped paths into individual video files (direct children for directories)."""
    result: list[Path] = []
    seen: set[str] = set()
    for raw in paths:
        try:
            p = raw.expanduser().resolve()
        except Exception:
            continue
        if not p.exists():
            continue
        candidates: list[Path] = []
        if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS:
            candidates.append(p)
        elif p.is_dir():
            candidates.extend(
                child for child in sorted(p.iterdir(), key=lambda x: natural_sort_key(x.name))
                if child.is_file() and child.suffix.lower() in VIDEO_EXTENSIONS
            )
        for candidate in candidates:
            key = str(candidate)
            if key not in seen:
                seen.add(key)
                result.append(candidate)
    return result


def resolve_batch_video_name(input_path: Path) -> str:
    if input_path.is_dir():
        video = find_video_in_dir(input_path)
        return video.stem if video is not None else input_path.name
    return input_path.stem


def prepare_batch_project(input_path: Path, output_root: Path, group: str, author: str,
                          make_thumbnails: bool, copy_subtitle: bool,
                          log: Callable[[str], None]) -> Path:
    if not input_path.exists():
        raise ValueError(f"视频文件不存在: {input_path}")

    if input_path.is_dir():
        video = find_video_in_dir(input_path)
        if video is None:
            raise ValueError(f"目录中没有找到受支持的视频文件: {input_path}")
        source = video
        default_name = video.stem
    elif input_path.is_file() and input_path.suffix.lower() in VIDEO_EXTENSIONS:
        source = input_path
        default_name = input_path.stem
    else:
        raise ValueError(f"不支持的视频文件: {input_path}")

    final_author = author.strip() or "Anonymous"
    return prepare_video_project(
        source,
        output_root,
        default_name,
        final_author,
        group,
        make_thumbnails=make_thumbnails,
        thumbnail_count=10,
        cover_percent=0.5,
        copy_subtitle=copy_subtitle,
        log=log,
    )


def upload_project_process(project_dir: Path, fields: dict[str, Any], conn: dict[str, Any],
                           log_cb: Callable[[str], None],
                           cancel_event: threading.Event) -> tuple[str, str]:
    summary: dict[str, Any] = {}
    try:
        loaded = json.loads((project_dir / "summary.json").read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            summary = loaded
    except Exception:
        pass

    name = str(summary.get("name") or project_dir.name)
    author = str(summary.get("author") or fields.get("author") or "Anonymous")
    group = str(fields.get("group") or "")
    args = [
        str(conn["python"]), str(conn["script"]),
        "video", str(project_dir),
        "--klass", str(fields["klass"]),
        "--name", name,
        "--author", author,
        "--group", group,
        "--url", str(conn["url"]),
        "--user", str(conn["user"]),
        "--key-file", str(conn["key_file"]),
        "--workers", str(conn["workers"]),
    ]
    if conn.get("permission"):
        args += ["--permission", str(conn["permission"])]

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1, env=env,
    )
    detail_lines: list[str] = []
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if cancel_event.is_set():
                proc.terminate()
                break
            for line in raw_line.replace("\r", "\n").splitlines():
                line = line.strip()
                if not line or line.startswith("Uploading chunks"):
                    continue
                detail_lines.append(line)
                log_cb(f"[{project_dir.name}] {line}")
        rc = proc.wait()
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
            proc.wait()

    if cancel_event.is_set():
        raise InterruptedError("已取消")
    if rc != 0:
        msg = detail_lines[-1] if detail_lines else f"上传失败 (exit {rc})"
        raise RuntimeError(msg)
    for line in reversed(detail_lines):
        if "Skipped duplicate video" in line:
            return "跳过", line
    for line in reversed(detail_lines):
        if "Completed" in line:
            return "完成", line
    return "完成", "上传完成"


class BatchWorker(QThread):
    log = pyqtSignal(str)
    itemStatus = pyqtSignal(int, str, str)
    finishedBatch = pyqtSignal(int, int, int, bool)

    def __init__(self, items: list[Path], fields: dict[str, Any], conn: dict[str, Any],
                 cancel_event: threading.Event, parent: Optional[QObject] = None):
        super().__init__(parent)
        self.items = items
        self.fields = fields
        self.conn = conn
        self.cancel_event = cancel_event

    def run(self) -> None:
        success = 0
        skipped = 0
        failed = 0
        cancelled = False
        klass = str(self.fields["klass"]).strip()
        group = str(self.fields["group"])
        author = str(self.fields["author"]).strip() or "Anonymous"

        try:
            upload_mod = load_upload_module()
            self.log.emit(f"[批处理] 正在检查服务器分类 {klass} 中的已有视频...")
            existing_keys = fetch_existing_videos_for_klass(
                str(self.conn["url"]),
                str(self.conn["user"]),
                str(self.conn["key_file"]),
                klass,
                upload_mod=upload_mod,
            )
            self.log.emit(f"[批处理] 已加载 {len(existing_keys)} 条现有视频索引（按 同组/同作者/同名 去重）")
        except Exception as e:
            self.log.emit(f"[批处理] 检查服务器已有视频失败，已中止批处理: {e}")
            for index in range(len(self.items)):
                self.itemStatus.emit(index, "失败", f"查重失败: {e}"[:300])
            self.finishedBatch.emit(0, 0, len(self.items), False)
            return

        for index, item in enumerate(self.items):
            if self.cancel_event.is_set():
                cancelled = True
                break
            video_name = resolve_batch_video_name(item)
            key = upload_mod.normalize_video_key(group, author, video_name)
            if key in existing_keys:
                existing_klass, existing_id = existing_keys[key]
                detail = f"已存在（同组/作者/名称）: {existing_klass}/{existing_id}"
                self.itemStatus.emit(index, "跳过", detail)
                self.log.emit(f"[跳过] {item.name} -> {detail}")
                skipped += 1
                continue

            self.itemStatus.emit(index, "准备中", "")
            try:
                project_dir = prepare_batch_project(
                    item,
                    Path(str(self.fields["output_root"])).expanduser(),
                    group,
                    author,
                    bool(self.fields["make_thumbnails"]),
                    bool(self.fields["copy_subtitle"]),
                    lambda msg, name=item.name: self.log.emit(f"[{name}] {msg}"),
                )
                if self.cancel_event.is_set():
                    cancelled = True
                    self.itemStatus.emit(index, "已取消", "用户取消")
                    break
                self.itemStatus.emit(index, "上传中", str(project_dir))
                status, detail = upload_project_process(
                    project_dir, self.fields, self.conn,
                    lambda msg: self.log.emit(msg),
                    self.cancel_event,
                )
                self.itemStatus.emit(index, status, detail)
                if status == "跳过":
                    skipped += 1
                    existing_keys.setdefault(key, (klass, "existing"))
                else:
                    success += 1
                    m = re.search(r"targetId=(\d+)", detail)
                    existing_keys[key] = (klass, m.group(1) if m else "new")
            except InterruptedError:
                cancelled = True
                self.itemStatus.emit(index, "已取消", "用户取消")
                break
            except Exception as e:
                failed += 1
                self.log.emit(f"[失败] {item}: {e}")
                self.itemStatus.emit(index, "失败", str(e)[:300])
        self.finishedBatch.emit(success, skipped, failed, cancelled)


class ComicTab(QWidget):
    uploadRequested = pyqtSignal(str, list, QPushButton)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.directory: Optional[Path] = None
        self.pages: list[str] = []
        self.bookmarks: list[dict[str, str]] = []
        self._thumb_generation = 0
        self._thumb_pool = QThreadPool(self)
        self._thumb_pool.setMaxThreadCount(4)
        self._thumb_signals = ThumbnailSignals()
        self._thumb_signals.loaded.connect(self._on_thumbnail_loaded)

        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)

        top_row = QHBoxLayout()
        top_row.addWidget(QLabel("漫画目录:"))
        self.dir_edit = QLineEdit()
        self.dir_edit.setPlaceholderText("包含图片和 summary.json 的目录")
        top_row.addWidget(self.dir_edit, 1)
        browse_btn = QPushButton("选择目录")
        browse_btn.clicked.connect(self._browse_dir)
        top_row.addWidget(browse_btn)
        load_btn = QPushButton("加载 / 刷新")
        load_btn.clicked.connect(self.load_directory)
        top_row.addWidget(load_btn)
        root.addLayout(top_row)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        root.addWidget(splitter, 1)

        # Left: page grid
        left_widget = QWidget()
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0, 0, 0, 0)
        self.page_hint = QLabel("未加载图片")
        left_layout.addWidget(self.page_hint)
        self.page_list = QListWidget()
        self.page_list.setViewMode(QListWidget.ViewMode.IconMode)
        self.page_list.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.page_list.setMovement(QListWidget.Movement.Static)
        self.page_list.setIconSize(QSize(140, 140))
        self.page_list.setGridSize(QSize(190, 195))
        self.page_list.setUniformItemSizes(True)
        self.page_list.setWordWrap(False)
        self.page_list.setSpacing(4)
        self.page_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.page_list.currentItemChanged.connect(self._on_page_changed)
        self.page_list.itemDoubleClicked.connect(lambda _: self.add_bookmark_for_selected())
        left_layout.addWidget(self.page_list, 1)
        splitter.addWidget(left_widget)

        # Right: preview + metadata + bookmarks
        right_scroll = QScrollArea()
        right_scroll.setWidgetResizable(True)
        right_scroll.setFrameShape(QFrame.Shape.NoFrame)
        right_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        right_widget = QWidget()
        right_layout = QVBoxLayout(right_widget)
        right_layout.setContentsMargins(4, 0, 4, 0)
        right_scroll.setWidget(right_widget)
        splitter.addWidget(right_scroll)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([700, 420])

        self.preview_label = QLabel("选择图片预览")
        self.preview_label.setMinimumSize(280, 200)
        self.preview_label.setMaximumHeight(230)
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_label.setStyleSheet("background:#1e1e1e; color:#aaaaaa; border:1px solid #444;")
        right_layout.addWidget(self.preview_label)

        self.selected_page_label = QLabel("当前页: -")
        self.selected_page_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.selected_page_label.setWordWrap(True)
        right_layout.addWidget(self.selected_page_label)

        meta_group = QGroupBox("元数据")
        form = QFormLayout(meta_group)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.name_edit = QLineEdit()
        self.author_edit = QLineEdit()
        self.tags_edit = QLineEdit()
        self.tags_edit.setPlaceholderText("多个标签用英文逗号分隔")
        self.cover_combo = QComboBox()
        self.cover_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.cover_combo.setMinimumContentsLength(8)
        self.cover_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        form.addRow("标题:", self.name_edit)
        form.addRow("作者:", self.author_edit)
        form.addRow("标签:", self.tags_edit)
        form.addRow("封面:", self.cover_combo)
        right_layout.addWidget(meta_group)

        bm_group = QGroupBox("书签")
        bm_layout = QVBoxLayout(bm_group)
        self.bookmark_list = QListWidget()
        self.bookmark_list.setMinimumHeight(100)
        self.bookmark_list.setMaximumHeight(150)
        self.bookmark_list.itemDoubleClicked.connect(self._on_bookmark_double_clicked)
        bm_layout.addWidget(self.bookmark_list)
        add_btn = QPushButton("为当前页添加书签")
        add_btn.clicked.connect(self.add_bookmark_for_selected)
        bm_layout.addWidget(add_btn)
        bm_btn_row = QHBoxLayout()
        rename_btn = QPushButton("重命名")
        rename_btn.clicked.connect(self.rename_selected_bookmark)
        del_btn = QPushButton("删除")
        del_btn.clicked.connect(self.delete_selected_bookmark)
        up_btn = QPushButton("上移")
        up_btn.clicked.connect(lambda: self.move_selected_bookmark(-1))
        down_btn = QPushButton("下移")
        down_btn.clicked.connect(lambda: self.move_selected_bookmark(1))
        for btn in (rename_btn, del_btn, up_btn, down_btn):
            bm_btn_row.addWidget(btn)
        bm_layout.addLayout(bm_btn_row)
        right_layout.addWidget(bm_group)

        action_row1 = QHBoxLayout()
        self.rename_btn = QPushButton("规范文件名（按序重命名）")
        self.rename_btn.clicked.connect(self.rename_pages)
        save_btn = QPushButton("保存元数据")
        save_btn.clicked.connect(self.save_summary)
        action_row1.addWidget(self.rename_btn, 2)
        action_row1.addWidget(save_btn, 1)
        right_layout.addLayout(action_row1)

        action_row2 = QHBoxLayout()
        self.preset_spin = QSpinBox()
        self.preset_spin.setRange(0, 9)
        self.preset_spin.setValue(1)
        self.preset_spin.setPrefix("XZ预设 ")
        self.upload_btn = QPushButton("上传当前漫画")
        self.upload_btn.clicked.connect(self.upload)
        action_row2.addWidget(self.preset_spin)
        action_row2.addWidget(self.upload_btn, 1)
        right_layout.addLayout(action_row2)
        right_layout.addStretch(1)

    def _browse_dir(self) -> None:
        start = self.dir_edit.text().strip() or str(Path.home())
        d = QFileDialog.getExistingDirectory(self, "选择漫画目录", start)
        if d:
            self.dir_edit.setText(d)
            self.load_directory()

    def load_directory(self) -> bool:
        raw = self.dir_edit.text().strip()
        if not raw:
            QMessageBox.warning(self, "提示", "请先选择漫画目录")
            return False
        directory = Path(raw).expanduser().resolve()
        if not directory.is_dir():
            QMessageBox.warning(self, "提示", f"目录不存在: {directory}")
            return False

        summary: dict[str, Any] = {}
        summary_path = directory / "summary.json"
        if summary_path.is_file():
            try:
                loaded = json.loads(summary_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    summary = loaded
            except Exception as e:
                QMessageBox.warning(self, "警告", f"summary.json 解析失败，将使用空白元数据: {e}")

        self.directory = directory
        self.pages = get_comic_pages(directory, summary)
        self.name_edit.setText(str(summary.get("comic_name", "")))
        self.author_edit.setText(str(summary.get("author", "")))
        tags = summary.get("tags", [])
        if isinstance(tags, list):
            self.tags_edit.setText(", ".join(str(t) for t in tags))
        else:
            self.tags_edit.setText(str(tags))

        self.bookmarks = []
        raw_bookmarks = summary.get("bookmarks", [])
        if isinstance(raw_bookmarks, list):
            page_set = set(self.pages)
            for b in raw_bookmarks:
                if isinstance(b, dict) and str(b.get("page", "")) in page_set:
                    self.bookmarks.append({
                        "page": str(b.get("page", "")),
                        "name": str(b.get("name", "")),
                    })

        self.cover_combo.clear()
        self.cover_combo.addItem("自动（第一页）", "")
        for name in self.pages:
            self.cover_combo.addItem(name, name)
        cover = str(summary.get("cover", ""))
        idx = self.cover_combo.findData(cover)
        self.cover_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._populate_pages()
        self._refresh_bookmarks()
        self.page_hint.setText(f"共 {len(self.pages)} 页")
        return True

    def _populate_pages(self) -> None:
        self.page_list.clear()
        self._thumb_generation += 1
        generation = self._thumb_generation
        if not self.directory:
            return
        if not self.pages:
            self.preview_label.setPixmap(QPixmap())
            self.preview_label.setText("目录中没有图片")
            self.selected_page_label.setText("当前页: -")
            return
        thumb_size = QSize(140, 140)
        for index, name in enumerate(self.pages):
            short = name if len(name) <= 24 else name[:21] + "…"
            item = QListWidgetItem(f"{index + 1}. {short}")
            item.setData(Qt.ItemDataRole.UserRole, name)
            item.setToolTip(name)
            item.setSizeHint(QSize(180, 180))
            item.setTextAlignment(Qt.AlignmentFlag.AlignHCenter)
            self.page_list.addItem(item)
            task = ThumbnailTask(generation, index, self.directory / name, thumb_size, self._thumb_signals)
            self._thumb_pool.start(task)
        if self.pages:
            self.page_list.setCurrentRow(0)

    def _on_thumbnail_loaded(self, generation: int, index: int, image: QImage) -> None:
        if generation != self._thumb_generation:
            return
        item = self.page_list.item(index)
        if item is None:
            return
        item.setIcon(QIcon(QPixmap.fromImage(image)))

    def _selected_page(self) -> Optional[str]:
        item = self.page_list.currentItem()
        if item is None:
            return None
        return str(item.data(Qt.ItemDataRole.UserRole) or "")

    def _select_page(self, page: str) -> None:
        for i in range(self.page_list.count()):
            item = self.page_list.item(i)
            if str(item.data(Qt.ItemDataRole.UserRole) or "") == page:
                self.page_list.setCurrentRow(i)
                self.page_list.scrollToItem(item)
                return

    def _on_page_changed(self, current: Optional[QListWidgetItem], _previous: Optional[QListWidgetItem]) -> None:
        if current is None or self.directory is None:
            self.selected_page_label.setText("当前页: -")
            self.preview_label.setPixmap(QPixmap())
            self.preview_label.setText("选择图片预览")
            return
        page = str(current.data(Qt.ItemDataRole.UserRole) or "")
        self.selected_page_label.setText(f"当前页: {page}")
        path = self.directory / page
        pixmap = QPixmap(str(path))
        if pixmap.isNull():
            self.preview_label.setPixmap(QPixmap())
            self.preview_label.setText("无法加载图片")
        else:
            scaled = pixmap.scaled(
                self.preview_label.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self.preview_label.setPixmap(scaled)

    def _refresh_bookmarks(self) -> None:
        self.bookmark_list.clear()
        for b in self.bookmarks:
            item = QListWidgetItem(f"{b['name']}  ·  {b['page']}")
            item.setData(Qt.ItemDataRole.UserRole, b["page"])
            self.bookmark_list.addItem(item)

    def add_bookmark_for_selected(self) -> None:
        page = self._selected_page()
        if not page:
            QMessageBox.information(self, "提示", "请先在左侧选择一张图片")
            return
        existing = next((i for i, b in enumerate(self.bookmarks) if b["page"] == page), None)
        default_name = self.bookmarks[existing]["name"] if existing is not None else ""
        title = "重命名书签" if existing is not None else "添加书签"
        name, ok = QInputDialog.getText(self, title, f"页: {page}\n书签名称:", text=default_name)
        if not ok:
            return
        name = name.strip()
        if not name:
            return
        if existing is not None:
            self.bookmarks[existing]["name"] = name
        else:
            self.bookmarks.append({"page": page, "name": name})
        self._refresh_bookmarks()

    def rename_selected_bookmark(self) -> None:
        row = self.bookmark_list.currentRow()
        if row < 0 or row >= len(self.bookmarks):
            return
        name, ok = QInputDialog.getText(self, "重命名书签", "书签名称:", text=self.bookmarks[row]["name"])
        if ok and name.strip():
            self.bookmarks[row]["name"] = name.strip()
            self._refresh_bookmarks()
            self.bookmark_list.setCurrentRow(row)

    def delete_selected_bookmark(self) -> None:
        row = self.bookmark_list.currentRow()
        if 0 <= row < len(self.bookmarks):
            del self.bookmarks[row]
            self._refresh_bookmarks()

    def move_selected_bookmark(self, delta: int) -> None:
        row = self.bookmark_list.currentRow()
        target = row + delta
        if row < 0 or target < 0 or target >= len(self.bookmarks):
            return
        self.bookmarks[row], self.bookmarks[target] = self.bookmarks[target], self.bookmarks[row]
        self._refresh_bookmarks()
        self.bookmark_list.setCurrentRow(target)

    def _on_bookmark_double_clicked(self, item: QListWidgetItem) -> None:
        page = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if page:
            self._select_page(page)

    def rename_pages(self) -> None:
        if not self.directory or not self.pages:
            QMessageBox.information(self, "提示", "请先加载漫画目录")
            return
        reply = QMessageBox.question(
            self, "确认重命名",
            f"将按自然顺序把 {len(self.pages)} 张图片重命名为顺序编号，并同步更新书签中的页面名。是否继续？",
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            new_pages, mapping = rename_comic_pages(self.directory, self.pages)
            for b in self.bookmarks:
                b["page"] = mapping.get(b["page"], b["page"])
            old_cover = self.cover_combo.currentData() or ""
            new_cover = mapping.get(old_cover, old_cover)
            self.pages = new_pages
            # Rebuild cover combo with renamed entries
            current_cover = new_cover if old_cover else ""
            self.cover_combo.clear()
            self.cover_combo.addItem("自动（第一页）", "")
            for name in self.pages:
                self.cover_combo.addItem(name, name)
            idx = self.cover_combo.findData(current_cover)
            self.cover_combo.setCurrentIndex(idx if idx >= 0 else 0)
            self._populate_pages()
            self._refresh_bookmarks()
            self.page_hint.setText(f"共 {len(self.pages)} 页")
            self.save_summary(silent=True)
        except Exception as e:
            QMessageBox.critical(self, "错误", f"重命名失败: {e}")

    def save_summary(self, silent: bool = False) -> bool:
        if not self.directory:
            if not silent:
                QMessageBox.warning(self, "提示", "请先加载漫画目录")
            return False
        tags = [t.strip() for t in re.split(r"[,，]", self.tags_edit.text()) if t.strip()]
        cover = str(self.cover_combo.currentData() or "")
        try:
            write_comic_summary(
                self.directory,
                self.name_edit.text().strip() or self.directory.name,
                self.author_edit.text().strip(),
                tags,
                self.bookmarks,
                self.pages,
                cover,
            )
            if not silent:
                QMessageBox.information(self, "成功", "summary.json 已保存")
            return True
        except Exception as e:
            QMessageBox.critical(self, "错误", f"保存失败: {e}")
            return False

    def upload(self) -> None:
        if not self.directory:
            QMessageBox.warning(self, "提示", "请先加载漫画目录")
            return
        if not self.pages:
            QMessageBox.warning(self, "提示", "目录中没有图片")
            return
        if not self.save_summary(silent=True):
            return
        args = [
            "comic", str(self.directory),
            "--preset", str(self.preset_spin.value()),
            "--name", self.name_edit.text().strip() or self.directory.name,
            "--author", self.author_edit.text().strip(),
        ]
        self.uploadRequested.emit(str(self.directory), args, self.upload_btn)


class VideoTab(QWidget):
    uploadRequested = pyqtSignal(str, list, QPushButton)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.project_dir: Optional[Path] = None
        self._worker: Optional[FunctionWorker] = None
        self._worker_on_done: Optional[Callable[[Any], None]] = None
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)

        proj_row = QHBoxLayout()
        proj_row.addWidget(QLabel("项目目录:"))
        self.project_edit = QLineEdit()
        self.project_edit.setPlaceholderText("包含 video.* / summary.json / cover.jpg 的目录")
        proj_row.addWidget(self.project_edit, 1)
        browse_proj = QPushButton("选择目录")
        browse_proj.clicked.connect(self._browse_project)
        load_proj = QPushButton("加载 / 刷新")
        load_proj.clicked.connect(self.load_project)
        proj_row.addWidget(browse_proj)
        proj_row.addWidget(load_proj)
        root.addLayout(proj_row)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        root.addWidget(splitter, 1)

        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)

        build_group = QGroupBox("新建视频项目（类似 update-video.py -a）")
        build_layout = QFormLayout(build_group)
        src_row = QHBoxLayout()
        self.source_edit = QLineEdit()
        self.source_edit.setPlaceholderText("源视频文件或包含视频的源目录")
        src_btn = QPushButton("浏览...")
        src_btn.clicked.connect(self._browse_source)
        src_row.addWidget(self.source_edit, 1)
        src_row.addWidget(src_btn)
        build_layout.addRow("视频来源:", src_row)

        out_row = QHBoxLayout()
        self.output_root_edit = QLineEdit(str(Path.home() / "AbyssUploads"))
        out_btn = QPushButton("浏览...")
        out_btn.clicked.connect(self._browse_output_root)
        out_row.addWidget(self.output_root_edit, 1)
        out_row.addWidget(out_btn)
        build_layout.addRow("输出根目录:", out_row)

        options_row = QHBoxLayout()
        self.thumb_check = QCheckBox("生成缩略图")
        self.thumb_check.setChecked(True)
        self.thumb_count_spin = QSpinBox()
        self.thumb_count_spin.setRange(1, 30)
        self.thumb_count_spin.setValue(10)
        self.thumb_count_spin.setPrefix("数量 ")
        self.subtitle_check = QCheckBox("复制同名字幕")
        self.subtitle_check.setChecked(True)
        self.cover_percent_spin = QDoubleSpinBox()
        self.cover_percent_spin.setRange(0.0, 1.0)
        self.cover_percent_spin.setSingleStep(0.05)
        self.cover_percent_spin.setDecimals(2)
        self.cover_percent_spin.setValue(0.5)
        self.cover_percent_spin.setPrefix("封面时间比例 ")
        options_row.addWidget(self.thumb_check)
        options_row.addWidget(self.thumb_count_spin)
        options_row.addWidget(self.subtitle_check)
        options_row.addWidget(self.cover_percent_spin)
        options_row.addStretch(1)
        build_layout.addRow("选项:", options_row)

        self.build_btn = QPushButton("生成项目")
        self.build_btn.clicked.connect(self.build_project)
        build_layout.addRow("", self.build_btn)
        left_layout.addWidget(build_group)

        meta_group = QGroupBox("视频元数据")
        form = QFormLayout(meta_group)
        self.name_edit = QLineEdit()
        self.author_combo = make_editable_combo("选择或输入作者")
        self.group_combo = make_editable_combo("选择或输入分组")
        self.klass_combo = make_editable_combo("选择或输入分类，例如 Animation / SAO")
        form.addRow("名称:", self.name_edit)
        form.addRow("作者:", self.author_combo)
        form.addRow("分组:", self.group_combo)
        form.addRow("视频分类 (klass):", self.klass_combo)
        self.refresh_options_btn = QPushButton("从服务器刷新作者/分组/分类")
        self.refresh_options_btn.clicked.connect(lambda: self.refresh_remote_options(silent=False))
        form.addRow("", self.refresh_options_btn)
        left_layout.addWidget(meta_group)

        info_row = QHBoxLayout()
        self.video_info_label = QLabel("未加载项目")
        info_row.addWidget(self.video_info_label, 1)
        left_layout.addLayout(info_row)

        action_row = QHBoxLayout()
        self.update_cover_btn = QPushButton("更新封面")
        self.update_cover_btn.clicked.connect(self.update_cover)
        self.save_btn = QPushButton("保存元数据")
        self.save_btn.clicked.connect(self.save_metadata)
        self.upload_btn = QPushButton("上传当前视频")
        self.upload_btn.clicked.connect(self.upload)
        action_row.addWidget(self.update_cover_btn)
        action_row.addWidget(self.save_btn)
        action_row.addWidget(self.upload_btn)
        left_layout.addLayout(action_row)
        left_layout.addStretch(1)
        splitter.addWidget(left)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        cover_title = QLabel("封面预览")
        right_layout.addWidget(cover_title)
        self.cover_preview = QLabel("未生成封面")
        self.cover_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.cover_preview.setMinimumSize(360, 280)
        self.cover_preview.setStyleSheet("background:#1e1e1e; color:#aaaaaa; border:1px solid #444;")
        self.cover_preview.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        right_layout.addWidget(self.cover_preview, 1)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([650, 420])

    def _browse_project(self) -> None:
        start = self.project_edit.text().strip() or str(Path.home())
        d = QFileDialog.getExistingDirectory(self, "选择视频项目目录", start)
        if d:
            self.project_edit.setText(d)
            self.load_project()

    def _browse_source(self) -> None:
        d, _ = QFileDialog.getOpenFileName(
            self, "选择源视频文件", str(Path.home()),
            "Video Files (*.mp4 *.mkv *.webm *.mov *.ogg *.ts *.m2ts);;All Files (*)",
        )
        if d:
            self.source_edit.setText(d)
            return
        d = QFileDialog.getExistingDirectory(self, "选择包含视频的源目录", str(Path.home()))
        if d:
            self.source_edit.setText(d)

    def _browse_output_root(self) -> None:
        start = self.output_root_edit.text().strip() or str(Path.home())
        d = QFileDialog.getExistingDirectory(self, "选择输出根目录", start)
        if d:
            self.output_root_edit.setText(d)

    def load_project(self) -> bool:
        raw = self.project_edit.text().strip()
        if not raw:
            QMessageBox.warning(self, "提示", "请先选择项目目录")
            return False
        directory = Path(raw).expanduser().resolve()
        if not directory.is_dir():
            QMessageBox.warning(self, "提示", f"目录不存在: {directory}")
            return False

        summary: dict[str, Any] = {}
        summary_path = directory / "summary.json"
        if summary_path.is_file():
            try:
                loaded = json.loads(summary_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    summary = loaded
            except Exception as e:
                QMessageBox.warning(self, "警告", f"summary.json 解析失败: {e}")

        video = find_video_in_dir(directory)
        self.project_dir = directory
        self.name_edit.setText(str(summary.get("name") or (video.stem if video else directory.name)))
        self.author_combo.setCurrentText(str(summary.get("author", "")))
        self.group_combo.setCurrentText(str(summary.get("group", "")))
        duration_ms = int(summary.get("duration", 0) or 0)
        duration_text = f"{duration_ms / 1000:.2f}s" if duration_ms else "未知"
        if video and not duration_ms:
            duration_ms = get_video_duration_ms(video)
            duration_text = f"{duration_ms / 1000:.2f}s" if duration_ms else "未知"
        gallery_count = len(scan_images(directory / "gallery")) if (directory / "gallery").is_dir() else 0
        self.video_info_label.setText(
            f"视频: {video.name if video else '(未找到)'} | 时长: {duration_text} | 缩略图: {gallery_count}"
        )
        self._refresh_cover_preview()
        return True

    def _refresh_cover_preview(self) -> None:
        cover = (self.project_dir / "cover.jpg") if self.project_dir else None
        if cover and cover.is_file():
            pixmap = QPixmap(str(cover))
            if not pixmap.isNull():
                self.cover_preview.setPixmap(pixmap.scaled(
                    self.cover_preview.size(),
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                ))
                return
        self.cover_preview.setPixmap(QPixmap())
        self.cover_preview.setText("未生成封面")

    def _set_busy(self, busy: bool) -> None:
        self.build_btn.setEnabled(not busy)
        self.update_cover_btn.setEnabled(not busy)
        self.save_btn.setEnabled(not busy)
        self.upload_btn.setEnabled(not busy)
        self.refresh_options_btn.setEnabled(not busy)

    def _run_worker(self, fn: Callable[[Callable[[str], None]], Any],
                   on_done: Callable[[Any], None], error_popup: bool = True) -> None:
        self._set_busy(True)
        self._worker_on_done = on_done
        self._worker_error_popup = error_popup
        worker = FunctionWorker(fn, self)
        self._worker = worker
        worker.log.connect(self._on_worker_log)
        worker.finishedWithResult.connect(self._on_worker_result)
        worker.failed.connect(self._on_worker_failed)
        worker.finished.connect(self._on_worker_thread_finished)
        worker.start()

    def _on_worker_log(self, msg: str) -> None:
        win = self.window()
        if hasattr(win, "append_log"):
            win.append_log(msg)

    def _on_worker_result(self, result: Any) -> None:
        self._set_busy(False)
        callback = self._worker_on_done
        self._worker_on_done = None
        if callback is not None:
            callback(result)

    def _on_worker_failed(self, err: str) -> None:
        self._set_busy(False)
        self._worker_on_done = None
        if getattr(self, "_worker_error_popup", True):
            QMessageBox.critical(self, "错误", err)
        else:
            win = self.window()
            if hasattr(win, "append_log"):
                win.append_log(f"服务器选项刷新失败: {err}")

    def _on_worker_thread_finished(self) -> None:
        self._worker = None

    def refresh_remote_options(self, silent: bool = False) -> None:
        win = self.window()
        if not hasattr(win, "url_edit"):
            return
        url = win.url_edit.text().strip()
        user = win.user_edit.text().strip()
        key_file = win.key_edit.text().strip()
        if not url or not user or not key_file or not Path(key_file).expanduser().is_file():
            if not silent:
                QMessageBox.warning(self, "提示", "请先填写 Abyss URL、用户名和存在的私钥文件")
            return
        if self._worker is not None:
            return

        def work(log: Callable[[str], None]) -> dict[str, list[str]]:
            log("正在从服务器读取视频分类/作者/分组...")
            return fetch_remote_video_options(url, user, str(Path(key_file).expanduser()), log)

        def done(result: dict[str, list[str]]) -> None:
            if hasattr(win, "apply_video_options"):
                win.apply_video_options(result)
            else:
                populate_combo(self.author_combo, result.get("authors", []))
                populate_combo(self.group_combo, result.get("groups", []))
                populate_combo(self.klass_combo, result.get("klasses", []))
            msg = (
                f"服务器选项已刷新: 分类 {len(result.get('klasses', []))} 个, "
                f"作者 {len(result.get('authors', []))} 个, 分组 {len(result.get('groups', []))} 个"
            )
            if hasattr(win, "append_log"):
                win.append_log(msg)
            if hasattr(win, "statusBar"):
                win.statusBar().showMessage(msg)

        self._run_worker(work, done, error_popup=not silent)

    def build_project(self) -> None:
        source_raw = self.source_edit.text().strip()
        root_raw = self.output_root_edit.text().strip()
        if not source_raw:
            QMessageBox.warning(self, "提示", "请选择源视频文件或源目录")
            return
        if not root_raw:
            QMessageBox.warning(self, "提示", "请选择输出根目录")
            return
        source = Path(source_raw).expanduser()
        output_root = Path(root_raw).expanduser()
        name = self.name_edit.text().strip()
        author = self.author_combo.currentText().strip()
        group = self.group_combo.currentText().strip()
        make_thumbs = self.thumb_check.isChecked()
        thumb_count = self.thumb_count_spin.value()
        copy_subtitle = self.subtitle_check.isChecked()
        cover_percent = self.cover_percent_spin.value()

        def work(log: Callable[[str], None]) -> Path:
            return prepare_video_project(
                source, output_root, name, author, group,
                make_thumbnails=make_thumbs,
                thumbnail_count=thumb_count,
                cover_percent=cover_percent,
                copy_subtitle=copy_subtitle,
                log=log,
            )

        def done(project_dir: Path) -> None:
            self.project_edit.setText(str(project_dir))
            self.load_project()
            QMessageBox.information(self, "成功", f"项目已生成:\n{project_dir}")

        self._run_worker(work, done)

    def save_metadata(self, silent: bool = False) -> bool:
        if not self.project_dir:
            if not silent:
                QMessageBox.warning(self, "提示", "请先加载或生成视频项目")
            return False
        try:
            summary = update_video_summary(
                self.project_dir,
                name=self.name_edit.text().strip(),
                author=self.author_combo.currentText().strip(),
                group=self.group_combo.currentText().strip(),
            )
            duration_ms = int(summary.get("duration", 0))
            video = find_video_in_dir(self.project_dir)
            gallery_count = len(scan_images(self.project_dir / "gallery")) if (self.project_dir / "gallery").is_dir() else 0
            self.video_info_label.setText(
                f"视频: {video.name if video else '(未找到)'} | "
                f"时长: {duration_ms / 1000:.2f}s | 缩略图: {gallery_count}"
            )
            if not silent:
                QMessageBox.information(self, "成功", "summary.json 已保存")
            return True
        except Exception as e:
            QMessageBox.critical(self, "错误", f"保存失败: {e}")
            return False

    def update_cover(self) -> None:
        if not self.project_dir:
            QMessageBox.warning(self, "提示", "请先加载或生成视频项目")
            return
        video = find_video_in_dir(self.project_dir)
        if not video:
            QMessageBox.warning(self, "提示", "项目目录中未找到视频文件")
            return
        percent = self.cover_percent_spin.value()
        project_dir = self.project_dir

        def work(log: Callable[[str], None]) -> bool:
            create_cover(video, project_dir / "cover.jpg", percent, log=log)
            return True

        def done(_: Any) -> None:
            self._refresh_cover_preview()
            QMessageBox.information(self, "成功", "封面已更新")

        self._run_worker(work, done)

    def upload(self) -> None:
        if not self.project_dir:
            QMessageBox.warning(self, "提示", "请先加载或生成视频项目")
            return
        klass = self.klass_combo.currentText().strip()
        if not klass:
            QMessageBox.warning(self, "提示", "请填写视频分类 (klass)")
            return
        if not (self.project_dir / "cover.jpg").is_file():
            QMessageBox.warning(self, "提示", "缺少 cover.jpg，请先生成/更新封面")
            return
        if not self.save_metadata(silent=True):
            return
        args = [
            "video", str(self.project_dir),
            "--klass", klass,
            "--name", self.name_edit.text().strip(),
            "--author", self.author_combo.currentText().strip(),
            "--group", self.group_combo.currentText().strip(),
        ]
        self.uploadRequested.emit(str(self.project_dir), args, self.upload_btn)


class BatchVideoTab(QWidget):
    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._worker: Optional[BatchWorker] = None
        self._cancel_event = threading.Event()
        self._edit_buttons: list[QPushButton] = []
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        hint = QLabel(
            "批处理：拖入一个包含多个视频的目录（或直接输入目录路径，多个用 ; 分隔），会自动展开目录内的所有视频文件。"
            "每个视频会在输出根目录下生成独立项目，并统一写入下方 Group 参数后依次上传。"
        )
        hint.setWordWrap(True)
        root.addWidget(hint)

        add_row = QHBoxLayout()
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("输入包含视频的目录路径或视频文件路径，多个用 ; 分隔")
        self.path_edit.returnPressed.connect(self._add_from_input)
        add_btn = QPushButton("添加")
        add_btn.clicked.connect(self._add_from_input)
        browse_btn = QPushButton("选择目录...")
        browse_btn.clicked.connect(self._browse_directory)
        remove_btn = QPushButton("移除选中")
        remove_btn.clicked.connect(self.remove_selected)
        clear_btn = QPushButton("清空")
        clear_btn.clicked.connect(self.clear_items)
        self._edit_buttons = [add_btn, browse_btn, remove_btn, clear_btn]
        add_row.addWidget(self.path_edit, 1)
        for btn in self._edit_buttons:
            add_row.addWidget(btn)
        root.addLayout(add_row)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["视频文件", "状态", "结果/详情"])
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        root.addWidget(self.table, 1)

        self.count_label = QLabel("共 0 个视频目录")
        root.addWidget(self.count_label)

        params_group = QGroupBox("批处理参数（所有视频共用）")
        form = QFormLayout(params_group)
        self.group_combo = make_editable_combo("统一写入的 Group")
        self.author_combo = make_editable_combo("选择或输入作者")
        self.klass_combo = make_editable_combo("选择或输入分类，例如 Animation / SAO")
        form.addRow("Group:", self.group_combo)
        form.addRow("作者:", self.author_combo)
        form.addRow("视频分类 (klass):", self.klass_combo)

        out_row = QHBoxLayout()
        self.output_root_edit = QLineEdit(str(Path.home() / "AbyssUploads"))
        self.output_root_edit.setPlaceholderText("未整理源目录生成的新项目输出位置")
        out_btn = QPushButton("浏览...")
        out_btn.clicked.connect(self._browse_output_root)
        out_row.addWidget(self.output_root_edit, 1)
        out_row.addWidget(out_btn)
        form.addRow("输出根目录:", out_row)

        opts_row = QHBoxLayout()
        self.thumb_check = QCheckBox("为缺失缩略图的视频生成缩略图")
        self.thumb_check.setChecked(True)
        self.subtitle_check = QCheckBox("复制同名字幕")
        self.subtitle_check.setChecked(True)
        refresh_btn = QPushButton("从服务器刷新选项")
        refresh_btn.clicked.connect(self._refresh_options)
        opts_row.addWidget(self.thumb_check)
        opts_row.addWidget(self.subtitle_check)
        opts_row.addStretch(1)
        opts_row.addWidget(refresh_btn)
        form.addRow("选项:", opts_row)
        root.addWidget(params_group)

        bottom_row = QHBoxLayout()
        self.start_btn = QPushButton("开始批处理上传")
        self.start_btn.clicked.connect(self.start_batch)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel_batch)
        self.skip_completed_check = QCheckBox("跳过已完成项")
        self.skip_completed_check.setChecked(True)
        self.progress_label = QLabel("")
        bottom_row.addWidget(self.start_btn)
        bottom_row.addWidget(self.cancel_btn)
        bottom_row.addWidget(self.skip_completed_check)
        bottom_row.addWidget(self.progress_label, 1)
        root.addLayout(bottom_row)
        self._active_row_map: list[int] = []

    def _describe_item(self, path: Path) -> str:
        try:
            size_mb = path.stat().st_size / (1024 * 1024)
            return f"源视频文件 · {size_mb:.1f} MiB"
        except OSError:
            return "源视频文件"

    def add_paths(self, paths: list[Path], switch_tab: bool = False) -> int:
        expanded = expand_video_batch_paths(paths)
        existing = {
            self.table.item(row, 0).text()
            for row in range(self.table.rowCount())
            if self.table.item(row, 0) is not None
        }
        added = 0
        for path in expanded:
            key = str(path)
            if key in existing:
                continue
            existing.add(key)
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.table.setItem(row, 0, QTableWidgetItem(key))
            self.table.setItem(row, 1, QTableWidgetItem("待处理"))
            self.table.setItem(row, 2, QTableWidgetItem(self._describe_item(path)))
            added += 1
        self._update_count()
        if added and switch_tab:
            win = self.window()
            if hasattr(win, "tabs"):
                win.tabs.setCurrentWidget(self)
            if hasattr(win, "statusBar"):
                win.statusBar().showMessage(f"已添加 {added} 个视频目录到批处理列表")
        return added

    def _add_from_input(self) -> None:
        text = self.path_edit.text().strip()
        if not text:
            return
        raw_parts = [p.strip().strip('"') for p in re.split(r"[;\n]+", text) if p.strip()]
        paths = [Path(p) for p in raw_parts]
        added = self.add_paths(paths, switch_tab=False)
        if added:
            self.path_edit.clear()
        elif raw_parts:
            QMessageBox.information(self, "提示", "未找到有效的视频目录或视频文件")

    def _browse_directory(self) -> None:
        start = self.path_edit.text().strip() or str(Path.home())
        d = QFileDialog.getExistingDirectory(self, "选择视频目录", start)
        if d:
            self.add_paths([Path(d)], switch_tab=False)

    def _browse_output_root(self) -> None:
        start = self.output_root_edit.text().strip() or str(Path.home())
        d = QFileDialog.getExistingDirectory(self, "选择输出根目录", start)
        if d:
            self.output_root_edit.setText(d)

    def remove_selected(self) -> None:
        if self._worker is not None:
            return
        rows = sorted({idx.row() for idx in self.table.selectedIndexes()}, reverse=True)
        for row in rows:
            self.table.removeRow(row)
        self._update_count()

    def clear_items(self) -> None:
        if self._worker is not None:
            return
        self.table.setRowCount(0)
        self._update_count()

    def _update_count(self) -> None:
        self.count_label.setText(f"共 {self.table.rowCount()} 个视频")

    def apply_options(self, result: dict[str, list[str]]) -> None:
        populate_combo(self.author_combo, result.get("authors", []))
        populate_combo(self.group_combo, result.get("groups", []))
        populate_combo(self.klass_combo, result.get("klasses", []))

    def _refresh_options(self) -> None:
        win = self.window()
        if hasattr(win, "video_tab"):
            win.video_tab.refresh_remote_options(silent=False)

    def _set_row_status(self, index: int, status: str, detail: str) -> None:
        row = self._active_row_map[index] if 0 <= index < len(self._active_row_map) else index
        if not (0 <= row < self.table.rowCount()):
            return
        self.table.setItem(row, 1, QTableWidgetItem(status))
        self.table.setItem(row, 2, QTableWidgetItem(detail))

    def _set_running(self, running: bool) -> None:
        self.start_btn.setEnabled(not running)
        self.cancel_btn.setEnabled(running)
        self.skip_completed_check.setEnabled(not running)
        for btn in self._edit_buttons:
            btn.setEnabled(not running)
        self.path_edit.setEnabled(not running)
        self.group_combo.setEnabled(not running)
        self.author_combo.setEnabled(not running)
        self.klass_combo.setEnabled(not running)
        self.output_root_edit.setEnabled(not running)
        self.thumb_check.setEnabled(not running)
        self.subtitle_check.setEnabled(not running)

    def start_batch(self) -> None:
        if self._worker is not None:
            return
        skip_completed = self.skip_completed_check.isChecked()
        items: list[Path] = []
        row_map: list[int] = []
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            status_item = self.table.item(row, 1)
            status_text = status_item.text().strip() if status_item is not None else ""
            if skip_completed and status_text == "完成":
                continue
            if item is not None and item.text().strip():
                items.append(Path(item.text().strip()))
                row_map.append(row)
        if not items:
            QMessageBox.warning(self, "提示", "没有待处理的视频（请先添加视频，或取消勾选“跳过已完成项”）")
            return
        group = self.group_combo.currentText().strip()
        if not group:
            QMessageBox.warning(self, "提示", "请填写 Group")
            return
        klass = self.klass_combo.currentText().strip()
        if not klass:
            QMessageBox.warning(self, "提示", "请填写视频分类 (klass)")
            return
        author = self.author_combo.currentText().strip() or "Anonymous"
        output_root = self.output_root_edit.text().strip() or str(Path.home() / "AbyssUploads")

        win = self.window()
        url = win.url_edit.text().strip() if hasattr(win, "url_edit") else ""
        user = win.user_edit.text().strip() if hasattr(win, "user_edit") else ""
        key_file = win.key_edit.text().strip() if hasattr(win, "key_edit") else ""
        permission = win.permission_combo.currentText().strip() if hasattr(win, "permission_combo") else ""
        workers = win.workers_spin.value() if hasattr(win, "workers_spin") else 4
        if not url or not user:
            QMessageBox.warning(self, "提示", "请填写 Abyss 的 URL 和用户")
            return
        key_path = Path(key_file).expanduser() if key_file else None
        if key_path is None or not key_path.is_file():
            QMessageBox.warning(self, "提示", "请选择存在的私钥文件")
            return

        for row in row_map:
            self.table.setItem(row, 1, QTableWidgetItem("等待"))
            self.table.setItem(row, 2, QTableWidgetItem(""))

        self._active_row_map = row_map
        fields = {
            "group": group,
            "author": author,
            "klass": klass,
            "output_root": output_root,
            "make_thumbnails": self.thumb_check.isChecked(),
            "copy_subtitle": self.subtitle_check.isChecked(),
        }
        conn = {
            "python": sys.executable or "/usr/bin/python3",
            "script": UPLOAD_SCRIPT,
            "url": url,
            "user": user,
            "key_file": str(key_path),
            "permission": permission,
            "workers": workers,
        }
        self._cancel_event = threading.Event()
        worker = BatchWorker(items, fields, conn, self._cancel_event, self)
        self._worker = worker
        worker.log.connect(self._on_worker_log)
        worker.itemStatus.connect(self._set_row_status)
        worker.finishedBatch.connect(self._on_batch_finished)
        worker.finished.connect(self._on_batch_thread_finished)
        self._set_running(True)
        self.progress_label.setText(f"批处理开始，共 {len(items)} 个视频...")
        if hasattr(win, "append_log"):
            win.append_log(f"\n[批处理] 开始：{len(items)} 个视频，Group={group}，Klass={klass}")
        if hasattr(win, "statusBar"):
            win.statusBar().showMessage("批处理上传中...")
        worker.start()

    def _on_worker_log(self, message: str) -> None:
        win = self.window()
        if hasattr(win, "append_log"):
            win.append_log(message)

    def _cancel_batch(self) -> None:
        if self._worker is not None:
            self._cancel_event.set()
            self.cancel_btn.setEnabled(False)
            self.progress_label.setText("正在取消...")

    def _on_batch_finished(self, success: int, skipped: int, failed: int, cancelled: bool) -> None:
        self._set_running(False)
        if cancelled:
            text = f"已取消：成功 {success}，跳过 {skipped}，失败 {failed}"
        else:
            text = f"批处理完成：成功 {success}，跳过 {skipped}，失败 {failed}"
        self.progress_label.setText(text)
        win = self.window()
        if hasattr(win, "append_log"):
            win.append_log(f"\n[批处理] {text}")
        if hasattr(win, "statusBar"):
            win.statusBar().showMessage(text)
        if failed == 0 and not cancelled:
            QMessageBox.information(self, "完成", text)
        else:
            QMessageBox.warning(self, "结束", text)
        QTimer.singleShot(150, lambda: self.window().video_tab.refresh_remote_options(silent=True)
                          if hasattr(self.window(), "video_tab") else None)

    def _on_batch_thread_finished(self) -> None:
        self._worker = None


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.settings = QSettings("Abyss", "AbyssMediaManager")
        self.upload_process: Optional[QProcess] = None
        self._active_upload_button: Optional[QPushButton] = None
        self._last_upload_skipped: bool = False
        self.setWindowTitle("Abyss Media Manager")
        self.resize(1180, 820)
        self._build_ui()
        self._load_settings()
        QTimer.singleShot(250, lambda: self.video_tab.refresh_remote_options(silent=True))

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)

        conn_group = QGroupBox("Abyss 连接与上传设置")
        conn_layout = QFormLayout(conn_group)

        row1 = QHBoxLayout()
        row1.addWidget(QLabel("URL:"))
        self.url_edit = QLineEdit("abyss://[::1]:80")
        self.url_edit.setPlaceholderText("abyss://host:80 或 http(s)://host:port")
        row1.addWidget(self.url_edit, 2)
        row1.addWidget(QLabel("用户:"))
        self.user_edit = QLineEdit("root")
        self.user_edit.setMaximumWidth(160)
        row1.addWidget(self.user_edit)
        row1.addWidget(QLabel("私钥文件:"))
        self.key_edit = QLineEdit()
        default_key = Path.home() / "security" / "abyss_root.key"
        if default_key.exists():
            self.key_edit.setText(str(default_key))
        row1.addWidget(self.key_edit, 2)
        key_btn = QPushButton("浏览...")
        key_btn.clicked.connect(self._browse_key)
        row1.addWidget(key_btn)
        conn_layout.addRow("连接:", row1)

        row2 = QHBoxLayout()
        row2.addWidget(QLabel("权限:"))
        self.permission_combo = QComboBox()
        self.permission_combo.setEditable(True)
        self.permission_combo.addItems(["rw,r-,r-", "rw,--,--", "rw,--,r-"])
        self.permission_combo.setCurrentText("rw,r-,r-")
        row2.addWidget(self.permission_combo)
        row2.addWidget(QLabel("并发分片:"))
        self.workers_spin = QSpinBox()
        self.workers_spin.setRange(1, 16)
        self.workers_spin.setValue(4)
        row2.addWidget(self.workers_spin)
        row2.addStretch(1)
        conn_layout.addRow("上传:", row2)
        root.addWidget(conn_group)

        self.tabs = QTabWidget()
        self.video_tab = VideoTab()
        self.comic_tab = ComicTab()
        self.batch_tab = BatchVideoTab()
        self.tabs.addTab(self.video_tab, "视频 (Video)")
        self.tabs.addTab(self.comic_tab, "漫画 / 图集 (Comic)")
        self.tabs.addTab(self.batch_tab, "视频批处理 (Batch)")
        root.addWidget(self.tabs, 1)

        log_group = QGroupBox("日志")
        log_layout = QVBoxLayout(log_group)
        self.log_edit = QPlainTextEdit()
        self.log_edit.setReadOnly(True)
        self.log_edit.setMaximumBlockCount(1000)
        self.log_edit.setMinimumHeight(110)
        self.log_edit.setMaximumHeight(180)
        log_layout.addWidget(self.log_edit)
        root.addWidget(log_group, 0)

        self.video_tab.uploadRequested.connect(self.start_upload)
        self.comic_tab.uploadRequested.connect(self.start_upload)
        for widget in self.findChildren(QWidget):
            widget.setAcceptDrops(False)
        self.setAcceptDrops(True)
        self.statusBar().showMessage("就绪（支持拖入视频文件/目录或图集目录）")

    def apply_video_options(self, result: dict[str, list[str]]) -> None:
        populate_combo(self.video_tab.author_combo, result.get("authors", []))
        populate_combo(self.video_tab.group_combo, result.get("groups", []))
        populate_combo(self.video_tab.klass_combo, result.get("klasses", []))
        if hasattr(self, "batch_tab"):
            self.batch_tab.apply_options(result)

    def _browse_key(self) -> None:
        start = self.key_edit.text().strip() or str(Path.home() / "security")
        path, _ = QFileDialog.getOpenFileName(self, "选择私钥文件", start, "Key Files (*);;All Files (*)")
        if path:
            self.key_edit.setText(path)

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls() and any(url.isLocalFile() for url in event.mimeData().urls()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        if event.mimeData().hasUrls() and any(url.isLocalFile() for url in event.mimeData().urls()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        paths = [Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()]
        if self.handle_dropped_paths(paths):
            event.acceptProposedAction()
        else:
            event.ignore()

    def handle_dropped_paths(self, paths: list[Path]) -> bool:
        if not paths:
            return False
        if self.tabs.currentWidget() is self.batch_tab:
            added = self.batch_tab.add_paths(paths)
            if added:
                self.statusBar().showMessage(f"已添加 {added} 个视频到批处理列表")
                return True
        if len(paths) > 1:
            expanded = expand_video_batch_paths(paths)
            if expanded:
                added = self.batch_tab.add_paths(paths, switch_tab=True)
                if added:
                    return True
        if len(paths) == 1:
            try:
                p = paths[0].expanduser().resolve()
            except Exception:
                p = None
            if p is not None and p.is_dir():
                direct_videos = [
                    f for f in p.iterdir()
                    if f.is_file() and f.suffix.lower() in VIDEO_EXTENSIONS
                ]
                if len(direct_videos) > 1:
                    added = self.batch_tab.add_paths([p], switch_tab=True)
                    if added:
                        return True
        for path in paths:
            if self.handle_dropped_path(path):
                return True
        self.statusBar().showMessage("无法识别的拖入内容（支持视频文件/目录或图片目录）")
        return False

    def handle_dropped_path(self, path: Path) -> bool:
        try:
            path = path.expanduser().resolve()
        except Exception:
            return False
        if not path.exists():
            return False
        if path.is_file():
            if path.suffix.lower() in VIDEO_EXTENSIONS:
                self._load_video_source(path)
                return True
            return False
        if not path.is_dir():
            return False

        video = find_video_in_dir(path)
        images = scan_images(path)
        is_video_project = video is not None and (
            (path / "summary.json").is_file()
            or (path / "cover.jpg").is_file()
            or (path / "gallery").is_dir()
        )
        if is_video_project:
            self._load_video_project(path)
            return True
        if video is not None:
            self._load_video_source(path)
            return True
        if images:
            return self._load_comic_directory(path)
        return False

    def _load_video_source(self, path: Path) -> None:
        if not self.video_tab.output_root_edit.text().strip():
            self.video_tab.output_root_edit.setText(str(Path.home() / "AbyssUploads"))
        self.video_tab.source_edit.setText(str(path))
        if path.is_file():
            default_name = path.stem
        else:
            default_name = path.name
        self.video_tab.name_edit.setText(default_name)
        if not self.video_tab.author_combo.currentText().strip():
            self.video_tab.author_combo.setCurrentText("Anonymous")
        # Dropping a new source starts a new project; clear any previously loaded project selection.
        self.video_tab.project_dir = None
        self.video_tab.project_edit.clear()
        self.video_tab.video_info_label.setText("未生成项目，点击“生成项目”")
        self.video_tab.cover_preview.setPixmap(QPixmap())
        self.video_tab.cover_preview.setText("未生成封面")
        self.tabs.setCurrentWidget(self.video_tab)
        self.statusBar().showMessage(f"已拖入视频源: {path.name}")

    def _load_video_project(self, path: Path) -> None:
        self.video_tab.project_edit.setText(str(path))
        self.video_tab.load_project()
        if not self.video_tab.author_combo.currentText().strip():
            self.video_tab.author_combo.setCurrentText("Anonymous")
        if not self.video_tab.klass_combo.currentText().strip():
            # Infer class when the dropped path follows Videos/<klass>/<id> layout.
            if path.parent.parent.name.lower() == "videos":
                self.video_tab.klass_combo.setCurrentText(path.parent.name)
        self.tabs.setCurrentWidget(self.video_tab)
        self.statusBar().showMessage(f"已拖入视频项目: {path.name}")

    def _load_comic_directory(self, path: Path) -> bool:
        self.comic_tab.dir_edit.setText(str(path))
        if not self.comic_tab.load_directory():
            return False
        if not self.comic_tab.name_edit.text().strip():
            self.comic_tab.name_edit.setText(path.name)
        if not self.comic_tab.author_edit.text().strip():
            self.comic_tab.author_edit.setText("Anonymous")
        self.tabs.setCurrentWidget(self.comic_tab)
        self.statusBar().showMessage(f"已拖入图集目录: {path.name}（{len(self.comic_tab.pages)} 页）")
        return True

    def _load_settings(self) -> None:
        s = self.settings
        self.url_edit.setText(str(s.value("conn/url", self.url_edit.text())))
        self.user_edit.setText(str(s.value("conn/user", self.user_edit.text())))
        self.key_edit.setText(str(s.value("conn/key_file", self.key_edit.text())))
        self.permission_combo.setCurrentText(str(s.value("conn/permission", self.permission_combo.currentText())))
        self.workers_spin.setValue(int(s.value("conn/workers", 4)))
        self.video_tab.output_root_edit.setText(str(s.value("video/output_root", self.video_tab.output_root_edit.text())))
        self.video_tab.klass_combo.setCurrentText(str(s.value("video/klass", "")))
        self.comic_tab.preset_spin.setValue(int(s.value("comic/preset", 1)))
        self.batch_tab.group_combo.setCurrentText(str(s.value("batch/group", self.batch_tab.group_combo.currentText())))
        self.batch_tab.author_combo.setCurrentText(str(s.value("batch/author", "Anonymous")))
        self.batch_tab.klass_combo.setCurrentText(str(s.value("batch/klass", "")))
        self.batch_tab.output_root_edit.setText(str(s.value("batch/output_root", self.batch_tab.output_root_edit.text())))
        self.batch_tab.thumb_check.setChecked(s.value("batch/make_thumbnails", True, type=bool))
        self.batch_tab.subtitle_check.setChecked(s.value("batch/copy_subtitle", True, type=bool))
        geometry = s.value("window/geometry")
        if geometry is not None:
            self.restoreGeometry(geometry)

    def _save_settings(self) -> None:
        s = self.settings
        s.setValue("conn/url", self.url_edit.text().strip())
        s.setValue("conn/user", self.user_edit.text().strip())
        s.setValue("conn/key_file", self.key_edit.text().strip())
        s.setValue("conn/permission", self.permission_combo.currentText().strip())
        s.setValue("conn/workers", self.workers_spin.value())
        s.setValue("video/output_root", self.video_tab.output_root_edit.text().strip())
        s.setValue("video/klass", self.video_tab.klass_combo.currentText().strip())
        s.setValue("comic/preset", self.comic_tab.preset_spin.value())
        s.setValue("batch/group", self.batch_tab.group_combo.currentText().strip())
        s.setValue("batch/author", self.batch_tab.author_combo.currentText().strip())
        s.setValue("batch/klass", self.batch_tab.klass_combo.currentText().strip())
        s.setValue("batch/output_root", self.batch_tab.output_root_edit.text().strip())
        s.setValue("batch/make_thumbnails", self.batch_tab.thumb_check.isChecked())
        s.setValue("batch/copy_subtitle", self.batch_tab.subtitle_check.isChecked())
        s.setValue("window/geometry", self.saveGeometry())
        s.sync()

    def append_log(self, text: str) -> None:
        text = text.replace("\r", "\n")
        if not text.endswith("\n"):
            text += "\n"
        self.log_edit.insertPlainText(text)
        self.log_edit.ensureCursorVisible()

    def start_upload(self, source_path: str, script_args: list[str], button: QPushButton) -> None:
        if self.upload_process is not None:
            QMessageBox.information(self, "提示", "当前已有上传任务在运行")
            return
        if not UPLOAD_SCRIPT.is_file():
            QMessageBox.critical(self, "错误", f"找不到上传脚本: {UPLOAD_SCRIPT}")
            return
        url = self.url_edit.text().strip()
        user = self.user_edit.text().strip()
        key_file = self.key_edit.text().strip()
        permission = self.permission_combo.currentText().strip()
        if not url or not user:
            QMessageBox.warning(self, "提示", "请填写 Abyss 的 URL 和用户")
            return
        if not key_file or not Path(key_file).expanduser().is_file():
            QMessageBox.warning(self, "提示", "请选择存在的私钥文件")
            return

        args: list[str] = [str(UPLOAD_SCRIPT), *script_args]
        args += ["--url", url, "--user", user, "--key-file", str(Path(key_file).expanduser())]
        if permission:
            args += ["--permission", permission]
        args += ["--workers", str(self.workers_spin.value())]

        self._save_settings()
        self.append_log(f"\n[上传] {' '.join(script_args)}")
        self.statusBar().showMessage("正在上传...")

        proc = QProcess(self)
        self.upload_process = proc
        self._active_upload_button = button
        self._last_upload_skipped = False
        button.setEnabled(False)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        proc.readyReadStandardOutput.connect(self._on_upload_output)
        proc.finished.connect(self._on_upload_finished)
        proc.errorOccurred.connect(self._on_upload_error)
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        proc.setProcessEnvironment(self._qt_env(env))
        proc.start(sys.executable, args)

    @staticmethod
    def _qt_env(env: dict[str, str]):
        from PyQt6.QtCore import QProcessEnvironment
        qenv = QProcessEnvironment()
        for k, v in env.items():
            qenv.insert(k, v)
        return qenv

    def _on_upload_output(self) -> None:
        if self.upload_process is None:
            return
        data = bytes(self.upload_process.readAllStandardOutput()).decode("utf-8", errors="replace")
        if data:
            if "Skipped duplicate video" in data:
                self._last_upload_skipped = True
            self.append_log(data)

    def _on_upload_error(self, _error) -> None:
        if self.upload_process is not None:
            self.append_log(f"[上传进程错误] {self.upload_process.errorString()}")
            self.statusBar().showMessage("上传进程错误")

    def _on_upload_finished(self, exit_code: int, _exit_status) -> None:
        if self._active_upload_button is not None:
            self._active_upload_button.setEnabled(True)
        self.upload_process = None
        self._active_upload_button = None
        skipped = self._last_upload_skipped
        self._last_upload_skipped = False
        if exit_code == 0 and skipped:
            self.statusBar().showMessage("已跳过（同组/作者/名称已存在）")
            self.append_log("[跳过] 服务器已存在同组同作者同名视频")
            QMessageBox.information(self, "已跳过", "服务器已存在同组同作者同名视频，已跳过上传。")
        elif exit_code == 0:
            self.statusBar().showMessage("上传完成")
            self.append_log("[完成] 上传成功")
            QMessageBox.information(self, "成功", "上传完成")
            QTimer.singleShot(150, lambda: self.video_tab.refresh_remote_options(silent=True))
        else:
            self.statusBar().showMessage(f"上传失败 (exit {exit_code})")
            self.append_log(f"[失败] 上传进程退出码 {exit_code}")
            QMessageBox.critical(self, "上传失败", f"上传失败，退出码 {exit_code}，详情见日志。")

    def closeEvent(self, event) -> None:
        if self.upload_process is not None:
            reply = QMessageBox.question(
                self, "退出确认",
                "仍有上传任务在运行，确定要终止并退出吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.upload_process.kill()
            self.upload_process.waitForFinished(2000)
        self._save_settings()
        event.accept()


def main() -> int:
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
