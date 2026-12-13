from __future__ import annotations

import json
import logging
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field, fields
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse

import yt_dlp
from flask import Flask, jsonify, render_template, request
from app_paths import APP_DIR, APP_VERSION, DATA_DIR, IS_FROZEN
from appearance import DEFAULT_APPEARANCE, normalize_appearance
from localization import LANGUAGES, normalize_language
from removed_downloads import RemovedDownloads, RETENTION_OPTIONS, DEFAULT_RETENTION_DAYS, normalize_retention_days
from download_options import validate_options, video_selector, apply_options
from audio_tracks import available_tracks, restrict_audio_selector
from youtube_session import session_options, validate_choice as validate_youtube_session
from network_recovery import CONNECTION_MODES, connection_error_message, run_with_recovery
from download_diagnostics import classify_failure, youtube_playability_message
from ffmpeg_updates import TOOLS as FFMPEG_TOOLS, register as register_ffmpeg_updates, select_managed_pair
from youtube_cdn import YouTubeCDNDownloader
from download_gallery import create_gallery, record_video, register as register_gallery

SETTINGS_FILE = DATA_DIR / "settings.json"
DB_FILE = DATA_DIR / "history.db"
HOST = "127.0.0.1"
PORT = 8765
@dataclass(frozen=True)
class Platform:
    name: str
    domains: tuple[str, ...]
    example_url: str


PLATFORMS = {
    "youtube": Platform("YouTube", ("youtube.com", "youtube-nocookie.com", "youtu.be"), "https://www.youtube.com/watch?v=..."),
    "facebook": Platform("Facebook", ("facebook.com", "fb.com", "fb.watch"), "https://www.facebook.com/.../videos/..."),
    "tiktok": Platform("TikTok", ("tiktok.com",), "https://www.tiktok.com/@usuario/video/..."),
    "reddit": Platform("Reddit", ("reddit.com", "redd.it", "redditmedia.com"), "https://www.reddit.com/r/.../comments/..."),
    "instagram": Platform("Instagram", ("instagram.com", "instagr.am"), "https://www.instagram.com/reel/..."),
    "x": Platform("X", ("x.com", "twitter.com"), "https://x.com/usuario/status/..."),
    "twitch": Platform("Twitch", ("twitch.tv",), "https://clips.twitch.tv/..."),
}
PLATFORM_NAMES = {platform.name for platform in PLATFORMS.values()}
BROWSER_SESSION_SITES = {"Facebook", "Reddit", "Instagram", "X", "Twitch"}
EXACT_VIDEO_HEIGHTS = {"TikTok", "Reddit", "Instagram", "X", "Twitch"}
SINGLE_VIDEO_POSTS = {"Reddit", "Instagram", "X", "Twitch"}

DEFAULT_FOLDER = str((Path.home() / "Downloads").resolve())
DEFAULT_SETTINGS = {
    "language": "es",
    "default_folder": DEFAULT_FOLDER,
    "platform_folders": {},
    "default_format": "mp4",
    "default_video_quality": "720",
    "default_audio_quality": "192",
    "theme": "dark",
    "appearance": DEFAULT_APPEARANCE.copy(),
    "notifications": True,
    "sounds": {"click": False, "complete": False, "error": False},
    "max_concurrent": 3,
    "removed_retention_days": DEFAULT_RETENTION_DAYS,
    "background_mode": True,
    "keep_awake": True,
    "welcome_seen": False,
    "rate_limit_kbps": 0,
    "retry_count": 5,
    "youtube_connection": "auto",
    "conversion_folder": DEFAULT_FOLDER,
    "video_conversion_folder": DEFAULT_FOLDER,
    "compression_folder": DEFAULT_FOLDER,
}

SUPPORTED_FORMATS = [
    "mp4", "mp3", "vob", "avi", "mkv", "mov",
    "wmv", "flv", "webm", "mpeg", "wav", "aac"
]

AUDIO_FORMATS = ["mp3", "wav", "aac", "flac", "ogg", "m4a"]



def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def human_bytes(value: int | float | None) -> str:
    if not value:
        return "—"
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return "—"


def human_duration(seconds: int | float | None) -> str:
    if seconds is None:
        return "—"
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def source_for_url(url: str) -> str | None:
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or parsed.username is not None or parsed.password is not None:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if host == "twitch.tv" or host.endswith(".twitch.tv"):
        from yt_dlp.extractor.twitch import TwitchClipsIE

        return "Twitch" if TwitchClipsIE.suitable(parsed.geturl()) else None
    return next((platform.name for platform in PLATFORMS.values()
                 if any(host == domain or host.endswith("." + domain) for domain in platform.domains)), None)


def find_unmanaged_tool(name: str) -> str | None:
    bundled = APP_DIR / "bin" / (name + ".exe")
    if IS_FROZEN and bundled.is_file():
        return str(bundled)
    found = shutil.which(name)
    if found:
        return found
    exe = name + (".exe" if os.name == "nt" else "")
    candidates = [APP_DIR / "bin" / exe, APP_DIR / exe]
    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
        package = "Gyan.FFmpeg_*" if name in {"ffmpeg", "ffprobe"} else "DenoLand.Deno_*"
        if local.exists():
            candidates.extend(local.glob(f"{package}/**/{exe}"))
    return next((str(path) for path in candidates if path.is_file()), None)


FFMPEG_RUNTIME = DATA_DIR / 'ffmpeg-runtime'
MANAGED_FFMPEG = select_managed_pair(FFMPEG_RUNTIME, find_unmanaged_tool) if os.name == 'nt' else None


def find_tool(name: str) -> str | None:
    if MANAGED_FFMPEG and name in FFMPEG_TOOLS:
        return str(MANAGED_FFMPEG / f'{name}.exe')
    return find_unmanaged_tool(name)


def ydl_environment(source: str = "YouTube", browser: str = "", connection_mode: str | None = None) -> dict[str, Any]:
    options: dict[str, Any] = {}
    ffmpeg = find_tool("ffmpeg")
    if ffmpeg:
        options["ffmpeg_location"] = str(Path(ffmpeg).parent)
    deno = find_tool("deno")
    if deno:
        options["js_runtimes"] = {"deno": {"path": deno}}
    if source == 'YouTube':
        options.update(session_options(browser))
        address = CONNECTION_MODES[connection_mode or settings_store.load()['youtube_connection']]
        if address:
            options['source_address'] = address
    if source == "Facebook":
        from yt_dlp.networking.impersonate import ImpersonateTarget
        options["impersonate"] = ImpersonateTarget("chrome")
    if source in BROWSER_SESSION_SITES and browser in {"brave", "chrome", "edge", "firefox"}:
        options["cookiesfrombrowser"] = (browser,)
    if source in SINGLE_VIDEO_POSTS:
        options["playlist_items"] = "1"
    return options


def describe_error(exc: Exception | str, source: str) -> str:
    message = str(exc).strip() or exc.__class__.__name__
    connection_message = connection_error_message(message, source)
    if connection_message:
        return connection_message
    lower = message.lower()
    if source == 'YouTube':
        playability = youtube_playability_message(message)
        if playability:
            return playability
        if 'sign in to confirm' in lower or 'not a bot' in lower:
            return 'YouTube solicita confirmar el acceso a este video. Ábrelo en tu navegador, inicia sesión y completa allí la comprobación si aparece. Luego elige esa sesión en «Sesión de YouTube» y vuelve a analizar.'
        if ('could not copy' in lower and 'cookie' in lower) or 'database is locked' in lower:
            return 'No se pudo leer la sesión del navegador porque está en uso. Ciérralo por completo y vuelve a analizar, o selecciona un archivo cookies.txt de YouTube.'
        if any(term in lower for term in ('failed to decrypt', 'decrypting with dpapi', 'app-bound', 'v20')):
            return 'Windows no permitió leer las cookies de ese navegador. Puedes usar una sesión de Firefox o seleccionar un archivo cookies.txt exportado de YouTube.'
        if 'could not find' in lower and ('cookie' in lower or 'profile' in lower):
            return 'No se encontró una sesión en ese navegador. Abre YouTube allí, inicia sesión y comprueba que elegiste el navegador correcto.'
        if 'http error 429' in lower or 'too many requests' in lower:
            return 'YouTube ha limitado temporalmente las solicitudes de esta conexión. Espera antes de volver a intentarlo y reduce las descargas simultáneas.'
    if source == "Facebook" and "Cannot parse data" in message:
        return "Facebook no entregó datos de este video. Comprueba que el enlace abra en el navegador y, si requiere sesión, elige ese navegador en la pestaña Facebook."
    if source == "TikTok" and "IP address is blocked" in message:
        return "TikTok bloqueó el acceso a esta publicación desde esta conexión. Prueba otro enlace público o inténtalo más tarde."
    if source in SINGLE_VIDEO_POSTS:
        if any(term in lower for term in ("no media found", "no video in", "is not a video", "no video files", "no video could be found")):
            return "Esta publicación no contiene un video disponible."
        if ('could not copy' in lower and 'cookie' in lower) or 'database is locked' in lower:
            return "No se pudo leer la sesión del navegador. Ciérralo por completo y vuelve a analizar."
        if any(term in lower for term in ('failed to decrypt', 'decrypting with dpapi', 'app-bound')):
            return "Windows no permitió leer esa sesión. Inicia sesión en Firefox y selecciónalo en VideoFlow."
        if any(term in lower for term in ("login", "authentication is required", "rate-limit", "http error 403", "http error 429", "unable to access the reddit api", "requires authentication")):
            return f"{source} limitó el acceso a esta publicación. Ábrela en tu navegador, inicia sesión y elige ese navegador en la pestaña {source} antes de volver a analizar."
    return message[:600]


def video_from_result(info: dict[str, Any] | None) -> dict[str, Any] | None:
    if info and "entries" in info:
        return next((video for entry in info["entries"] or () if (video := video_from_result(entry))), None)
    return info


class SettingsStore:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        if not self.path.exists():
            self.save(DEFAULT_SETTINGS.copy())

    def load(self) -> dict[str, Any]:
        with self.lock:
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                data = {}
            return self._merge(data)

    @staticmethod
    def _merge(data: dict[str, Any]) -> dict[str, Any]:
        merged = {**DEFAULT_SETTINGS, **data}
        merged['language'] = normalize_language(data.get('language'))
        connection = data.get('youtube_connection')
        merged['youtube_connection'] = connection if isinstance(connection, str) and connection in CONNECTION_MODES else 'auto'
        merged['removed_retention_days'] = normalize_retention_days(data.get('removed_retention_days'))
        merged['theme'] = data.get('theme') if data.get('theme') in ('light', 'dark', 'system') else 'dark'
        merged['appearance'] = normalize_appearance(data.get('appearance'))
        sounds = data.get('sounds')
        sounds = sounds if isinstance(sounds, dict) else {}
        merged['sounds'] = {key: sounds.get(key) is True for key in DEFAULT_SETTINGS['sounds']}
        folders = data.get("platform_folders")
        folders = folders if isinstance(folders, dict) else {}
        merged["platform_folders"] = {
            source: str(folders.get(source) or merged["default_folder"])
            for source in PLATFORMS
        }
        return merged

    def save(self, data: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            merged = self._merge(data)
            self.path.write_text(
                json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            return merged

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            current = self.load()
            patch = patch.copy()
            for key in ("platform_folders", "sounds"):
                if key in patch:
                    current[key].update(patch.pop(key))
            current.update(patch)
            return self.save(current)

    def folder_for(self, source: str) -> str:
        return self.load()["platform_folders"][source.lower()]

    def remember_folder(self, source: str, folder: str) -> dict[str, Any]:
        source_key = source.lower()
        if source_key not in PLATFORMS:
            raise ValueError("Plataforma no válida.")
        return self.update({"platform_folders": {source_key: folder}})


class HistoryStore:
    def __init__(self, path: Path):
        self.path = path
        self._init_db()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        con = sqlite3.connect(self.path, timeout=20)
        con.row_factory = sqlite3.Row
        try:
            with con:
                yield con
        finally:
            con.close()

    def _init_db(self) -> None:
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    video_id TEXT,
                    title TEXT NOT NULL,
                    downloaded_at TEXT NOT NULL,
                    format TEXT NOT NULL,
                    quality TEXT NOT NULL,
                    size_bytes INTEGER DEFAULT 0,
                    filepath TEXT NOT NULL,
                    thumbnail TEXT,
                    duration INTEGER DEFAULT 0,
                    source TEXT DEFAULT 'YouTube',
                    mode TEXT DEFAULT 'video_audio',
                    url TEXT NOT NULL DEFAULT ''
                )
                """
            )
            columns = {row[1] for row in con.execute("PRAGMA table_info(history)")}
            if "source" not in columns:
                con.execute("ALTER TABLE history ADD COLUMN source TEXT DEFAULT 'YouTube'")
            if "mode" not in columns:
                con.execute("ALTER TABLE history ADD COLUMN mode TEXT DEFAULT 'video_audio'")
            if "url" not in columns:
                con.execute("ALTER TABLE history ADD COLUMN url TEXT NOT NULL DEFAULT ''")
            for column in ('audio_track', 'audio_track_label', 'audio_track_language'):
                if column not in columns:
                    con.execute(f"ALTER TABLE history ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            create_gallery(con, PLATFORM_NAMES)
            con.execute("""
                CREATE TABLE IF NOT EXISTS pending_downloads (
                    id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    output TEXT
                )
            """)
            con.commit()

    def save_pending(self, task: "DownloadTask") -> None:
        if task.advanced.get('incognito'):
            return
        with self.connect() as con:
            con.execute("""
                INSERT INTO pending_downloads (id, payload) VALUES (?, ?)
                ON CONFLICT(id) DO UPDATE SET payload = excluded.payload, output = NULL
            """, (task.id, json.dumps(task.pending_payload(), ensure_ascii=False)))

    def pending_downloads(self):
        with self.connect() as con:
            return con.execute('SELECT * FROM pending_downloads ORDER BY rowid').fetchall()

    def remove_pending(self, task_id: str, *, keep_prepared: bool = False) -> None:
        with self.connect() as con:
            con.execute('DELETE FROM pending_downloads WHERE id = ? AND (? = 0 OR output IS NULL)',
                        (task_id, int(keep_prepared)))

    def prepare_output(self, task: "DownloadTask", staged: Path, target: Path) -> None:
        if task.advanced.get('incognito'):
            return
        stat = staged.stat()
        output = dict(staged=str(staged.resolve()), target=str(target.resolve()),
                      size=stat.st_size, mtime=stat.st_mtime_ns)
        with self.connect() as con:
            con.execute('UPDATE pending_downloads SET payload = ?, output = ? WHERE id = ?',
                        (json.dumps(task.pending_payload(), ensure_ascii=False), json.dumps(output), task.id))

    def add(self, task: "DownloadTask") -> None:
        if task.advanced.get('incognito'):
            return
        with self.connect() as con:
            con.execute(
                """
                INSERT INTO history
                (task_id, video_id, title, downloaded_at, format, quality,
                 size_bytes, filepath, thumbnail, duration, source, mode, url,
                 audio_track, audio_track_label, audio_track_language)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task.id,
                    task.video_id,
                    task.title,
                    task.completed_at or now_iso(),
                    task.output_format,
                    task.quality,
                    int(task.final_size or 0),
                    task.final_path or "",
                    task.thumbnail,
                    int(task.duration or 0),
                    task.source,
                    task.mode,
                    task.original_url or task.url,
                    task.advanced.get('audio_track', ''),
                    task.advanced.get('audio_track_label', ''),
                    task.advanced.get('audio_track_language', ''),
                ),
            )
            if task.source in PLATFORM_NAMES and task.mode in {"video_audio", "video_only"} and task.final_path:
                record_video(con, task)
            con.execute('DELETE FROM pending_downloads WHERE id = ?', (task.id,))
            con.commit()

    def list(self, limit: int = 250) -> list[dict[str, Any]]:
        with self.connect() as con:
            rows = con.execute(
                "SELECT * FROM history ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["size_human"] = human_bytes(item.get("size_bytes"))
            item["duration_human"] = human_duration(item.get("duration"))
            item["folder"] = str(Path(item["filepath"]).parent) if item.get("filepath") else ""
            result.append(item)
        return result

    def clear(self) -> None:
        with self.connect() as con:
            con.execute("DELETE FROM history")
            con.commit()


class DownloadCancelled(Exception):
    pass


@dataclass
class DownloadTask:
    id: str
    url: str
    video_id: str
    title: str
    thumbnail: str
    duration: int
    output_format: str
    quality: str
    folder: str
    source: str = "YouTube"
    mode: str = "video_audio"
    browser: str = ""
    save_path: str = ""
    overwrite: bool = False
    original_url: str = ""
    estimated_size: int = 0
    status: str = "Pendiente"
    progress: float = 0.0
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed: float = 0.0
    eta: int | None = None
    error: str = ""
    created_at: str = field(default_factory=now_iso)
    completed_at: str = ""
    final_path: str = ""
    final_size: int = 0
    local_path: str = ""
    phase: str = ""
    outputs: list = field(default_factory=list)
    advanced: dict = field(default_factory=dict)
    compression: dict = field(default_factory=dict)
    separation_device: str = "cpu"
    separation_device_used: str = ""
    separation_gpu_fallback: bool = False
    diagnostic: str = ""
    pause_event: threading.Event = field(default_factory=threading.Event, repr=False)
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def pending_payload(self):
        names = ('id', 'url', 'original_url', 'video_id', 'title', 'thumbnail', 'duration',
                 'output_format', 'quality', 'folder', 'source', 'mode', 'browser',
                 'save_path', 'overwrite', 'estimated_size', 'local_path', 'created_at',
                 'advanced', 'compression', 'separation_device')
        payload = {name: getattr(self, name) for name in names}
        if self.browser.startswith('cookies:'):
            payload['browser'] = 'cookies'
        return payload

    def as_dict(self) -> dict[str, Any]:
        error = self.error
        if self.source == 'YouTube' and self.status == 'Error':
            error = youtube_playability_message(error) or error
        return {
            "id": self.id,
            "url": self.url,
            "original_url": self.original_url or self.url,
            "video_id": self.video_id,
            "title": self.title,
            "thumbnail": self.thumbnail,
            "duration": self.duration,
            "duration_human": human_duration(self.duration),
            "format": self.output_format,
            "source": self.source,
            "mode": self.mode,
            "quality": self.quality,
            "folder": self.folder,
            "save_path": self.save_path,
            "estimated_size": self.estimated_size,
            "estimated_size_human": human_bytes(self.estimated_size),
            "status": self.status,
            "progress": round(self.progress, 1),
            "downloaded_bytes": self.downloaded_bytes,
            "downloaded_human": human_bytes(self.downloaded_bytes),
            "total_bytes": self.total_bytes,
            "total_human": human_bytes(self.total_bytes),
            "speed": self.speed,
            "speed_human": f"{human_bytes(self.speed)}/s" if self.speed else "—",
            "eta": self.eta,
            "eta_human": human_duration(self.eta),
            "error": error,
            "diagnostic": (self.diagnostic or classify_failure(self.error, self.local_path, self.phase, self.progress))
                          if self.status == 'Error' else '',
            "needs_cookie_file": self.status == 'Interrumpido' and self.browser == 'cookies',
            "created_at": self.created_at,
            "completed_at": self.completed_at,
            "final_path": self.final_path,
            "final_size": self.final_size,
            "final_size_human": human_bytes(self.final_size),
            "phase": self.phase,
            "outputs": self.outputs,
            "incognito": self.advanced.get('incognito', False),
            "compression": dict(self.compression),
            "separation_device_used": self.separation_device_used,
            "separation_gpu_fallback": self.separation_gpu_fallback,
            "audio_track": self.advanced.get('audio_track', ''),
            "audio_track_label": self.advanced.get('audio_track_label', ''),
            "audio_track_language": self.advanced.get('audio_track_language', ''),
            "can_retry": self.status == 'Error' and not self.local_path and (self.source in PLATFORM_NAMES or self.source == 'Web'),
        }


class QuietLogger:
    def __init__(self, task: DownloadTask):
        self.task = task

    def debug(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        pass

    def error(self, msg: str) -> None:
        if msg and not self.task.error:
            self.task.error = describe_error(msg, self.task.source)


class DownloadManager:
    def __init__(self, settings: SettingsStore, history: HistoryStore):
        self.settings = settings
        self.history = history
        self.removed = RemovedDownloads(history.path, settings.load()['removed_retention_days'])
        self.tasks: dict[str, DownloadTask] = {}
        self.lock = threading.RLock()
        self.condition = threading.Condition(self.lock)
        self.work_queue: queue.Queue[str] = queue.Queue()
        self.active_count = 0
        self.running_tasks = set()
        self.suspended_tasks = set()
        self.stopping = False
        self._recover_pending()
        threading.Thread(target=self._worker, name='download-dispatcher', daemon=True).start()

    def _recover_pending(self) -> None:
        for row in self.history.pending_downloads():
            try:
                task = DownloadTask(**json.loads(row['payload']))
                if task.id != row['id'] or task.advanced.get('incognito'):
                    continue
                if row['output']:
                    output = json.loads(row['output'])
                    staged, target = Path(output['staged']), Path(output['target'])
                    try:
                        stat = target.stat()
                        already_saved = target.is_file() and (staged == target or not staged.exists()) and (
                            stat.st_size, stat.st_mtime_ns
                        ) == (output['size'], output['mtime'])
                    except OSError:
                        already_saved = False
                    if already_saved:
                        task.final_path, task.final_size = str(target), stat.st_size
                        task.downloaded_bytes = task.total_bytes = stat.st_size
                        task.completed_at, task.progress, task.status = now_iso(), 100, 'Completado'
                        self.history.add(task)
                        self.tasks[task.id] = task
                        continue
                task.status = 'Interrumpido'
                task.phase = 'Guardada de la sesión anterior. Pulsa Reanudar.'
                self.tasks[task.id] = task
            except (TypeError, ValueError, KeyError):
                logging.getLogger(__name__).warning('No se pudo leer un registro de la cola guardada.')

    def shutdown(self) -> None:
        with self.condition:
            self.stopping = True
            for task in self.tasks.values():
                if task.id in self.running_tasks:
                    if not task.cancel_event.is_set() and not task.advanced.get('incognito'):
                        self.suspended_tasks.add(task.id)
                    task.cancel_event.set()
                    task.pause_event.clear()
            self.condition.notify_all()

    def notify_settings_changed(self) -> None:
        with self.condition:
            self.condition.notify_all()

    def count_unfinished(self) -> int:
        with self.lock:
            return sum(
                1
                for task in self.tasks.values()
                if task.status not in {"Completado", "Error", "Cancelado", "Interrumpido"}
            )

    def add(self, payload: dict[str, Any]) -> DownloadTask:
        task = DownloadTask(
            id=uuid.uuid4().hex[:10],
            url=str(payload["url"]).strip(),
            video_id=str(payload.get("video_id") or "video"),
            title=str(payload.get("title") or "Video"),
            thumbnail=str(payload.get("thumbnail") or ""),
            duration=int(payload.get("duration") or 0),
            output_format=str(payload["format"]).lower(),
            quality=str(payload["quality"]),
            folder=str(Path(payload["folder"]).expanduser().resolve()),
            source="Local" if payload.get("local_path") else source_for_url(str(payload["url"])) or "Web",
            local_path=str(payload.get("local_path") or ""),
            mode=str(payload.get("mode") or "video_audio"),
            browser=str(payload.get("browser") or ""),
            save_path=str(payload.get("save_path") or ""),
            overwrite=payload.get("overwrite") is True,
            original_url=str(payload.get("original_url") or payload["url"]).strip(),
            estimated_size=int(payload.get("estimated_size") or 0),
            advanced=validate_options(payload),
            compression=dict(payload.get('compression') or {}),
            separation_device=payload.get('separation_device', 'cpu'),
        )
        with self.condition:
            if self.stopping:
                raise ValueError('VideoFlow se está cerrando.')
            if task.save_path and any(
                existing.save_path == task.save_path
                and existing.status not in {"Completado", "Error", "Cancelado"}
                for existing in self.tasks.values()
            ):
                raise ValueError("Ese archivo ya está reservado por otra descarga en curso.")
            self.history.save_pending(task)
            self.tasks[task.id] = task
            self.work_queue.put(task.id)
        return task

    def list(self) -> list[dict[str, Any]]:
        with self.lock:
            values = sorted(
                self.tasks.values(), key=lambda item: item.created_at, reverse=True
            )
            result = []
            for task in values:
                item = task.as_dict()
                item['can_retry'] = item['can_retry'] and task.id not in self.running_tasks
                result.append(item)
            return result

    def get(self, task_id: str) -> DownloadTask | None:
        with self.lock:
            return self.tasks.get(task_id)

    def pause(self, task_id: str) -> DownloadTask:
        task = self._require(task_id)
        if task.status == "Descargando":
            task.pause_event.set()
            task.status = "Pausado"
        return task

    def resume(self, task_id: str, browser: str = "") -> DownloadTask:
        with self.condition:
            task = self._require(task_id)
            if task.status == "Pausado":
                task.pause_event.clear()
                task.status = "Descargando"
            elif task.status == "Interrumpido":
                if self.stopping:
                    raise ValueError('VideoFlow se está cerrando.')
                if task.browser == 'cookies':
                    if not isinstance(browser, str) or not browser.startswith('cookies:'):
                        raise ValueError('Vuelve a seleccionar el archivo de cookies de YouTube en Inicio y pulsa Reanudar de nuevo.')
                    task.browser = validate_youtube_session(browser)
                task.phase = ""
                task.status = "Pendiente"
                self.work_queue.put(task.id)
            return task

    def retry(self, task_id: str) -> DownloadTask:
        with self.condition:
            task = self._require(task_id)
            if self.stopping:
                raise ValueError('VideoFlow se está cerrando.')
            if not task.as_dict()['can_retry']:
                raise ValueError('Solo se pueden reintentar descargas de Internet con error.')
            if task.id in self.running_tasks:
                raise ValueError('La descarga está terminando. Espera un momento y vuelve a intentarlo.')
            if task.source == 'YouTube':
                validate_youtube_session(task.browser)
            if task.save_path and any(other.id != task.id and other.save_path == task.save_path
                                      and other.status not in {'Completado', 'Error', 'Cancelado'}
                                      for other in self.tasks.values()):
                raise ValueError('Ese archivo ya está reservado por otra descarga en curso.')
            self.history.save_pending(task)
            task.pause_event.clear()
            task.cancel_event.clear()
            task.error, task.phase, task.completed_at, task.final_path, task.diagnostic = '', '', '', '', ''
            task.progress, task.downloaded_bytes, task.total_bytes, task.final_size = 0, 0, 0, 0
            task.speed, task.eta = 0, None
            task.status = 'Pendiente'
            self.work_queue.put(task.id)
            self.condition.notify_all()
            return task

    def cancel(self, task_id: str) -> DownloadTask:
        with self.condition:
            task = self._require(task_id)
            if task.status not in {"Completado", "Error", "Cancelado"}:
                self.history.remove_pending(task.id)
                self.suspended_tasks.discard(task.id)
                task.cancel_event.set()
                task.pause_event.clear()
                if task.id not in self.running_tasks:
                    task.status, task.phase = "Cancelado", ""
                    if not task.local_path:
                        self._cleanup_partials(Path(task.folder), task.id)
                self.condition.notify_all()
            return task

    def delete(self, task_id: str) -> None:
        with self.lock:
            task = self._require(task_id)
            if task.status not in {"Completado", "Error", "Cancelado"}:
                raise ValueError("Cancela la descarga antes de eliminarla de la lista.")
            payload = {item.name: getattr(task, item.name) for item in fields(DownloadTask)
                       if item.name not in {'pause_event', 'cancel_event'}}
            self.removed.put(payload)
            self.tasks.pop(task_id, None)

    def removed_list(self):
        result = []
        for record in self.removed.list():
            task = DownloadTask(**record['payload'])
            result.append({**task.as_dict(), 'removed_at': record['removed_at'], 'expires_at': record['expires_at']})
        return result

    def restore(self, task_id):
        with self.lock:
            record = self.removed.get(task_id)
            if not record:
                raise KeyError('Registro temporal no encontrado o vencido.')
            task = self._task_for_restore(record['payload'])
            self.removed.delete(task_id)
            self.tasks[task.id] = task
            return task

    def _task_for_restore(self, payload):
        task = DownloadTask(**payload)
        if task.status not in {'Completado', 'Error', 'Cancelado'}:
            raise ValueError('Solo se pueden restaurar trabajos finalizados.')
        if task.id in self.tasks:
            raise ValueError('La descarga ya está en la lista.')
        if task.status == 'Cancelado':
            task.cancel_event.set()
        return task

    def restore_all(self):
        with self.lock:
            records = self.removed.list()
            candidates = {}
            for record in records:
                try:
                    task = self._task_for_restore(record['payload'])
                    candidates[task.id] = task
                except (TypeError, ValueError):
                    # A conflicting record must not prevent restoring the others.
                    continue
            restored_ids = self.removed.delete_many(candidates)
            restored = [task for identifier, task in candidates.items() if identifier in restored_ids]
            # Restore only queue metadata; never enqueue workers or write history.
            self.tasks.update((task.id, task) for task in restored)
            return restored, len(records) - len(restored)

    def clear_removed(self):
        with self.lock:
            return self.removed.clear()

    def _require(self, task_id: str) -> DownloadTask:
        task = self.get(task_id)
        if not task:
            raise KeyError("Descarga no encontrada.")
        return task

    def _worker(self) -> None:
        while True:
            task_id = self.work_queue.get()
            try:
                task = self.get(task_id)
                if not task or task.cancel_event.is_set():
                    if task:
                        task.status = "Cancelado"
                    continue

                slot_acquired = False
                with self.condition:
                    while True:
                        if self.stopping:
                            return
                        if task.cancel_event.is_set():
                            task.status = "Cancelado"
                            break
                        limit = int(self.settings.load().get("max_concurrent", 3))
                        if limit == 0 or self.active_count < limit:
                            self.active_count += 1
                            self.running_tasks.add(task.id)
                            slot_acquired = True
                            break
                        self.condition.wait(timeout=1)

                if not slot_acquired:
                    continue

                try:
                    threading.Thread(target=self._run_task, args=(task,), daemon=True,
                                     name=f'download-{task.id}').start()
                except Exception as exc:
                    task.status, task.error = 'Error', str(exc)
                    with self.condition:
                        try:
                            if not self.stopping:
                                self.history.remove_pending(task.id)
                        except sqlite3.Error:
                            logging.getLogger(__name__).exception('No se pudo retirar un trabajo que no pudo iniciar.')
                        finally:
                            self.active_count -= 1
                            self.running_tasks.discard(task.id)
                            self.condition.notify_all()
            finally:
                self.work_queue.task_done()

    def _run_task(self, task):
        try:
            self._download(task)
        except Exception as exc:
            task.status, task.error = 'Error', str(exc)
            task.diagnostic = classify_failure(exc, task.local_path)
        finally:
            with self.condition:
                try:
                    if task.status == 'Completado' or task.id not in self.suspended_tasks:
                        self.history.remove_pending(task.id, keep_prepared=task.status == 'Error')
                except sqlite3.Error:
                    logging.getLogger(__name__).exception('No se pudo actualizar la cola al terminar un trabajo.')
                self.active_count = max(0, self.active_count - 1)
                self.running_tasks.discard(task.id)
                self.suspended_tasks.discard(task.id)
                self.condition.notify_all()
        sound = {"Completado": "complete", "Error": "error"}.get(task.status)
        if sound and os.name == "nt" and self.settings.load()['sounds'].get(sound):
            import winsound
            try:
                sample = APP_DIR / "static" / "profile" / f"sound-{sound}.wav"
                winsound.PlaySound(str(sample), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
            except RuntimeError:
                app.logger.debug("Could not play the download sound", exc_info=True)

    def _wait_if_paused(self, task: DownloadTask) -> None:
        while task.pause_event.is_set():
            if task.cancel_event.is_set():
                raise DownloadCancelled("Descarga cancelada")
            task.status = "Pausado"
            time.sleep(0.25)
        if task.cancel_event.is_set():
            raise DownloadCancelled("Descarga cancelada")

    def _download(self, task: DownloadTask) -> None:
        if task.mode == 'video_compress':
            from video_compression import compress
            return compress(task, self.history, find_tool)
        if task.mode == 'video_convert':
            from video_conversion import transcode
            return transcode(task, self.history, find_tool)
        if task.mode.startswith('separate_'):
            from audio_separation import separate
            return separate(task, self.history, find_tool)
        if task.local_path:
            from local_audio import convert
            return convert(task, self.history, find_tool)
        compatible_mp4 = task.output_format == 'mp4'
        mp4_source = mp4_staged = None
        try:
            folder = Path(task.folder)
            folder.mkdir(parents=True, exist_ok=True)
            if not os.access(folder, os.W_OK):
                raise PermissionError("No hay permiso de escritura en la carpeta elegida.")
            if not find_tool("ffmpeg") or not find_tool("ffprobe"):
                raise RuntimeError(
                    "FFmpeg/FFprobe no están disponibles. Ejecuta INSTALAR.bat o agrégalos al PATH."
                )

            task.status = "Descargando"
            task.error = ""
            task.phase = 'Conectando al servidor de video…'
            task.progress = max(task.progress, 0.1)

            def progress_hook(data: dict[str, Any]) -> None:
                self._wait_if_paused(task)
                status = data.get("status")
                if status == "downloading":
                    task.phase, task.error = '', ''
                    total = int(
                        data.get("total_bytes")
                        or data.get("total_bytes_estimate")
                        or task.estimated_size
                        or 0
                    )
                    downloaded = int(data.get("downloaded_bytes") or 0)
                    task.total_bytes = total
                    task.downloaded_bytes = downloaded
                    task.speed = float(data.get("speed") or 0)
                    task.eta = data.get("eta")
                    if total > 0:
                        task.progress = min(98.5, downloaded * 100 / total)
                    task.status = "Descargando"
                elif status == "finished":
                    task.progress = max(task.progress, 98.5)
                    task.status = "Procesando"

            def postprocessor_hook(data: dict[str, Any]) -> None:
                self._wait_if_paused(task)
                if data.get("status") in {"started", "processing"}:
                    task.status = "Procesando"
                    task.progress = max(task.progress, 98.5)

            quality_number = int(task.quality)
            quality_suffix = (f"{quality_number}kbps" if quality_number else "original") if task.mode == "audio" else (f"{quality_number}p" if quality_number else "original")
            output_template = str(
                folder / f"%(title).160B [%(id)s] [{quality_suffix}] [{task.id}].%(ext)s"
            )
            network_settings = self.settings.load()

            def retry_delay(n):
                self._wait_if_paused(task)
                task.phase = 'Reintentando la conexión de descarga…'
                return min(2 ** n, 8)

            common_opts: dict[str, Any] = {
                "outtmpl": {"default": output_template},
                "noplaylist": True,
                "continuedl": True,
                "retries": network_settings.get("retry_count", 5),
                "fragment_retries": network_settings.get("retry_count", 5),
                "ratelimit": (self.settings.load().get("rate_limit_kbps", 0) * 1024) or None,
                "concurrent_fragment_downloads": 1,
                "skip_unavailable_fragments": False,
                "retry_sleep_functions": {'http': retry_delay, 'fragment': retry_delay, 'extractor': retry_delay},
                "windowsfilenames": True,
                "overwrites": False,
                "quiet": True,
                "no_warnings": True,
                "logger": QuietLogger(task),
                "progress_hooks": [progress_hook],
                "postprocessor_hooks": [postprocessor_hook],
                "socket_timeout": 30,
                **ydl_environment(task.source, task.browser, network_settings['youtube_connection']),
            }

            if task.mode == "audio":
                common_opts.update(
                    {
                        "format": "bestaudio/best",
                        "postprocessors": [
                            {
                                "key": "FFmpegExtractAudio",
                                "preferredcodec": 'vorbis' if task.output_format == 'ogg' else task.output_format,
                                "preferredquality": str(quality_number) if task.output_format in {'mp3', 'ogg'} else None,
                            },
                            {"key": "FFmpegMetadata", "add_metadata": True},
                        ],
                    }
                )
            elif task.output_format == "vob":
                vob_height = min(480, quality_number or 480)
                common_opts.update(
                    {
                        "format": (
                            f"bestvideo[height<={vob_height}]+bestaudio/"
                            f"best[height<={vob_height}]/best"
                        ),
                        "merge_output_format": "mp4",
                        "postprocessors": [
                            {"key": "FFmpegMetadata", "add_metadata": True}
                        ],
                    }
                )
            else:
                selector = video_selector(task, allow_silent=task.source in SINGLE_VIDEO_POSTS)
                # Embedded subtitles still use yt-dlp's MP4 subtitle preparation. Other
                # MP4 jobs can keep the original container until the final encode.
                needs_converter = not compatible_mp4 or task.advanced.get('subtitles') == 'embed'
                postprocessors = [{"key": "FFmpegMetadata", "add_metadata": True}]
                if needs_converter:
                    postprocessors.insert(0, {"key": "FFmpegVideoConvertor", "preferedformat": task.output_format})
                common_opts.update(
                    {
                        "format": selector,
                        "merge_output_format": 'mkv' if not needs_converter or task.output_format in {'mov', 'avi'} else task.output_format,
                        "postprocessors": postprocessors,
                    }
                )

            apply_options(common_opts, task)

            def download_attempt(address, retries):
                from copy import deepcopy
                options = {**common_opts, **ydl_environment(task.source, task.browser, network_settings['youtube_connection'])}
                options['postprocessors'] = deepcopy(common_opts.get('postprocessors', []))
                if address:
                    options['source_address'] = address
                if retries is not None:
                    options.update(retries=retries, fragment_retries=retries, extractor_retries=retries)
                def server_changed():
                    task.error = ''
                    task.phase = 'Conectando a un servidor alternativo de YouTube…'

                downloader = (YouTubeCDNDownloader(options, checkpoint=lambda: self._wait_if_paused(task),
                                                   on_server_change=server_changed,
                                                   enabled=bool(network_settings.get('retry_count', 5)))
                              if task.source == 'YouTube' else yt_dlp.YoutubeDL(options))
                with downloader as ydl:
                    if task.advanced.get('audio_track') and task.mode != 'video_only':
                        ydl.format_selector = restrict_audio_selector(ydl.build_format_selector(options['format']), task)
                    return ydl.extract_info(task.url, download=True)

            info = run_with_recovery(task, download_attempt, self._wait_if_paused,
                                     lambda: self._cleanup_partials(folder, task.id),
                                     network_settings.get('retry_count', 5), network_settings['youtube_connection'])
            if task.source in SINGLE_VIDEO_POSTS:
                info = video_from_result(info)
            if not info:
                raise RuntimeError('El servidor no devolvió los datos de la descarga. Vuelve a intentarlo.')
            task.video_id = str(info.get("id") or task.video_id or "video")
            task.title = str(info.get("title") or task.title)
            task.thumbnail = str(info.get("thumbnail") or task.thumbnail)
            task.duration = int(task.advanced['end'] - task.advanced['start']) if task.advanced.get('start') is not None else int(info.get('duration') or task.duration)
            task.phase = ''
            if task.advanced.get('subtitles', 'none') != 'none' and not info.get('requested_subtitles'):
                task.phase = 'Video guardado; el idioma de subtítulos elegido no está disponible.'

            if compatible_mp4:
                downloaded = (info.get('requested_downloads') or [info])[0]
                downloaded_path = downloaded.get('filepath') or info.get('filepath')
                source_file = Path(downloaded_path) if downloaded_path else None
                if (source_file is None or source_file.resolve().parent != folder.resolve()
                        or not source_file.stem.endswith(f'[{task.id}]') or not source_file.is_file()):
                    raise RuntimeError('La descarga terminó, pero no se encontró el archivo intermedio.')
                mp4_source = source_file
            self._wait_if_paused(task)
            if mp4_source is not None:
                from video_conversion import prepare_downloaded_mp4

                mp4_staged = folder / f'.videoflow [{task.id}].mp4.temp'
                completion_phase = task.phase
                prepare_downloaded_mp4(task, mp4_source, mp4_staged, find_tool)
                task.phase = completion_phase
                final_file = mp4_staged
            elif task.output_format == "vob":
                source_file = self._find_final_file(folder, task.id, "mp4")
                if not source_file:
                    source_file = self._find_final_file(folder, task.id, "")
                if not source_file:
                    raise RuntimeError("La descarga terminó, pero no se encontró el archivo intermedio.")
                final_file = self._convert_to_vob(task, source_file)
            else:
                final_file = self._find_final_file(folder, task.id, task.output_format)

            if final_file and task.mode == "video_only" and not compatible_mp4:
                final_file = self._strip_audio(task, final_file)

            if not final_file:
                raise RuntimeError("La descarga terminó, pero no se encontró el archivo final.")
            if not compatible_mp4 and final_file.suffix.lower() != f".{task.output_format}":
                raise RuntimeError("El archivo descargado no coincide con el formato elegido.")
            if task.output_format == 'ogg':
                from local_audio import audio_info
                output_info = audio_info(task, final_file, find_tool)
                if not any(stream.get('codec_name') == 'vorbis' and stream.get('codec_type') == 'audio'
                           for stream in output_info.get('streams', [])):
                    raise RuntimeError('El archivo OGG no contiene el audio Vorbis esperado.')
            if task.save_path or mp4_source is not None:
                target = Path(task.save_path) if task.save_path else mp4_source.with_suffix('.mp4')
                replacing_source = target == mp4_source
                if target.exists() and not (task.overwrite or replacing_source):
                    raise FileExistsError("El archivo elegido ya existe. Usa Guardar como para confirmar si deseas reemplazarlo.")
                if target.is_dir():
                    raise IsADirectoryError("La ruta elegida corresponde a una carpeta.")
                self._wait_if_paused(task)
                self.history.prepare_output(task, final_file, target)
                if task.overwrite or replacing_source:
                    final_file.replace(target)
                else:
                    final_file.rename(target)
                if replacing_source:
                    mp4_source = None
                if task.save_path:
                    for subtitle in folder.glob('*.srt'):
                        if f'[{task.id}]' in subtitle.name:
                            subtitle_target = target.with_suffix('.' + subtitle.name.rsplit('.', 2)[-2] + '.srt')
                            if subtitle_target.exists():
                                subtitle_target = subtitle_target.with_stem(f'{subtitle_target.stem} [{task.id}]')
                            subtitle.rename(subtitle_target)
                final_file = target
            else:
                self.history.prepare_output(task, final_file, final_file)
            task.final_path = str(final_file.resolve())
            task.final_size = final_file.stat().st_size
            task.total_bytes = task.final_size
            task.downloaded_bytes = task.final_size
            task.progress = 100.0
            task.completed_at = now_iso()
            self.history.add(task)
            task.error = ''
            task.status = "Completado"
        except DownloadCancelled:
            task.status = "Cancelado"
            task.error = ""
            if task.id not in self.suspended_tasks:
                self._cleanup_partials(Path(task.folder), task.id)
        except Exception as exc:
            if task.cancel_event.is_set():
                task.status = "Cancelado"
                task.error = ""
            else:
                task.status = "Error"
                task.error = describe_error(exc, task.source)
                task.diagnostic = classify_failure(exc, task.local_path, task.phase, task.progress)
            if task.id not in self.suspended_tasks:
                self._cleanup_partials(Path(task.folder), task.id)
        finally:
            if mp4_staged is not None:
                mp4_staged.unlink(missing_ok=True)
            if mp4_source is not None and (task.status == 'Completado' or task.id not in self.suspended_tasks):
                try:
                    mp4_source.unlink(missing_ok=True)
                except OSError:
                    logging.getLogger(__name__).warning('No se pudo quitar el archivo intermedio de un MP4.')

    def _strip_audio(self, task: DownloadTask, source_file: Path) -> Path:
        target_file = source_file.with_name(source_file.stem + ".video-only" + source_file.suffix)
        task.status = "Procesando"
        result = subprocess.run(
            [find_tool("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
             "-i", str(source_file), "-map", "0:v:0", "-map", "0:s?", "-an", "-c:v", "copy", "-c:s", "copy", str(target_file)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode != 0 or not target_file.is_file():
            target_file.unlink(missing_ok=True)
            raise RuntimeError("FFmpeg no pudo preparar el video sin audio: " + result.stderr[-350:])
        if task.cancel_event.is_set():
            target_file.unlink(missing_ok=True)
            raise DownloadCancelled("Descarga cancelada")
        source_file.unlink()
        target_file.replace(source_file)
        return source_file

    def _convert_to_vob(self, task: DownloadTask, source_file: Path) -> Path:
        target_file = source_file.with_suffix(".vob")
        command = [
            find_tool("ffmpeg") or "ffmpeg",
            "-y",
            "-i",
            str(source_file),
            "-vf",
            "scale=720:480:force_original_aspect_ratio=decrease,"
            "pad=720:480:(ow-iw)/2:(oh-ih)/2,setsar=1",
            "-r",
            "30000/1001",
            "-c:v",
            "mpeg2video",
            "-pix_fmt",
            "yuv420p",
            "-b:v",
            "6000k",
            "-maxrate",
            "9000k",
            "-bufsize",
            "1835k",
            "-g",
            "18",
            "-c:a",
            "ac3",
            "-b:a",
            "192k",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-f",
            "vob",
            "-progress",
            "pipe:1",
            "-nostats",
            str(target_file),
        ]
        task.status = "Procesando"
        task.progress = max(task.progress, 98.5)
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creation_flags,
        )
        try:
            assert process.stdout is not None
            for raw_line in process.stdout:
                if task.cancel_event.is_set():
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                    target_file.unlink(missing_ok=True)
                    raise DownloadCancelled("Descarga cancelada")
                line = raw_line.strip()
                if line.startswith("out_time_ms=") and task.duration > 0:
                    try:
                        elapsed_seconds = int(line.split("=", 1)[1]) / 1_000_000
                        fraction = min(1.0, elapsed_seconds / task.duration)
                        task.progress = 98.5 + fraction * 1.4
                    except (TypeError, ValueError, ZeroDivisionError):
                        pass
            return_code = process.wait()
            if return_code != 0 or not target_file.exists():
                target_file.unlink(missing_ok=True)
                raise RuntimeError("FFmpeg no pudo convertir el video al formato VOB.")
        finally:
            if process.poll() is None:
                process.kill()

        if source_file != target_file:
            try:
                source_file.unlink(missing_ok=True)
            except OSError:
                pass
        return target_file

    @staticmethod
    def _find_final_file(folder: Path, video_id: str, output_format: str) -> Path | None:
        candidates: list[Path] = []
        if not folder.exists():
            return None
        for path in folder.iterdir():
            if not path.is_file():
                continue
            lower = path.name.lower()
            if lower.endswith((".part", ".ytdl", ".temp")):
                continue
            if f"[{video_id}]" in path.name:
                candidates.append(path)
        preferred = (
            [p for p in candidates if p.suffix.lower() == f".{output_format}"]
            if output_format
            else []
        )
        pool = preferred or candidates
        return max(pool, key=lambda p: p.stat().st_mtime, default=None)

    @staticmethod
    def _cleanup_partials(folder: Path, video_id: str) -> None:
        try:
            paths = list(folder.iterdir())
        except OSError:
            return
        for path in paths:
            if not path.is_file() or f"[{video_id}]" not in path.name:
                continue
            if path.name.lower().endswith((".part", ".ytdl", ".temp")) or re.search(r'\.part-Frag\d+(?:\.part)?$', path.name, re.IGNORECASE):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass


settings_store = SettingsStore(SETTINGS_FILE)
history_store = HistoryStore(DB_FILE)
download_manager = DownloadManager(settings_store, history_store)
app = Flask(__name__)


@app.context_processor
def interface_language():
    return {'ui_language': settings_store.load()['language']}


app.config["JSON_AS_ASCII"] = False
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024


@app.before_request
def protect_local_api():
    if request.host.split(':')[0] not in {'127.0.0.1', 'localhost'}:
        return jsonify(ok=False, error='Host no permitido.'), 403
    if request.path.startswith('/api/'):
        origin = request.headers.get('Origin')
        if request.headers.get('Sec-Fetch-Site') in {'cross-site', 'same-site'} or (origin and origin != request.host_url.rstrip('/')):
            return jsonify(ok=False, error='Solo se permiten solicitudes desde VideoFlow.'), 403
        if request.method in {'POST', 'PUT', 'DELETE'} and request.data and not request.is_json:
            return jsonify(ok=False, error='Se requiere JSON.'), 415


@app.after_request
def add_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/")
def index():
    return render_template("index.html", platforms=PLATFORMS)


@app.get("/api/system")
def api_system():
    try:
        ytdlp_version = yt_dlp.version.__version__
    except Exception:
        ytdlp_version = "desconocida"
    return jsonify(
        {
            "ok": True,
            "app": "VideoFlow Local",
            "version": APP_VERSION,
            "ffmpeg": bool(find_tool("ffmpeg")),
            "ffprobe": bool(find_tool("ffprobe")),
            "deno": bool(find_tool("deno")),
            "yt_dlp": ytdlp_version,
            "platform": os.name,
        }
    )


def format_size(item: dict[str, Any]) -> int:
    return int(item.get("filesize") or item.get("filesize_approx") or 0)


def estimate_video_options(info: dict[str, Any], source: str = "YouTube") -> list[dict[str, Any]]:
    formats = info.get("formats") or []
    targets = [144, 240, 360, 480, 720, 1080, 1440, 2160, 4320]
    video_formats = [
        f
        for f in formats
        if f.get("vcodec") not in {None, "none"} and int(f.get("height") or 0) > 0
    ]
    audio_formats = [
        f
        for f in formats
        if f.get("acodec") not in {None, "none"} and f.get("vcodec") == "none"
    ]
    max_height = max((int(f.get("height") or 0) for f in video_formats), default=0)
    best_audio_size = max((format_size(f) for f in audio_formats), default=0)
    options: list[dict[str, Any]] = []
    seen_actual: set[int] = set()

    if source in EXACT_VIDEO_HEIGHTS:
        for height in sorted({int(f.get("height") or 0) for f in video_formats}):
            selected = max(
                (f for f in video_formats if int(f.get("height") or 0) == height),
                key=lambda f: (float(f.get("tbr") or 0), format_size(f)),
            )
            size = format_size(selected)
            if selected.get("acodec") in {None, "none"}:
                size += best_audio_size
            width = int(selected.get("width") or 0)
            options.append({
                "value": str(height),
                "label": f"{width} × {height}" if width else f"{height}p",
                "estimated_size": size,
                "estimated_size_human": human_bytes(size),
                "actual_height": height,
            })
        return options or [{
            "value": "0", "label": "Mejor disponible", "estimated_size": 0,
            "estimated_size_human": "—", "actual_height": 0,
        }]

    for target in targets:
        if target > max_height:
            continue
        candidates = [f for f in video_formats if int(f.get("height") or 0) <= target]
        if not candidates:
            continue
        selected = max(
            candidates,
            key=lambda f: (
                int(f.get("height") or 0),
                float(f.get("tbr") or 0),
                format_size(f),
            ),
        )
        actual = int(selected.get("height") or target)
        if actual in seen_actual and target != actual:
            continue
        seen_actual.add(actual)
        size = format_size(selected)
        if selected.get("acodec") in {None, "none"}:
            size += best_audio_size
        options.append(
            {
                "value": str(target),
                "label": ("8K (4320p)" if target == 4320 else "2K (1440p)" if target == 1440 else "4K (2160p)" if target == 2160 else f"{target}p") + (f" · {selected.get('fps'):g} fps" if selected.get('fps') else '') + (f" · {selected['dynamic_range']}" if selected.get('dynamic_range') not in (None, 'SDR') else ''),
                "estimated_size": size,
                "estimated_size_human": human_bytes(size),
                "actual_height": actual,
            }
        )
    if not options:
        options.append(
            {
                "value": "360",
                "label": "360p",
                "estimated_size": 0,
                "estimated_size_human": "—",
                "actual_height": 0,
            }
        )
    return options


@app.post("/api/analyze")
def api_analyze():
    payload = request.get_json(silent=True) or {}
    url = str(payload.get("url") or "").strip()
    source = source_for_url(url)
    if not source:
        return jsonify({"ok": False, "error": "Pega un enlace válido de una de las plataformas disponibles."}), 400

    try:
        browser = str(payload.get("browser") or "")
        opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "socket_timeout": 25,
            **ydl_environment(source, browser),
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        if not info:
            raise RuntimeError("No se pudo leer la información del video.")
        playlist = "entries" in info
        info = video_from_result(info)
        if not info:
            raise RuntimeError("No se encontró un video válido en el enlace.")
        if source in SINGLE_VIDEO_POSTS and not any(
            item.get("vcodec") != "none" and (item.get("vcodec") or item.get("ext") in {"mp4", "webm", "mov", "mkv"})
            for item in info.get("formats") or ()
        ):
            raise RuntimeError("Esta publicación no contiene un video disponible.")
        video_url = str(info.get("webpage_url") or url)
        if source in SINGLE_VIDEO_POSTS and (playlist or source_for_url(video_url) != source):
            video_url = url

        duration = int(info.get("duration") or 0)
        audio_options = []
        for bitrate in (128, 192, 320):
            estimated = int(duration * bitrate * 1000 / 8 * 1.03) if duration else 0
            audio_options.append(
                {
                    "value": str(bitrate),
                    "label": f"{bitrate} kbps",
                    "estimated_size": estimated,
                    "estimated_size_human": human_bytes(estimated),
                }
            )

        result = {
            "id": str(info.get("id") or "video"),
            "url": video_url,
            "original_url": url,
            "title": str(info.get("title") or f"Video de {source}"),
            "thumbnail": str(info.get("thumbnail") or ""),
            "duration": duration,
            "duration_human": human_duration(duration),
            "uploader": str(info.get("uploader") or info.get("channel") or source),
            "source": source,
            "view_count": int(info.get("view_count") or 0),
            "video_options": estimate_video_options(info, source),
            "audio_options": audio_options,
            "audio_tracks": available_tracks(info.get('formats') or []),
            "browser": browser if source == "YouTube" or source in BROWSER_SESSION_SITES else "",
            "source_audio_size": max((format_size(f) for f in (info.get("formats") or []) if f.get("acodec") not in {None, "none"} and f.get("vcodec") == "none"), default=0),
        }
        return jsonify({"ok": True, "video": result})
    except Exception as exc:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": describe_error(exc, source),
                }
            ),
            422,
        )


@app.post("/api/downloads")
def api_add_download():
    payload = request.get_json(silent=True) or {}
    required = ("url", "format", "quality", "folder")
    if any(not payload.get(key) for key in required):
        return jsonify({"ok": False, "error": "Faltan datos de la descarga."}), 400
    source = source_for_url(str(payload["url"]))
    if not source:
        return jsonify({"ok": False, "error": "Pega un enlace válido de una de las plataformas disponibles."}), 400
    original_url = str(payload.get("original_url") or payload["url"]).strip()
    if source_for_url(original_url) != source:
        return jsonify({"ok": False, "error": "El enlace original debe pertenecer a la misma plataforma."}), 400
    payload["original_url"] = original_url
    mode = str(payload.get("mode") or ("audio" if payload["format"] in {"mp3", "m4a", "wav", "flac", "ogg"} else "video_audio"))
    payload["mode"] = mode
    allowed_formats = {
        "video_audio": {"mp4", "mkv", "webm", "vob", "mov", "avi"},
        "video_only": {"mp4", "mkv", "webm", "mov", "avi"},
        "audio": {"mp3", "m4a", "wav", "flac", "ogg"},
    }
    if mode not in allowed_formats or payload["format"] not in allowed_formats[mode]:
        return jsonify({"ok": False, "error": "Formato no válido."}), 400
    try:
        quality = int(payload["quality"])
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Calidad no válida."}), 400
    if mode == "audio" and quality not in ({128, 192, 320} if payload["format"] in {'mp3', 'ogg'} else {0}):
        return jsonify({"ok": False, "error": "Calidad de audio no válida."}), 400
    valid_video_quality = (
        0 <= quality <= 4320
        if source in EXACT_VIDEO_HEIGHTS else quality in {0, 144, 240, 360, 480, 720, 1080, 1440, 2160, 4320}
    )
    if mode != "audio" and not valid_video_quality:
        return jsonify({"ok": False, "error": "Calidad de video no válida."}), 400

    try:
        if payload.get('direct') is True:
            from yt_dlp.extractor.youtube import YoutubeIE

            video_id = YoutubeIE.get_temp_id(str(payload['url']).strip()) if source == 'YouTube' else None
            if not video_id:
                raise ValueError('Pega un enlace de video de YouTube. Para listas y canales, usa su apartado.')
            payload.update(url=f'https://www.youtube.com/watch?v={video_id}', video_id=video_id,
                           title=f'YouTube · {video_id}')
        if source == 'YouTube':
            payload['browser'] = validate_youtube_session(payload.get('browser') or '')
        payload['advanced'] = validate_options(payload)
        folder = Path(str(payload["folder"])).expanduser().resolve()
        folder.mkdir(parents=True, exist_ok=True)
        payload["folder"] = str(folder)
        if payload.get("save_path"):
            raw_target = Path(str(payload["save_path"])).expanduser()
            if not raw_target.is_absolute():
                raise ValueError("La ruta de Guardar como debe ser absoluta.")
            target = raw_target.resolve()
            if target.parent != folder:
                raise ValueError("La ruta de Guardar como no coincide con la carpeta de destino.")
            if target.suffix.lower() != f".{payload['format']}":
                raise ValueError("La extensión del archivo debe coincidir con el formato elegido.")
            if target.exists() and payload.get("overwrite") is not True:
                raise FileExistsError("Ese archivo ya existe. Elígelo otra vez con Guardar como para confirmar el reemplazo.")
            payload["save_path"] = str(target)
        settings_store.remember_folder(source, str(folder))
        task = download_manager.add(payload)
        return jsonify({"ok": True, "download": task.as_dict()}), 201
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.get("/api/downloads")
def api_downloads():
    return jsonify({"ok": True, "downloads": download_manager.list()})


@app.post("/api/downloads/<task_id>/<action>")
def api_download_action(task_id: str, action: str):
    try:
        if action == "pause":
            task = download_manager.pause(task_id)
        elif action == "resume":
            data = request.get_json(silent=True)
            task = download_manager.resume(task_id, data.get('browser', '') if isinstance(data, dict) else '')
        elif action == "cancel":
            task = download_manager.cancel(task_id)
        elif action == "retry":
            task = download_manager.retry(task_id)
        else:
            return jsonify({"ok": False, "error": "Acción no válida."}), 404
        return jsonify({"ok": True, "download": task.as_dict()})
    except KeyError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409


@app.delete("/api/downloads/<task_id>")
def api_delete_download(task_id: str):
    try:
        download_manager.delete(task_id)
        return jsonify({"ok": True})
    except KeyError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409


@app.get('/api/removed-downloads')
def api_removed_downloads():
    return jsonify(ok=True, downloads=download_manager.removed_list(),
                   retention_days=download_manager.removed.retention_days)


@app.post('/api/removed-downloads/<task_id>/restore')
def api_restore_download(task_id):
    try:
        return jsonify(ok=True, download=download_manager.restore(task_id).as_dict())
    except KeyError as exc:
        return jsonify(ok=False, error=str(exc)), 404
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 409


@app.post('/api/removed-downloads/restore-all')
def api_restore_all_downloads():
    restored, skipped = download_manager.restore_all()
    return jsonify(ok=True, restored=[{'id': task.id, 'status': task.status} for task in restored],
                   restored_count=len(restored), skipped_count=skipped)


@app.delete('/api/removed-downloads/<task_id>')
def api_forget_removed_download(task_id):
    try:
        download_manager.removed.delete(task_id)
        return jsonify(ok=True)
    except KeyError as exc:
        return jsonify(ok=False, error=str(exc)), 404


@app.delete('/api/removed-downloads')
def api_clear_removed_downloads():
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict) or payload.get('confirmed') is not True:
        return jsonify(ok=False, error='Confirma que deseas vaciar los registros temporales.'), 400
    return jsonify(ok=True, cleared_count=download_manager.clear_removed())


@app.get("/api/history")
def api_history():
    return jsonify({"ok": True, "history": history_store.list()})


@app.delete("/api/history")
def api_clear_history():
    history_store.clear()
    return jsonify({"ok": True})


@app.get("/api/settings")
def api_get_settings():
    return jsonify({"ok": True, "settings": settings_store.load()})


@app.put("/api/settings")
def api_update_settings():
    payload = request.get_json(silent=True) or {}
    allowed: dict[str, Any] = {}
    if "sounds" in payload:
        sounds = payload["sounds"]
        if not isinstance(sounds, dict) or any(key not in DEFAULT_SETTINGS["sounds"] or type(value) is not bool for key, value in sounds.items()):
            return jsonify(ok=False, error="Selecciona un ajuste de sonido válido."), 400
        allowed["sounds"] = sounds
    if 'language' in payload:
        if not isinstance(payload['language'], str) or payload['language'] not in LANGUAGES:
            return jsonify(ok=False, error='Selecciona un idioma disponible.'), 400
        allowed['language'] = payload['language']
    if 'removed_retention_days' in payload:
        days = payload['removed_retention_days']
        if type(days) is not int or days not in RETENTION_OPTIONS:
            return jsonify(ok=False, error='Selecciona 7, 15 o 30 días de conservación.'), 400
        allowed['removed_retention_days'] = days
    if 'compression_folder' in payload:
        folder = Path(str(payload['compression_folder'])).expanduser().resolve()
        if not folder.is_dir():
            return jsonify(ok=False, error='Selecciona una carpeta existente para los videos comprimidos.'), 400
        allowed['compression_folder'] = str(folder)
    if 'video_conversion_folder' in payload:
        folder = Path(str(payload['video_conversion_folder'])).expanduser().resolve()
        if not folder.is_dir():
            return jsonify(ok=False, error='Selecciona una carpeta existente para el video.'), 400
        allowed['video_conversion_folder'] = str(folder)
    if 'separation_folder' in payload:
        folder = Path(str(payload['separation_folder'])).expanduser().resolve()
        if not folder.is_dir():
            return jsonify(ok=False, error='Selecciona una carpeta existente para las pistas.'), 400
        allowed['separation_folder'] = str(folder)
    if "conversion_folder" in payload:
        folder = Path(str(payload["conversion_folder"])).expanduser().resolve()
        if not folder.is_dir():
            return jsonify(ok=False, error="Selecciona una carpeta existente para el audio."), 400
        allowed["conversion_folder"] = str(folder)
    if "default_folder" in payload:
        folder = Path(str(payload["default_folder"])).expanduser().resolve()
        folder.mkdir(parents=True, exist_ok=True)
        allowed["default_folder"] = str(folder)
    if "platform_folders" in payload:
        if not isinstance(payload["platform_folders"], dict):
            return jsonify({"ok": False, "error": "Los destinos por plataforma no son válidos."}), 400
        folders = {}
        for source_key in PLATFORMS:
            if source_key in payload["platform_folders"]:
                raw_folder = payload["platform_folders"][source_key]
                if not isinstance(raw_folder, str) or not raw_folder.strip():
                    return jsonify({"ok": False, "error": "El destino no puede estar vacío."}), 400
                folder = Path(raw_folder).expanduser().resolve()
                folder.mkdir(parents=True, exist_ok=True)
                folders[source_key] = str(folder)
        allowed["platform_folders"] = folders
    if payload.get("default_format") in {"mp4", "mkv", "webm", "vob", "mov", "avi", "mp3", "m4a", "wav", "flac", "ogg"}:
        allowed["default_format"] = payload["default_format"]
    if str(payload.get("default_video_quality")) in {
        "0", "144", "240", "360", "480", "720", "1080", "1440", "2160", "4320"
    }:
        allowed["default_video_quality"] = str(payload["default_video_quality"])
    if str(payload.get("default_audio_quality")) in {"128", "192", "320"}:
        allowed["default_audio_quality"] = str(payload["default_audio_quality"])
    if 'theme' in payload:
        if payload['theme'] not in ('light', 'dark', 'system'):
            return jsonify(ok=False, error='Selecciona un modo de apariencia válido.'), 400
        allowed['theme'] = payload['theme']
    if 'appearance' in payload:
        try:
            allowed['appearance'] = normalize_appearance(payload['appearance'], strict=True)
        except ValueError as exc:
            return jsonify(ok=False, error=str(exc)), 400
    if "notifications" in payload:
        allowed["notifications"] = bool(payload["notifications"])
    if "welcome_seen" in payload:
        allowed["welcome_seen"] = bool(payload["welcome_seen"])
    if "max_concurrent" in payload:
        try:
            value = int(payload['max_concurrent'])
            if value < 0:
                raise ValueError()
            allowed['max_concurrent'] = value
        except (TypeError, ValueError, OverflowError):
            return jsonify(ok=False, error='Usa un número entero: 0 inicia todos los trabajos.'), 400
    for key in ('background_mode', 'keep_awake'):
        if key in payload:
            allowed[key] = payload[key] is True

    if 'youtube_connection' in payload:
        if not isinstance(payload['youtube_connection'], str) or payload['youtube_connection'] not in CONNECTION_MODES:
            return jsonify(ok=False, error='Selecciona una conexión de YouTube válida.'), 400
        allowed['youtube_connection'] = payload['youtube_connection']

    for key, maximum in (("rate_limit_kbps", 102400), ("retry_count", 20)):
        if key in payload:
            try:
                value = int(payload[key])
                if value < 0 or value > maximum:
                    raise ValueError()
                allowed[key] = value
            except (ValueError, TypeError):
                return jsonify(ok=False, error="Valor de configuración fuera de rango."), 400
    updated = settings_store.update(allowed)
    if 'removed_retention_days' in allowed:
        download_manager.removed.set_retention(updated['removed_retention_days'])
    download_manager.notify_settings_changed()
    if 'language' in allowed:
        from desktop_runtime import runtime
        runtime.refresh_language()
    return jsonify({"ok": True, "settings": updated})


@app.post("/api/select-folder")
def api_select_folder():
    if os.name != "nt":
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "El selector nativo de carpeta está preparado para Windows.",
                }
            ),
            501,
        )
    payload = request.get_json(silent=True) or {}
    initial = str(payload.get("initial") or settings_store.load()["default_folder"])
    try:
        from desktop_dialogs import choose
        selected = choose('FOLDER', initial)
        if not selected:
            return jsonify(ok=True, cancelled=True)
        return jsonify(ok=True, path=str(Path(selected[0]).resolve()))
    except Exception as exc:
        return jsonify(ok=False, error=f"No se pudo abrir el selector: {exc}"), 500


@app.post("/api/save-path")
def api_save_path():
    if os.name != "nt":
        return jsonify({"ok": False, "error": "Guardar como está preparado para Windows."}), 501
    payload = request.get_json(silent=True) or {}
    source_key = str(payload.get("source") or "YouTube").lower()
    if source_key not in PLATFORMS:
        return jsonify({"ok": False, "error": "Plataforma no válida."}), 400
    output_format = str(payload.get("format") or "").lower()
    if output_format not in {"mp4", "mkv", "webm", "vob", "mov", "avi", "mp3", "m4a", "wav", "flac", "ogg"}:
        return jsonify({"ok": False, "error": "Formato no válido."}), 400
    initial = Path(str(payload.get("initial") or settings_store.folder_for(source_key))).expanduser().resolve()
    if not initial.is_dir():
        initial = Path(settings_store.folder_for(source_key))
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(payload.get("title") or "Video"))
    title = title.strip(" .")[:110].rstrip(" .") or "Video"
    try:
        from desktop_dialogs import save_audio
        target = save_audio(str(initial), f"{title}.{output_format}", output_format)
        if target is None:
            return jsonify(ok=True, cancelled=True)
        settings_store.remember_folder(source_key, str(target.parent))
        return jsonify({
            "ok": True, "path": str(target), "folder": str(target.parent),
            "source": PLATFORMS[source_key].name,
            "overwrite": target.exists(),
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": f"No se pudo elegir el archivo: {exc}"}), 500


@app.post("/api/open-path")
def api_open_path():
    payload = request.get_json(silent=True) or {}
    raw_path = str(payload.get("path") or "")
    if not raw_path:
        return jsonify({"ok": False, "error": "Ruta vacía."}), 400
    try:
        path = Path(raw_path).expanduser().resolve()
        if os.name == "nt":
            if path.is_file():
                from desktop_shell import reveal_file
                reveal_file(path)
            elif path.is_dir():
                os.startfile(str(path))  # type: ignore[attr-defined]
            else:
                raise FileNotFoundError("La ruta ya no existe.")
        else:
            subprocess.Popen(["xdg-open", str(path if path.is_dir() else path.parent)])
        return jsonify({"ok": True})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


from local_audio import register as register_local_audio
register_local_audio(app, settings_store, download_manager, find_tool)
from audio_separation import register as register_separation
register_separation(app, settings_store, download_manager, find_tool)
from video_conversion import register as register_video_conversion
from youtube_session import register as register_youtube_session
register_youtube_session(app)
register_video_conversion(app, settings_store, download_manager, find_tool)
from video_compression import register as register_video_compression
register_video_compression(app, settings_store, download_manager, find_tool)


from collections_download import register as register_collections
collection_jobs = register_collections(app, download_manager, settings_store, ydl_environment, source_for_url, describe_error)


from vault import register as register_vault
private_vault = register_vault(app, DATA_DIR)
from media_tools import register as register_media_tools
register_media_tools(app, download_manager, settings_store)
register_gallery(app, history_store, PLATFORMS, find_tool, human_duration)
from wallpapers import register as register_wallpapers
register_wallpapers(app, settings_store)
ffmpeg_updates = register_ffmpeg_updates(app, find_tool, FFMPEG_RUNTIME)


if __name__ == "__main__":
    import sys

    # Reuse this module rather than creating a second download queue on import.
    sys.modules["app"] = sys.modules[__name__]
    from launcher import main

    main()
