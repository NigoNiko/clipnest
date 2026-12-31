"""ClipNest: a local Windows clipboard shelf."""
from __future__ import annotations

import ctypes
import ctypes.wintypes
import base64
import hashlib
import ipaddress
import socket
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import textwrap
import zlib
from functools import lru_cache
from pathlib import Path
from html.parser import HTMLParser
from urllib.parse import urlparse, urljoin
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen
from urllib.error import HTTPError

from sqlcipher3 import dbapi2 as sqlite3

if os.name == "nt":
    import winreg

from PySide6.QtCore import Qt, QBuffer, QByteArray, QIODevice, QMimeData, QTimer, Signal, QObject, QPoint, QPointF, QRectF, QSize, QEvent, QEventLoop, QPropertyAnimation, QEasingCurve, QUrl, QLocale, QTranslator
from PySide6.QtGui import QAction, QColor, QCursor, QDesktopServices, QDrag, QFont, QFontMetrics, QGuiApplication, QIcon, QImage, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QRegion, QKeySequence, QShortcut, QTextDocument, QTextLayout
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFileDialog, QFrame, QHBoxLayout,
    QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea, QSpacerItem, QStackedWidget, QKeySequenceEdit,
    QSizePolicy, QSystemTrayIcon, QTextEdit, QVBoxLayout, QWidget,
)
from localization import tr, set_language, language
from live_blur import LiveBlurHost


APP = "ClipNest"
VERSION = "1.01.0"
# A portable preview uses its own storage, single-instance server and summon hotkey.
PREVIEW = ("--preview" in sys.argv or Path(sys.executable).stem.lower() == "clipnestpreview"
           or (getattr(sys, "frozen", False) and Path(__file__).with_name("preview.marker").is_file()))
if PREVIEW:
    APP = "ClipNestPreview"
if __name__ == "__main__":
    sys.modules.setdefault("clipnest", sys.modules[__name__])
GITHUB_REPO = "NigoNiko/clipnest"
GITHUB_URL = f"https://github.com/{GITHUB_REPO}"
GITHUB_API = f"https://api.github.com/repos/{GITHUB_REPO}"
DEFAULT_ACCENT = "#3679d8"
BOARD_RAINBOW = (
    ("红色", "#e55454"), ("橙色", "#ee8b39"), ("黄色", "#d5b034"),
    ("绿色", "#43aa69"), ("青色", "#28a9bb"), ("蓝色", "#4d78dc"),
    ("紫色", "#9868c9"),
)
BOARD_COLORS = tuple(color for _, color in BOARD_RAINBOW)
DEFAULT_DATA_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / APP
CONFIG_PATH = DEFAULT_DATA_DIR / "config.json"
DB_PATH = DEFAULT_DATA_DIR / "clipnest.db"
SQLITE_HEADER = b"SQLite format 3\0"
UPDATE_DIR = DEFAULT_DATA_DIR / "updates"
MAX_TEXT = 2_000_000
MAX_IMAGE = 12_000_000
MAX_MIME = 32_000_000
DEFAULT_HOTKEY = "Ctrl+Alt+Y" if PREVIEW else "Ctrl+Alt+Q"
PAUSE_HOTKEY = "Ctrl+Shift+Y" if PREVIEW else "Ctrl+Shift+C"
APPEARANCE_MODES = (("默认", "default"), ("黑暗模式", "dark"), ("跟随系统", "system"))
ACRYLIC_OPACITIES = (("透明", 54), ("默认", 70), ("不透明", 90))
# Keep the native HWND flush with the panel. The software backdrop below is
# clipped by the same painter path as the visible rounded surface.
SHELF_SHADOW_MARGIN = 0
STARTUP_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
KIND_NAMES = {"text": "文本", "markdown": "Markdown", "link": "链接", "code": "代码", "color": "颜色", "image": "图片", "files": "文件"}
CARD_PALETTE = {
    # Each pair is (preview surface, type-label tint); first light, then dark.
    "text": (("#d3d8df", "#eaedf1"), ("#35373b", "#4d4f53")),
    "markdown": (("#eaf1f8", "#83a8c7"), ("#1c2934", "#0b1925")),
    "link": (("#e5f3ec", "#70b692"), ("#1c382f", "#0c241c")),
    "code": (("#1b1d22", "#090b10"), ("#1b1d21", "#090b10")),
    "color": (("#efeaf4", "#a47bb9"), ("#2c2533", "#1b1423")),
    "image": (("#f6e8eb", "#c47b91"), ("#2a2027", "#1b1018")),
    "files": (("#f6efdf", "#b18e53"), ("#302a21", "#1c160e")),
}
FILE_ICON_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2])) / "assets" / "file-icons"
CARD_WIDTH = 188
CARD_HEIGHT = 168
CARD_GAP = 14


def card_width_for_work_area(logical_width: int) -> int:
    if logical_width >= 2800:
        return 220
    if logical_width >= 2200:
        return 204
    return 188


SOURCE_NAMES = {
    "weixin.exe": "微信", "wechat.exe": "微信", "wxwork.exe": "企业微信",
    "chrome.exe": "Chrome 浏览器", "msedge.exe": "Edge 浏览器", "firefox.exe": "Firefox 浏览器",
    "excel.exe": "Excel", "winword.exe": "Word", "powerpnt.exe": "PowerPoint",
    "et.exe": "WPS 表格", "wps.exe": "WPS", "wpp.exe": "WPS 演示",
    "code.exe": "VS Code", "explorer.exe": "文件资源管理器", "photos.exe": "照片",
    "chatgpt.exe": "ChatGPT", "qq.exe": "QQ", "dingtalk.exe": "钉钉", "feishu.exe": "飞书",
    "notepad.exe": "记事本", "notepad++.exe": "Notepad++", "figma.exe": "Figma",
    "outlook.exe": "Outlook", "acrobat.exe": "Adobe Acrobat", "sogouexplorer.exe": "搜狗浏览器",
}


def friendly_source(source: str) -> str:
    if not source:
        return tr("剪贴板")
    name = Path(source).name
    return tr(SOURCE_NAMES.get(name.lower(), re.sub(r"[_-]+", " ", Path(name).stem).strip() or "剪贴板"))


def apply_language_choice(choice: str) -> str:
    chosen = set_language(choice)
    QLocale.setDefault(QLocale({"zh_CN": "zh_CN", "zh_TW": "zh_TW", "en": "en_US"}[chosen]))
    app = QApplication.instance()
    if app is not None:
        for translator in getattr(app, "_qt_translators", []):
            app.removeTranslator(translator)
        app._qt_translators = []
        if chosen != "en":
            import PySide6
            translations = Path(PySide6.__file__).parent / "translations"
            for name in (f"qtbase_{chosen}.qm", f"qt_{chosen}.qm"):
                translator = QTranslator(app)
                if translator.load(str(translations / name)):
                    app.installTranslator(translator)
                    app._qt_translators.append(translator)
    return chosen


def release_notes_for_language(body: str) -> str:
    """Select a localized section when a Release contains several languages."""
    sections = re.split(r"(?m)^## (简体中文|繁體中文|English)\s*$", body or "")
    if len(sections) < 3:
        return body or tr("此版本没有发布说明。")
    wanted = {"zh_CN": "简体中文", "zh_TW": "繁體中文", "en": "English"}[language()]
    for position in range(1, len(sections) - 1, 2):
        if sections[position] == wanted:
            selected = sections[position + 1].strip()
            selected = re.sub(r"(?m)^### (.+)$", r"\1", selected)
            return re.sub(r"(?m)^[-*] ", "• ", selected)
    return body or tr("此版本没有发布说明。")


def rainbow_board_color(value: str) -> str:
    """Map existing free-form board colors to the fixed seven-color palette."""
    value = (value or "").lower()
    if value in BOARD_COLORS:
        return value
    original = QColor(value)
    if not original.isValid() or original.hue() < 0:
        return BOARD_COLORS[5]
    hue = original.hue()
    return min(BOARD_COLORS, key=lambda candidate: min(
        abs(QColor(candidate).hue() - hue), 360 - abs(QColor(candidate).hue() - hue)))


def version_parts(value: str) -> tuple[int, int, int] | None:
    match = re.fullmatch(r"v?(\d+)\.(\d{2})(?:\.(\d+))?", value.strip(), re.IGNORECASE)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)


def _protect_local_key(value: bytes, decrypt: bool = False) -> bytes:
    class DataBlob(ctypes.Structure):
        _fields_ = [("size", ctypes.wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_byte))]

    source = ctypes.create_string_buffer(value)
    input_blob = DataBlob(len(value), ctypes.cast(source, ctypes.POINTER(ctypes.c_byte)))
    output_blob = DataBlob()
    crypt32 = ctypes.windll.crypt32
    function = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    flags = 0x1  # CRYPTPROTECT_UI_FORBIDDEN
    arguments = (ctypes.byref(input_blob), None, None, None, None, flags, ctypes.byref(output_blob))
    if not function(*arguments):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(output_blob.data, output_blob.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(output_blob.data, ctypes.c_void_p))


def store_key_path(path: Path) -> Path:
    return Path(str(path) + ".key")


def save_store_key(path: Path, key: bytes) -> None:
    """Keep the database key beside the database, protected for this Windows user."""
    protected = _protect_local_key(key)
    staging = Path(str(path) + ".new")
    try:
        staging.write_bytes(protected)
        os.replace(staging, path)
    finally:
        staging.unlink(missing_ok=True)


def load_store_key(path: Path) -> bytes:
    key_file = store_key_path(path)
    if key_file.exists():
        key = _protect_local_key(key_file.read_bytes(), decrypt=True)
        if len(key) != 32:
            raise ValueError(tr("剪贴板数据库密钥无效，无法打开记录。"))
        return key
    if path.exists() and path.stat().st_size:
        with path.open("rb") as stream:
            if stream.read(16) != SQLITE_HEADER:
                raise RuntimeError(tr("数据库已加密，但找不到对应的密钥文件。请恢复原有的 .key 文件。"))
    key = os.urandom(32)
    save_store_key(key_file, key)
    return key


def set_database_key(connection, key: bytes) -> None:
    connection.execute(f"PRAGMA key = \"x'{key.hex()}'\"")
    if not connection.execute("PRAGMA cipher_version").fetchone():
        raise RuntimeError(tr("当前 SQLite 不支持数据库加密。"))


def encrypt_legacy_store(path: Path, key: bytes) -> None:
    """Convert a plaintext SQLite database without keeping a plaintext backup."""
    staging = Path(str(path) + ".encrypted-migrating")
    if staging.exists():
        raise FileExistsError(f"{tr('加密迁移临时文件已存在：')}{staging}")
    source = sqlite3.connect(path)
    try:
        if source.execute("PRAGMA integrity_check").fetchall()[0][0] != "ok":
            raise RuntimeError(tr("原数据库校验未通过，未进行加密迁移。"))
        source.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        if source.execute("PRAGMA journal_mode=DELETE").fetchall()[0][0].lower() != "delete":
            raise RuntimeError(tr("无法关闭原数据库的写入日志，未进行加密迁移。"))
        escaped = str(staging).replace("'", "''")
        source.execute(f"ATTACH DATABASE '{escaped}' AS encrypted KEY \"x'{key.hex()}'\"")
        try:
            source.execute("SELECT sqlcipher_export('encrypted')").fetchall()
        finally:
            source.execute("DETACH DATABASE encrypted")
        check = sqlite3.connect(staging)
        try:
            set_database_key(check, key)
            if check.execute("PRAGMA integrity_check").fetchall()[0][0] != "ok":
                raise RuntimeError(tr("加密后的数据库校验未通过，原记录保持不变。"))
            old_count = source.execute("SELECT COUNT(*) FROM clips").fetchall()[0][0]
            new_count = check.execute("SELECT COUNT(*) FROM clips").fetchall()[0][0]
            if old_count != new_count:
                raise RuntimeError(tr("加密后的记录数量不一致，原记录保持不变。"))
        finally:
            check.close()
    except Exception:
        source.close()
        staging.unlink(missing_ok=True)
        raise
    source.close()
    os.replace(staging, path)
    for suffix in ("-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)


class GithubRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        target = urlparse(newurl)
        host = (target.hostname or "").lower()
        if target.scheme != "https" or not (
            host == "github.com" or host.endswith(".github.com")
            or host == "githubusercontent.com" or host.endswith(".githubusercontent.com")
        ):
            raise RuntimeError(tr("更新下载跳转到了非 GitHub 地址，已停止下载。"))
        return super().redirect_request(request, fp, code, msg, headers, newurl)


def github_request(url: str, accept: str = "application/vnd.github+json"):
    headers = {"Accept": accept, "User-Agent": f"ClipNest/{VERSION}",
               "X-GitHub-Api-Version": "2022-11-28"}
    return build_opener(GithubRedirect()).open(Request(url, headers=headers), timeout=20)


def latest_github_release() -> dict:
    try:
        with github_request(f"{GITHUB_API}/releases/latest") as response:
            release = json.load(response)
    except HTTPError as error:
        if error.code == 404:
            raise RuntimeError(tr("暂时无法读取公开版本。请稍后重试或访问 GitHub 发布页。")) from error
        raise RuntimeError(f"{tr('GitHub 返回 HTTP ')}{error.code}。") from error
    version = version_parts(str(release.get("tag_name", "")))
    if version is None:
        raise RuntimeError(tr("GitHub 最新发布的版本号格式无效。"))
    release["parsed_version"] = version
    return release


def matching_installer(release: dict) -> dict:
    tag = str(release.get("tag_name", ""))
    if version_parts(tag) is None:
        raise RuntimeError(tr("GitHub 发布版本号格式无效。"))
    filename = f"ClipNest-{tag.removeprefix('v').removeprefix('V')}-Setup-x64.exe"
    for asset in release.get("assets", []):
        if asset.get("name") == filename and isinstance(asset.get("id"), int):
            if asset.get("size", 0) > 200_000_000:
                raise RuntimeError(tr("安装包超过预期大小，已停止下载。"))
            return asset
    raise RuntimeError(f"{tr('GitHub 发布版本缺少安装包 ')}{filename}。")


def clear_update_cache() -> None:
    if not UPDATE_DIR.exists():
        return
    for candidate in UPDATE_DIR.iterdir():
        if candidate.is_file() and re.fullmatch(r"ClipNest-\d+\.\d{2}(?:\.\d+)?-Setup-x64\.exe(?:\.part)?", candidate.name):
            try:
                candidate.unlink()
            except OSError:
                pass


def download_update(release: dict, progress=None) -> Path:
    asset = matching_installer(release)
    digest = asset.get("digest", "")
    if not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest):
        raise RuntimeError(tr("GitHub 没有提供安装包的 SHA-256 校验值，已停止更新。"))
    clear_update_cache()
    UPDATE_DIR.mkdir(parents=True, exist_ok=True)
    destination = UPDATE_DIR / asset["name"]
    temporary = destination.with_suffix(destination.suffix + ".part")
    url = f"{GITHUB_API}/releases/assets/{asset['id']}"
    hasher = hashlib.sha256()
    expected_size = int(asset.get("size") or 0)
    if progress:
        progress(0, expected_size)
    try:
        with github_request(url, "application/octet-stream") as response, temporary.open("wb") as output:
            if "json" in response.headers.get("Content-Type", "").lower():
                raise RuntimeError(tr("GitHub 返回了发布信息而非安装包。"))
            size = 0
            while chunk := response.read(1024 * 1024):
                size += len(chunk)
                if size > 200_000_000:
                    raise RuntimeError(tr("安装包超过预期大小，已停止下载。"))
                hasher.update(chunk)
                output.write(chunk)
                if progress:
                    progress(size, expected_size)
        if size != asset.get("size") or hasher.hexdigest().lower() != digest[7:].lower():
            raise RuntimeError(tr("安装包完整性校验失败，已停止更新。"))
        os.replace(temporary, destination)
        return destination
    finally:
        temporary.unlink(missing_ok=True)


def file_kind(path: str) -> tuple[str, str, str]:
    if path and Path(path).is_dir():
        return tr("文件夹"), "folder", "#e9b348"
    extension = Path(path).suffix.lower()
    groups = (
        ({".xlsx", ".xls", ".xlsm", ".xlsb", ".csv", ".ods"}, tr("Excel 表格"), "excel", "#00ae68"),
        ({".docx", ".doc", ".docm", ".odt", ".rtf"}, tr("Word 文档"), "word", "#418bf7"),
        ({".pptx", ".ppt", ".pptm", ".odp"}, tr("PowerPoint 演示"), "powerpoint", "#f46b34"),
        ({".pdf"}, tr("PDF 文档"), "pdf", "#e94449"),
        ({".txt", ".md", ".log"}, tr("文本文档"), "text", "#7892aa"),
        ({".zip", ".7z", ".rar", ".tar", ".gz"}, tr("压缩文件"), "archive", "#c7d1da"),
        ({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"}, tr("图片文件"), "photo", "#29bba4"),
        ({".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg"}, tr("音频文件"), "audio", "#f9b51e"),
        ({".mp4", ".mov", ".mkv", ".avi", ".wmv", ".webm"}, tr("视频文件"), "video", "#4059e8"),
    )
    for extensions, label, name, color in groups:
        if extension in extensions: return label, name, color
    return tr("文件"), "generic", "#424242"


def file_type_icon(path: str, count: int = 1, compact: bool = False) -> QPixmap:
    """Display the supplied Sketch icon set, with a matching drawn TXT variant."""
    _, name, _ = file_kind(path)
    return _render_file_type_icon(name, count, compact)


@lru_cache(maxsize=64)
def _render_file_type_icon(name: str, count: int, compact: bool = False) -> QPixmap:
    source = QPixmap(str(FILE_ICON_DIR / f"{name}.png"))
    if source.isNull():
        source = QPixmap(str(FILE_ICON_DIR / "generic.png"))
    canvas_height = 66 if compact else 100
    pix = QPixmap(300, canvas_height * 2); pix.setDevicePixelRatio(2); pix.fill(Qt.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.Antialiasing)
    if source.isNull():
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#424242"))
        painter.drawRoundedRect(QRectF(51, 4, 48, 58) if compact else QRectF(43, 7, 75, 86), 12, 12)
    else:
        # Reserve the line below the icon for the filename on file cards.
        icon = source.scaled(96 if compact else 120, 116 if compact else 144,
                             Qt.KeepAspectRatio, Qt.SmoothTransformation)
        icon.setDevicePixelRatio(2)
        width = icon.width() / icon.devicePixelRatio()
        height = icon.height() / icon.devicePixelRatio()
        painter.drawPixmap(QPointF((150 - width) / 2, (canvas_height - height) / 2), icon)
    if count > 1:
        painter.setPen(Qt.NoPen); painter.setBrush(QColor("#425266"))
        badge = QRectF(120, 2, 25, 19) if compact else QRectF(117, 5, 28, 22)
        painter.drawRoundedRect(badge, 8, 8)
        painter.setPen(QColor("#ffffff"))
        font = painter.font(); font.setPixelSize(11 if compact else 12); font.setBold(True); painter.setFont(font)
        painter.drawText(badge, Qt.AlignCenter, str(count))
    painter.end()
    return pix


def display_title(row) -> str:
    title = row["title"]
    keys = row.keys()
    custom = row["user_title"] if "user_title" in keys else None
    if custom:
        return custom
    if row["kind"] == "link":
        return ((row["preview_title"] if "preview_title" in keys else None)
                or (row["clipboard_title"] if "clipboard_title" in keys else None)
                or title)
    if row["kind"] == "image" and title.startswith("图片 · "):
        return tr("图片 · ") + friendly_source(title[5:])
    if row["kind"] == "image" and title == "图片":
        return tr(title)
    if row["kind"] == "text" and title == "文本":
        return tr(title)
    return title


def compact_tooltip(value: str) -> str:
    """Keep long copied names from covering neighboring cards on hover."""
    clean = " ".join(value.split())
    return textwrap.fill(clean, width=36, max_lines=3, placeholder="…", break_long_words=True)


def two_line_elided(value: str, font: QFont, width: int) -> str:
    clean = " ".join(value.split())
    if not clean:
        return ""
    layout = QTextLayout(clean, font)
    layout.beginLayout()
    lines = []
    for _ in range(3):
        line = layout.createLine()
        if not line.isValid():
            break
        line.setLineWidth(max(1, width))
        lines.append(line)
    layout.endLayout()
    if len(lines) < 2:
        return QFontMetrics(font).elidedText(clean, Qt.ElideRight, width)
    utf16 = clean.encode("utf-16-le")
    def slice_units(start: int, end: int) -> str:
        return utf16[start * 2:end * 2].decode("utf-16-le", errors="ignore")
    first = slice_units(lines[0].textStart(), lines[0].textStart() + lines[0].textLength()).rstrip()
    second_start = lines[1].textStart()
    second_end = second_start + lines[1].textLength()
    if second_end < len(utf16) // 2:
        second = QFontMetrics(font).elidedText(slice_units(second_start, len(utf16) // 2).strip(),
                                                Qt.ElideRight, width)
    else:
        second = slice_units(second_start, second_end).strip()
    return first + "\n" + second


def link_icon_tile(pixmap: QPixmap, size: int = 34) -> QPixmap:
    """Fill a rounded, card-like tile with the site's icon at its native proportions."""
    tile = QPixmap(size, size)
    tile.fill(Qt.transparent)
    painter = QPainter(tile)
    painter.setRenderHint(QPainter.Antialiasing)
    bounds = QRectF(0.5, 0.5, size - 1, size - 1)
    shape = QPainterPath()
    shape.addRoundedRect(bounds, 8, 8)
    painter.fillPath(shape, QColor("#ffffff"))
    painter.setClipPath(shape)
    fitted = pixmap.scaled(size, size, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
    x = round((size - fitted.width()) / 2)
    y = round((size - fitted.height()) / 2)
    # A faint silhouette keeps transparent white favicons visible on the white tile.
    silhouette = QPixmap(fitted.size())
    silhouette.fill(Qt.transparent)
    silhouette_painter = QPainter(silhouette)
    silhouette_painter.drawPixmap(0, 0, fitted)
    silhouette_painter.setCompositionMode(QPainter.CompositionMode_SourceIn)
    silhouette_painter.fillRect(silhouette.rect(), QColor(45, 58, 53, 42))
    silhouette_painter.end()
    for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        painter.drawPixmap(x + dx, y + dy, silhouette)
    painter.drawPixmap(x, y, fitted)
    painter.setClipping(False)
    painter.setPen(QPen(QColor("#e2e8e4"), 1))
    painter.setBrush(Qt.NoBrush)
    painter.drawPath(shape)
    painter.end()
    return tile


def link_identity(url: str) -> tuple[str, str, str, str]:
    """Offline link card identity; never request or reveal the copied URL."""
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower().removeprefix("www.")
    path = parsed.path.lower()
    if host == "docs.google.com":
        if path.startswith("/spreadsheets/"): return tr("Google 表格"), host, "▦", "#29a56a"
        if path.startswith("/presentation/"): return tr("Google 幻灯片"), host, "▤", "#e6aa2d"
        return tr("Google 文档"), host, "▤", "#4285f4"
    known = {
        "ark.xiaohongshu.com": (tr("小红书"), "小", "#ed5158"),
        "xiaohongshu.com": (tr("小红书"), "小", "#ed5158"),
        "xhslink.com": (tr("小红书"), "小", "#ed5158"),
        "drive.google.com": (tr("Google 云端硬盘"), "▲", "#34a853"),
        "github.com": ("GitHub", "GH", "#24292f"),
        "youtube.com": ("YouTube", "▶", "#ed3d3d"),
        "youtu.be": ("YouTube", "▶", "#ed3d3d"),
        "figma.com": ("Figma", "F", "#a259ff"),
        "notion.so": ("Notion", "N", "#242424"),
    }
    if host in known:
        name, glyph, color = known[host]
        return name, host, glyph, color
    site = host.split(".")[-2] if len(host.split(".")) >= 2 else host
    glyph = (site[:1] or "↗").upper()
    return host or tr("网页链接"), host, glyph, "#438f80"


class PageTitleParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_title = False
        self.title_parts: list[str] = []
        self.social_title = ""
        self.site_name = ""
        self.icon_url = ""
        self.icon_urls: list[str] = []
        self.og_image = ""

    def handle_starttag(self, tag, attrs):
        if tag == "title": self.in_title = True
        fields = dict(attrs)
        if tag == "meta":
            key = (fields.get("property") or fields.get("name") or "").lower()
            if key in ("og:title", "twitter:title"):
                self.social_title = fields.get("content", "") or self.social_title
            elif key == "og:site_name": self.site_name = fields.get("content", "") or self.site_name
            elif key == "og:image": self.og_image = fields.get("content", "") or self.og_image
        elif tag == "link":
            rel = fields.get("rel", "").lower().split()
            href = fields.get("href", "")
            if href and ("icon" in rel or "apple-touch-icon" in rel):
                self.icon_urls.append(href)
                if "icon" in rel: self.icon_url = href

    def handle_endtag(self, tag):
        if tag == "title": self.in_title = False

    def handle_data(self, data):
        if self.in_title: self.title_parts.append(data)

    def result(self) -> str:
        title = self.social_title or "".join(self.title_parts)
        return re.sub(r"\s+", " ", title).strip()[:120]


def parse_page_metadata(body: bytes, declared_charset: str = "") -> PageTitleParser:
    """Try declared encodings, then common fallbacks when a page labels itself incorrectly."""
    candidates = [item for item in re.split(r"[,;\s]+", declared_charset.lower()) if item]
    meta = re.search(rb"charset\s*=\s*[^A-Za-z0-9_-]*([A-Za-z0-9_-]+)", body[:8192], re.I)
    if meta: candidates.append(meta.group(1).decode("ascii", errors="ignore").lower())
    candidates.extend(("utf-8", "gb18030"))
    best = None
    best_score = None
    for index, encoding in enumerate(dict.fromkeys(candidates)):
        try: decoded = body.decode(encoding, errors="replace")
        except LookupError: continue
        parser = PageTitleParser()
        parser.feed(decoded)
        title = parser.result()
        score = (20 * (title.count("\ufffd") + parser.site_name.count("\ufffd"))
                 + decoded[:8192].count("\ufffd"), index)
        if best_score is None or score < best_score:
            best, best_score = parser, score
    return best or PageTitleParser()


class ClipboardLinkParser(HTMLParser):
    def __init__(self, url: str):
        super().__init__(convert_charrefs=True)
        self.url = url.strip(); self.in_anchor = False; self.parts: list[str] = []; self.title = ""

    def handle_starttag(self, tag, attrs):
        if tag == "a" and dict(attrs).get("href", "").strip() == self.url:
            self.in_anchor = True; self.parts = []

    def handle_endtag(self, tag):
        if tag == "a" and self.in_anchor:
            candidate = re.sub(r"\s+", " ", "".join(self.parts)).strip()
            if candidate and candidate != self.url: self.title = candidate[:120]
            self.in_anchor = False

    def handle_data(self, data):
        if self.in_anchor: self.parts.append(data)


def clipboard_link_title(url: str, html: str) -> str:
    if not html or len(html) > 262_144: return ""
    parser = ClipboardLinkParser(url)
    try: parser.feed(html)
    except (ValueError, UnicodeError): return ""
    return parser.title


def allowed_link_url(url: str) -> bool:
    parsed = urlparse(url.strip())
    host = parsed.hostname or ""
    if parsed.scheme not in ("http", "https") or not host or len(url) > 2048 or parsed.username or parsed.password:
        return False
    if host.lower().endswith((".local", ".internal", ".localhost")):
        return False
    try:
        address = ipaddress.ip_address(host)
        return address.is_global
    except ValueError:
        try:
            addresses = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
            return bool(addresses) and all(ipaddress.ip_address(item[4][0]).is_global for item in addresses)
        except (OSError, ValueError): return False


class CheckedRedirect(HTTPRedirectHandler):
    def __init__(self):
        super().__init__(); self.hops = 0

    def redirect_request(self, request, fp, code, message, headers, new_url):
        self.hops += 1
        if self.hops > 3 or not allowed_link_url(new_url): return None
        return super().redirect_request(request, fp, code, message, headers, new_url)


def fetch_link_preview(url: str) -> tuple[str, str, bytes]:
    if not allowed_link_url(url): return "", "", b""
    parser = PageTitleParser()
    final_url = url
    try:
        request = Request(url, headers={"User-Agent": f"ClipNest/{VERSION}", "Accept": "text/html"})
        with build_opener(CheckedRedirect()).open(request, timeout=4) as response:
            final_url = response.geturl()
            if not allowed_link_url(final_url): return "", "", b""
            if "html" in response.headers.get("Content-Type", "").lower():
                body = response.read(524_288)
                compression = response.headers.get("Content-Encoding", "").lower()
                if compression in ("gzip", "deflate"):
                    inflater = zlib.decompressobj(16 + zlib.MAX_WBITS if compression == "gzip" else zlib.MAX_WBITS)
                    body = inflater.decompress(body, 1_048_576)
                encoding = response.headers.get_content_charset() or ""
                parser = parse_page_metadata(body, encoding)
    except (OSError, ValueError, UnicodeError, LookupError, HTTPError, zlib.error):
        pass
    title = parser.result()
    if title.lower() in ("just a moment...", "access denied", "403 forbidden", "sign in", "log in"):
        title = ""
    site = re.sub(r"\s+", " ", parser.site_name).strip()[:80]
    # An anonymous request may land on a sign-in page; that host is not the
    # site that the user copied and its title/icon must not replace the clip.
    login_host = (urlparse(final_url).hostname or "").lower()
    redirected_to_login = login_host in {"accounts.google.com", "login.microsoftonline.com"}
    if redirected_to_login:
        title = ""
        site = ""
        final_url = url
    if not site and urlparse(final_url).hostname != urlparse(url).hostname:
        site = link_identity(final_url)[0]
    icon = b""
    candidates = [] if redirected_to_login else [urljoin(final_url, candidate) for candidate in parser.icon_urls]
    candidates.extend((urljoin(final_url, "/favicon.ico"), urljoin(final_url, "/apple-touch-icon.png")))
    for icon_url in dict.fromkeys(candidates):
        if not allowed_link_url(icon_url): continue
        try:
            with build_opener(CheckedRedirect()).open(Request(icon_url, headers={"User-Agent": f"ClipNest/{VERSION}", "Accept": "image/*"}), timeout=3) as response:
                data = response.read(65_537)
            if len(data) > 65_536: continue
            image = QImage.fromData(data)
            if image.isNull() or image.width() > 1024 or image.height() > 1024: continue
            image = image.scaled(64, 64, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            output = QByteArray(); buffer = QBuffer(output); buffer.open(QIODevice.WriteOnly)
            image.save(buffer, "PNG"); buffer.close(); icon = bytes(output)
            break
        except (OSError, ValueError): continue
    return title, site, icon


def fetch_page_title(url: str) -> str:
    return fetch_link_preview(url)[0]


def resolve_db_path(config_path: Path = CONFIG_PATH) -> Path:
    override = os.environ.get("CLIPNEST_PREVIEW_DATA_DIR" if PREVIEW else "CLIPNEST_DATA_DIR")
    if override:
        return Path(override) / "clipnest.db"
    try:
        directory = json.loads(config_path.read_text(encoding="utf-8")).get("data_dir")
        if isinstance(directory, str) and directory:
            return Path(directory) / "clipnest.db"
    except (OSError, ValueError, TypeError):
        pass
    return DB_PATH


def purge_user_data(config_path: Path = CONFIG_PATH, default_data_dir: Path = DEFAULT_DATA_DIR) -> None:
    """Remove only ClipNest-owned data after the user chooses complete uninstall."""
    database_dir = default_data_dir
    if config_path.exists():
        settings = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(settings, dict):
            raise ValueError(tr("ClipNest 配置文件无效，未删除剪贴记录。"))
        configured = settings.get("data_dir")
        if configured is not None:
            if not isinstance(configured, str) or not configured.strip():
                raise ValueError(tr("ClipNest 数据目录无效，未删除剪贴记录。"))
            database_dir = Path(configured)
            if not database_dir.is_absolute():
                raise ValueError(tr("ClipNest 数据目录不是绝对路径，未删除剪贴记录。"))

    database = database_dir / "clipnest.db"
    for suffix in ("", ".key", ".key.new", "-wal", "-shm", "-journal",
                   ".encrypted-migrating", ".migrating"):
        Path(str(database) + suffix).unlink(missing_ok=True)
    database.with_suffix(".migrating").unlink(missing_ok=True)
    if database_dir != default_data_dir:
        try:
            database_dir.rmdir()
        except OSError:
            pass  # Keep a shared or nonempty custom directory.

    for filename in ("config.json", "config.tmp", "sync.bin", "sync.tmp"):
        (default_data_dir / filename).unlink(missing_ok=True)
    update_dir = default_data_dir / "updates"
    if update_dir.is_symlink():
        update_dir.unlink()
    elif update_dir.exists():
        shutil.rmtree(update_dir)
    try:
        default_data_dir.rmdir()
    except OSError:
        pass


def pack_mime(formats: dict[str, bytes]) -> bytes:
    payload = {name: base64.b64encode(data).decode("ascii") for name, data in sorted(formats.items())}
    return zlib.compress(json.dumps(payload, separators=(",", ":")).encode("utf-8"), 6)


def unpack_mime(blob: bytes | None) -> dict[str, bytes]:
    if not blob:
        return {}
    try:
        raw = json.loads(zlib.decompress(blob))
        return {name: base64.b64decode(value, validate=True) for name, value in raw.items()}
    except (ValueError, TypeError, zlib.error):
        return {}


def hotkey_parts(sequence: str) -> tuple[int, int] | None:
    """Translate a single Qt shortcut into RegisterHotKey modifiers and a VK."""
    keys = QKeySequence(sequence)
    if keys.count() != 1:
        return None
    combination = keys[0]
    modifiers = combination.keyboardModifiers()
    key = combination.key()
    flags = 0x4000
    if modifiers & Qt.ControlModifier: flags |= 0x0002
    if modifiers & Qt.AltModifier: flags |= 0x0001
    if modifiers & Qt.ShiftModifier: flags |= 0x0004
    if modifiers & Qt.MetaModifier: flags |= 0x0008
    if flags == 0x4000:
        return None
    if Qt.Key_A <= key <= Qt.Key_Z or Qt.Key_0 <= key <= Qt.Key_9:
        vk = int(key)
    elif Qt.Key_F1 <= key <= Qt.Key_F12:
        vk = 0x70 + key - Qt.Key_F1
    elif key == Qt.Key_Space:
        vk = 0x20
    else:
        return None
    return flags, vk


def default_board_shortcut(position: int) -> str:
    """The first ten tabs, including history, use Ctrl+1 through Ctrl+0."""
    return f"Ctrl+{'1234567890'[position]}" if 0 <= position < 10 else ""


def normalize_board_shortcut(sequence: str) -> str:
    keys = QKeySequence(sequence)
    if keys.count() != 1:
        return ""
    normalized = keys.toString(QKeySequence.PortableText)
    reserved = {default_board_shortcut(index) for index in range(10)}
    reserved.update({"Ctrl+F", "Ctrl+Shift+C", PAUSE_HOTKEY})
    reserved.update(f"Alt+{digit}" for digit in "123456789")
    reserved.update(f"Alt+Shift+{digit}" for digit in "123456789")
    return normalized if hotkey_parts(normalized) and normalized not in reserved else ""


def local_shortcut_sequences(boards) -> set[str]:
    sequences = {default_board_shortcut(index) for index in range(10)}
    sequences.update(f"Alt+{digit}" for digit in "123456789")
    sequences.update(f"Alt+Shift+{digit}" for digit in "123456789")
    sequences.update(normalize_board_shortcut(board["shortcut"])
                     for position, board in enumerate(boards, 1) if position >= 10)
    sequences.discard("")
    return sequences


def collect_rich_formats(mime) -> dict[str, bytes]:
    """Retain transferable text formats, including Markdown and Office formats."""
    result = {}
    size = 0
    for name in mime.formats():
        low = name.lower()
        if not (low in {"text/html", "application/rtf", "text/rtf"}
                or low.split(";", 1)[0] == "text/markdown"
                or low.startswith('application/x-qt-windows-mime;value=')):
            continue
        if any(marker in low for marker in (
            "excludeclipboard", "canincludeinclipboardhistory", "filecontents",
            "filegroupdescriptor", "object descriptor", "link source", "embedded object",
            "bitmap", "dib", "png", "jpeg", "jfif", "metafile", "image",
        )):
            continue
        try: data = bytes(mime.data(name))
        except Exception: continue
        if not data or len(data) > MAX_MIME or size + len(data) > MAX_MIME:
            continue
        result[name] = data
        size += len(data)
    return result


def clipboard_markdown(mime) -> str:
    """Read an explicit Markdown clipboard format, even without text/plain."""
    for name in mime.formats():
        if name.lower().split(";", 1)[0] != "text/markdown":
            continue
        try:
            raw = bytes(mime.data(name))
            if not raw or len(raw) > MAX_TEXT * 4:
                continue
            charset = re.search(r"(?:^|;)\s*charset\s*=\s*([\w.-]+)", name, re.I)
            value = raw.decode(charset.group(1) if charset else "utf-8-sig")
            if value.strip() and len(value) <= MAX_TEXT:
                return value
        except (LookupError, UnicodeError, ValueError):
            continue
    return ""


def is_markdown(text: str) -> bool:
    """Recognize clear Markdown syntax without treating ordinary prose as markup."""
    if re.search(r"(?m)^\s{0,3}(?:#{1,6}\s+\S|```\w*\s*$|~~~\w*\s*$|>\s+\S)", text):
        return True
    if re.search(r"(?m)^\s{0,3}[-*+]\s+\[[ xX]\]\s+\S", text):
        return True
    if re.search(r"(?m)^.+\n\s{0,3}(?:={3,}|-{3,})\s*$", text):
        return True
    if re.search(r"(?m)^\s*\|?\s*:?-{3,}:?\s*\|\s*:?-{3,}:?", text):
        return True
    if re.search(r"\[[^\]\n]+\]\((?:https?://|mailto:|/|\./|\.\./)[^\s)]+\)", text):
        return True
    if re.search(r"(?<!\w)(?:\*\*[^*\n]+\*\*|__[^_\n]+__|~~[^~\n]+~~|\*[^*\n]+\*|_[^_\n]+_)(?!\w)", text):
        return True
    if (re.search(r"`[^`\n]+`", text)
            and not re.match(r"\s*(?:const|let|var|function|def|class|import)\b", text)):
        return True
    if len(re.findall(r"(?m)^\s{0,3}(?:[-*+]\s+|\d+[.)]\s+)\S", text)) >= 2:
        return True
    return False


def markdown_html(text: str) -> str:
    document = QTextDocument()
    document.setMarkdown(text, QTextDocument.MarkdownFeature.MarkdownDialectGitHub)
    return document.toHtml()


def windows_clipboard_unicode_text() -> str:
    """Read CF_UNICODETEXT when Qt exposes a WPS cell selection only as an image."""
    if os.name != "nt":
        return ""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.IsClipboardFormatAvailable.argtypes = [ctypes.wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = ctypes.wintypes.BOOL
    user32.OpenClipboard.argtypes = [ctypes.wintypes.HWND]
    user32.OpenClipboard.restype = ctypes.wintypes.BOOL
    user32.GetClipboardData.argtypes = [ctypes.wintypes.UINT]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.restype = ctypes.wintypes.BOOL
    kernel32.GlobalSize.argtypes = [ctypes.c_void_p]
    kernel32.GlobalSize.restype = ctypes.c_size_t
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    if not user32.IsClipboardFormatAvailable(13):
        return ""
    for attempt in range(3):
        if user32.OpenClipboard(None):
            break
        if attempt < 2:
            time.sleep(0.01)
    else:
        return ""
    try:
        handle = user32.GetClipboardData(13)
        if not handle:
            return ""
        size = kernel32.GlobalSize(handle)
        if not 0 < size <= (MAX_TEXT + 1) * 2:
            return ""
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            return ""
        try:
            return ctypes.string_at(pointer, size).decode("utf-16-le", "replace").split("\x00", 1)[0]
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def preferred_spreadsheet_text(mime, source: str) -> str:
    formats = (name.lower() for name in mime.formats())
    spreadsheet = source.lower() in {"excel.exe", "et.exe", "wps.exe"} or any(
        marker in name for name in formats for marker in ("biff", "spreadsheet", "kingsoft"))
    if not spreadsheet and mime.hasHtml():
        spreadsheet = bool(re.search(r"<table\b", mime.html(), re.I))
    if not spreadsheet:
        return ""
    text = mime.text() if mime.hasText() else ""
    if not text.strip():
        text = windows_clipboard_unicode_text()
    return text if text.strip() else ""


def clipboard_url_without_text(mime) -> str:
    """Read an explicit URL clipboard format when no plain-text URL is present."""
    if mime.hasText() and mime.text().strip(): return ""
    if mime.hasUrls():
        remote = [item.toString() for item in mime.urls() if not item.isLocalFile()]
        if len(remote) == 1 and urlparse(remote[0]).scheme in ("http", "https"):
            return remote[0]
    for name in mime.formats():
        lower = name.lower()
        if "uniformresourcelocator" not in lower: continue
        try:
            data = bytes(mime.data(name))
            encoding = "utf-16-le" if "uniformresourcelocatorw" in lower else "utf-8"
            value = data.decode(encoding, errors="ignore").strip("\x00 \r\n\t")
            if classify(value) == "link": return value
        except (ValueError, UnicodeError): pass
    return ""


def write_config_data_dir(directory: Path, config_path: Path = CONFIG_PATH) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    data = {}
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict): data = {}
    except (OSError, ValueError, TypeError):
        pass
    data["data_dir"] = str(directory)
    temp = config_path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, config_path)


def startup_executable() -> Path | None:
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return None
    return Path(sys.executable).resolve()


def startup_command() -> str | None:
    executable = startup_executable()
    return f'"{executable}" --background' if executable else None


def startup_enabled() -> bool:
    command = startup_command()
    if command is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_KEY) as key:
            saved, _ = winreg.QueryValueEx(key, APP)
        return isinstance(saved, str) and os.path.normcase(saved) == os.path.normcase(command)
    except FileNotFoundError:
        return False


def set_startup_enabled(enabled: bool) -> None:
    command = startup_command()
    if command is None:
        raise RuntimeError(tr("开机启动仅适用于打包后的 ClipNest.exe。"))
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, STARTUP_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, APP, 0, winreg.REG_SZ, command)
        else:
            try: winreg.DeleteValue(key, APP)
            except FileNotFoundError: pass


def move_store(store: "Store", directory: Path, config_path: Path = CONFIG_PATH) -> "Store":
    """Backup and verify a database before switching; remove old files after success."""
    old_path = store.path.resolve()
    new_path = (directory / "clipnest.db").resolve()
    if old_path == new_path:
        return store
    new_path.parent.mkdir(parents=True, exist_ok=True)
    if new_path.exists():
        raise FileExistsError(f"{tr('目标位置已有 ')}{new_path.name}{tr('，请选择空目录。')}")
    if store_key_path(new_path).exists():
        raise FileExistsError(tr("目标位置已有数据库密钥文件，请选择空目录。"))
    staging = new_path.with_suffix(".migrating")
    if staging.exists():
        raise FileExistsError(f"{tr('目标位置已有 ')}{staging.name}{tr('，请选择空目录。')}")
    target = sqlite3.connect(staging)
    try:
        set_database_key(target, store.key)
        with target:
            store.db.backup(target)
        check = target.execute("PRAGMA integrity_check").fetchone()[0]
        old_count = store.db.execute("SELECT COUNT(*) FROM clips").fetchone()[0]
        new_count = target.execute("SELECT COUNT(*) FROM clips").fetchone()[0]
        if check != "ok" or old_count != new_count:
            raise RuntimeError(tr("数据库校验未通过，原记录保持不变。"))
    except Exception:
        target.close()
        staging.unlink(missing_ok=True)
        raise
    target.close()
    new_key_path = store_key_path(new_path)
    try:
        save_store_key(new_key_path, store.key)
        os.replace(staging, new_path)
    except Exception:
        staging.unlink(missing_ok=True)
        new_key_path.unlink(missing_ok=True)
        raise
    replacement = None
    try:
        replacement = Store(new_path)
        write_config_data_dir(new_path.parent, config_path)
    except Exception:
        if replacement is not None: replacement.db.close()
        new_path.unlink(missing_ok=True)
        new_key_path.unlink(missing_ok=True)
        raise
    store.db.close()
    for suffix in ("", "-wal", "-shm"):
        try: Path(str(old_path) + suffix).unlink(missing_ok=True)
        except OSError: pass
    if not old_path.exists():
        store_key_path(old_path).unlink(missing_ok=True)
    return replacement

if os.name == "nt":
    ctypes.windll.user32.GetForegroundWindow.restype = ctypes.wintypes.HWND
    ctypes.windll.user32.GetWindowThreadProcessId.argtypes = [ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.DWORD)]
    ctypes.windll.kernel32.OpenProcess.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD]
    ctypes.windll.kernel32.OpenProcess.restype = ctypes.wintypes.HANDLE
    ctypes.windll.kernel32.QueryFullProcessImageNameW.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD, ctypes.wintypes.LPWSTR, ctypes.POINTER(ctypes.wintypes.DWORD)]
    ctypes.windll.kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
    ctypes.windll.user32.SetForegroundWindow.argtypes = [ctypes.wintypes.HWND]


def now() -> int:
    return int(time.time())


def source_app() -> str:
    """Best effort source process name for an ordinary desktop copy."""
    if os.name != "nt":
        return ""
    try:
        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
        hwnd = user32.GetForegroundWindow()
        pid = ctypes.wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        handle = kernel32.OpenProcess(0x1000, False, pid.value)
        if not handle:
            return ""
        try:
            name = ctypes.create_unicode_buffer(32768)
            length = ctypes.wintypes.DWORD(len(name))
            if kernel32.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(length)):
                return Path(name.value).name
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        pass
    return ""


def classify(text: str) -> str:
    stripped = text.strip()
    if re.fullmatch(r"#?[0-9a-fA-F]{6}", stripped) and (stripped.startswith("#") or re.search(r"[a-fA-F]", stripped)):
        return "color"
    if re.match(r"^https?://\S+$", stripped, re.I):
        return "link"
    if is_markdown(text):
        return "markdown"
    if "\n" in stripped and (re.search(r"\b(function|def|class|const|let|import|SELECT|CREATE TABLE)\b", stripped) or "</" in stripped):
        return "code"
    return "text"


class Store:
    def __init__(self, path: Path = DB_PATH):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.key = load_store_key(path)
        if path.exists():
            with path.open("rb") as stream:
                plaintext = stream.read(16) == SQLITE_HEADER
            if plaintext:
                encrypt_legacy_store(path, self.key)
        self.db = sqlite3.connect(path)
        set_database_key(self.db, self.key)
        self.db.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS boards (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, color TEXT NOT NULL,
                sort_order INTEGER NOT NULL DEFAULT 0, shortcut TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS clips (
                id INTEGER PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL,
                text_data TEXT NOT NULL DEFAULT '', html_data TEXT NOT NULL DEFAULT '',
                image_data BLOB, mime_data BLOB, files_data TEXT NOT NULL DEFAULT '',
                content_hash TEXT NOT NULL UNIQUE, source TEXT NOT NULL DEFAULT '',
                captured_at INTEGER NOT NULL, board_id INTEGER REFERENCES boards(id),
                created_at INTEGER NOT NULL, board_order INTEGER
            );
            CREATE INDEX IF NOT EXISTS clips_date ON clips(captured_at DESC);
            CREATE INDEX IF NOT EXISTS clips_board ON clips(board_id);
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS link_previews (
                url TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', site_name TEXT NOT NULL DEFAULT '',
                icon_data BLOB, checked_at INTEGER NOT NULL DEFAULT 0
            );
        """)
        self.db.execute("DELETE FROM settings WHERE key='excluded'")
        board_columns = {row[1] for row in self.db.execute("PRAGMA table_info(boards)")}
        if "shortcut" not in board_columns:
            self.db.execute("ALTER TABLE boards ADD COLUMN shortcut TEXT NOT NULL DEFAULT ''")
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(clips)")}
        if "mime_data" not in columns:
            self.db.execute("ALTER TABLE clips ADD COLUMN mime_data BLOB")
        if "board_order" not in columns:
            self.db.execute("ALTER TABLE clips ADD COLUMN board_order INTEGER")
            for board in self.boards():
                pinned = self.db.execute("SELECT id FROM clips WHERE board_id=? ORDER BY captured_at DESC,id DESC", (board["id"],)).fetchall()
                self.db.executemany("UPDATE clips SET board_order=? WHERE id=?", ((index, row["id"]) for index, row in enumerate(pinned)))
        if "user_title" not in columns:
            self.db.execute("ALTER TABLE clips ADD COLUMN user_title TEXT")
            for row in self.db.execute("SELECT id,title,text_data FROM clips WHERE kind='link'").fetchall():
                site, host, _, _ = link_identity(row["text_data"])
                if row["title"] not in (site, host, urlparse(row["text_data"]).netloc):
                    self.db.execute("UPDATE clips SET user_title=? WHERE id=?", (row["title"], row["id"]))
        if self.setting("custom_title_migration", "") != "1":
            # Earlier versions saved non-link renames in title itself. Recover
            # names that differ from the title generated from captured content.
            for row in self.db.execute("SELECT id,kind,title,text_data,files_data FROM clips "
                                       "WHERE kind!='link' AND user_title IS NULL").fetchall():
                if row["kind"] == "image":
                    automatic = "图片"
                elif row["kind"] == "files":
                    try:
                        paths = json.loads(row["files_data"] or "[]")
                    except (TypeError, ValueError):
                        paths = []
                    automatic = Path(paths[0]).name + (f" 等 {len(paths)} 个文件" if len(paths) > 1 else "") if paths else ""
                else:
                    automatic = (row["text_data"].strip().splitlines() or ["文本"])[0][:80]
                if row["title"] != automatic:
                    self.db.execute("UPDATE clips SET user_title=? WHERE id=?", (row["title"], row["id"]))
            self.db.execute("INSERT INTO settings(key,value) VALUES('custom_title_migration','1') "
                            "ON CONFLICT(key) DO UPDATE SET value='1'")
        if "clipboard_title" not in columns:
            self.db.execute("ALTER TABLE clips ADD COLUMN clipboard_title TEXT NOT NULL DEFAULT ''")
        if "activity_order" not in columns:
            self.db.execute("ALTER TABLE clips ADD COLUMN activity_order INTEGER NOT NULL DEFAULT 0")
            ids = self.db.execute("SELECT id FROM clips ORDER BY captured_at,id").fetchall()
            self.db.executemany("UPDATE clips SET activity_order=? WHERE id=?",
                                ((index, row[0]) for index, row in enumerate(ids, 1)))
        self.db.execute("CREATE INDEX IF NOT EXISTS clips_activity ON clips(activity_order DESC)")
        if self.setting("link_preview_engine", "1") != "3":
            # Refresh cached failures and old icons after improving charset/favicon handling.
            self.db.execute("UPDATE link_previews SET checked_at=0")
            self.db.execute("INSERT INTO settings(key,value) VALUES('link_preview_engine','3') "
                            "ON CONFLICT(key) DO UPDATE SET value='3'")
        if self.setting("board_color_palette", "") != "1":
            for board in self.boards():
                color = rainbow_board_color(board["color"])
                if color != board["color"]:
                    self.db.execute("UPDATE boards SET color=? WHERE id=?", (color, board["id"]))
            self.db.execute("INSERT INTO settings(key,value) VALUES('board_color_palette','1') "
                            "ON CONFLICT(key) DO UPDATE SET value='1'")
        self.db.commit()
        self.sync_ready = bool(self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_meta'").fetchone())

    def setting(self, key: str, default: str = "") -> str:
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        self.db.commit()

    def boards(self):
        return self.db.execute("SELECT * FROM boards ORDER BY sort_order,name,id").fetchall()

    def add_board(self, name: str, color: str | None = None) -> int:
        if color is None:
            previous = self.db.execute("SELECT color FROM boards ORDER BY sort_order DESC,id DESC LIMIT 1").fetchone()
            choices = [candidate for candidate in BOARD_COLORS if not previous or candidate != previous[0]]
            color = random.choice(choices)
        elif color not in BOARD_COLORS:
            raise ValueError(tr("收藏夹颜色必须从彩虹七色中选择"))
        order = self.db.execute("SELECT COALESCE(MAX(sort_order),0)+1 FROM boards").fetchone()[0]
        cur = self.db.execute("INSERT INTO boards(name,color,sort_order) VALUES(?,?,?)", (name.strip(), color, order))
        self.db.commit()
        return cur.lastrowid

    def set_board_color(self, board_id: int, color: str) -> None:
        if color not in BOARD_COLORS:
            raise ValueError(tr("收藏夹颜色必须从彩虹七色中选择"))
        self.db.execute("UPDATE boards SET color=? WHERE id=?", (color, board_id))
        self.db.commit()

    def set_board_shortcut(self, board_id: int, shortcut: str) -> None:
        self.db.execute("UPDATE boards SET shortcut=? WHERE id=?", (shortcut, board_id))
        self.db.commit()

    def delete_board(self, board_id: int) -> None:
        self.db.execute("UPDATE clips SET board_id=NULL WHERE board_id=?", (board_id,))
        self.db.execute("DELETE FROM boards WHERE id=?", (board_id,))
        self.db.commit()

    def save(self, kind: str, text: str = "", html: str = "", image: bytes = b"", files: list[str] | None = None, source: str = "", mime_formats: dict[str, bytes] | None = None) -> int | None:
        files = files or []
        if len(text) > MAX_TEXT or len(image) > MAX_IMAGE:
            return None
        if not (text or image or files):
            return None
        mime_blob = pack_mime(mime_formats or {}) if mime_formats else None
        digest = hashlib.sha256(kind.encode() + b"\0" + text.encode("utf-8") + b"\0" + html.encode("utf-8") + b"\0" + image + b"\0" + json.dumps(files, ensure_ascii=False).encode() + b"\0" + (mime_blob or b"")).hexdigest()
        if kind == "image":
            title = "图片"
        elif kind == "files":
            title = Path(files[0]).name + (f" 等 {len(files)} 个文件" if len(files) > 1 else "")
        elif kind == "link":
            title = link_identity(text)[0]
        else:
            title = (text.strip().splitlines() or ["文本"])[0][:80]
        stamp = now()
        activity_order = max(now()*1000, self.db.execute("SELECT COALESCE(MAX(activity_order),0)+1 FROM clips").fetchone()[0])
        clip_title = clipboard_link_title(text, html) if kind == "link" else ""
        existing = self.db.execute("SELECT id FROM clips WHERE content_hash=?", (digest,)).fetchone()
        if existing:
            self.db.execute("UPDATE clips SET captured_at=?,source=?,activity_order=? WHERE id=?",
                            (stamp, source, activity_order, existing[0]))
            clip_id = existing[0]
        else:
            cur = self.db.execute("""INSERT INTO clips(kind,title,text_data,html_data,image_data,mime_data,files_data,content_hash,source,captured_at,created_at,clipboard_title,activity_order)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""", (kind, title, text, html, image or None, mime_blob, json.dumps(files, ensure_ascii=False), digest, source, stamp, stamp, clip_title, activity_order))
            clip_id = cur.lastrowid
        self.db.commit()
        return clip_id

    def clips(self, board_id: int | None = None, query: str = "", kind: str = "", limit: int = 300):
        sql = "SELECT clips.id,kind,clips.title,CASE WHEN kind='link' THEN text_data ELSE substr(text_data,1,512) END AS text_data,files_data,source,captured_at,board_id,user_title,clipboard_title,link_previews.title AS preview_title,link_previews.site_name AS preview_site FROM clips LEFT JOIN link_previews ON clips.kind='link' AND link_previews.url=clips.text_data WHERE 1=1"
        args: list = []
        if board_id is not None:
            sql += " AND board_id=?"; args.append(board_id)
        if query:
            sql += " AND (clips.title LIKE ? OR text_data LIKE ? OR source LIKE ? OR user_title LIKE ? OR link_previews.title LIKE ?)"
            args.extend([f"%{query}%"] * 5)
        if kind:
            sql += " AND kind=?"; args.append(kind)
        history_order = "activity_order DESC,clips.id DESC" if self.setting("front_pasted_items", "1") == "1" else "captured_at DESC,clips.id DESC"
        sql += " ORDER BY " + ("COALESCE(board_order,2147483647),captured_at DESC,clips.content_hash" if board_id is not None else history_order) + " LIMIT ?"
        args.append(limit)
        return self.db.execute(sql, args).fetchall()

    def get(self, clip_id: int):
        return self.db.execute("""SELECT clips.*,link_previews.title AS preview_title,
            link_previews.site_name AS preview_site,link_previews.icon_data AS preview_icon
            FROM clips LEFT JOIN link_previews ON clips.kind='link' AND link_previews.url=clips.text_data
            WHERE clips.id=?""", (clip_id,)).fetchone()

    def mark_pasted(self, clip_id: int) -> None:
        if self.setting("front_pasted_items", "1") != "1":
            return
        activity_order = max(now()*1000, self.db.execute("SELECT COALESCE(MAX(activity_order),0)+1 FROM clips").fetchone()[0])
        self.db.execute("UPDATE clips SET activity_order=? WHERE id=?", (activity_order, clip_id))
        self.db.commit()

    def image_data(self, clip_id: int) -> bytes | None:
        row = self.db.execute("SELECT image_data FROM clips WHERE id=?", (clip_id,)).fetchone()
        return row[0] if row else None

    def link_icon(self, url: str) -> bytes | None:
        row = self.db.execute("SELECT icon_data FROM link_previews WHERE url=?", (url,)).fetchone()
        return row[0] if row else None

    def set_fetched_link_title(self, clip_id: int, url: str, title: str) -> bool:
        return self.set_link_preview(url, title, "", b"")

    def link_preview_due(self, url: str, retry: bool = False) -> bool:
        if retry: return True
        row = self.db.execute("SELECT title,site_name,icon_data,checked_at FROM link_previews WHERE url=?", (url,)).fetchone()
        if not row: return True
        ttl = 7 * 86400 if (row["title"] or row["site_name"] or row["icon_data"]) else 86400
        return now() - row["checked_at"] >= ttl

    def set_link_preview(self, url: str, title: str, site: str, icon: bytes) -> bool:
        old = self.db.execute("SELECT title,site_name,icon_data FROM link_previews WHERE url=?", (url,)).fetchone()
        self.db.execute("""INSERT INTO link_previews(url,title,site_name,icon_data,checked_at) VALUES(?,?,?,?,?)
            ON CONFLICT(url) DO UPDATE SET title=excluded.title,site_name=excluded.site_name,
            icon_data=excluded.icon_data,checked_at=excluded.checked_at""", (url, title[:120], site[:80], icon or None, now()))
        self.db.commit()
        return old is None or old["title"] != title or old["site_name"] != site or old["icon_data"] != (icon or None)

    def set_board(self, clip_id: int, board_id: int | None):
        order = None
        if board_id is not None:
            order = self.db.execute("SELECT COALESCE(MIN(board_order),0)-1 FROM clips WHERE board_id=?", (board_id,)).fetchone()[0]
        self.db.execute("UPDATE clips SET board_id=?,board_order=? WHERE id=?", (board_id, order, clip_id)); self.db.commit()

    def reorder_board_clip(self, board_id: int, clip_id: int, target_id: int, before: bool) -> bool:
        ordered = [row[0] for row in self.db.execute(
            "SELECT id FROM clips WHERE board_id=? ORDER BY COALESCE(board_order,2147483647),captured_at DESC,content_hash",
            (board_id,))]
        if clip_id not in ordered or target_id not in ordered or clip_id == target_id: return False
        ordered.remove(clip_id)
        target_index = ordered.index(target_id) + (0 if before else 1)
        ordered.insert(target_index, clip_id)
        with self.db:
            self.db.executemany("UPDATE clips SET board_order=? WHERE id=? AND board_id=?",
                                ((index, ident, board_id) for index, ident in enumerate(ordered)))
        return True

    def rename(self, clip_id: int, title: str):
        self.db.execute("UPDATE clips SET user_title=? WHERE id=?", (title[:120], clip_id)); self.db.commit()

    def clear_user_title(self, clip_id: int):
        self.db.execute("UPDATE clips SET user_title=NULL WHERE id=?", (clip_id,))
        self.db.commit()

    def edit_text(self, clip_id: int, text: str):
        row = self.get(clip_id)
        if not row: return
        digest = hashlib.sha256(row["kind"].encode() + b"\0" + text.encode("utf-8") + b"\0\0\0" + row["files_data"].encode() + b"\0").hexdigest()
        try:
            self.db.execute("UPDATE clips SET text_data=?,html_data='',mime_data=NULL,content_hash=? WHERE id=?", (text, digest, clip_id))
            self.db.commit()
        except sqlite3.IntegrityError:
            self.db.rollback()

    def delete(self, clip_id: int):
        self.db.execute("DELETE FROM clips WHERE id=?", (clip_id,)); self.db.commit()

    def clear_history(self):
        self.db.execute("DELETE FROM clips WHERE board_id IS NULL"); self.db.commit()

    def expiring_count(self, days: int) -> int:
        if days <= 0:
            return 0
        return self.db.execute("SELECT COUNT(*) FROM clips WHERE board_id IS NULL AND captured_at < ?", (now() - days * 86400,)).fetchone()[0]

    def prune(self) -> int:
        days = int(self.setting("retention", "30"))
        if days > 0:
            # Expiry is local, unlike a deliberate delete or clear-history operation.
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                self.sync_ready = bool(self.db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_meta'").fetchone())
                if self.sync_ready:
                    self.db.execute("UPDATE sync_meta SET v='1' WHERE k='applying'")
                removed = self.db.execute("DELETE FROM clips WHERE board_id IS NULL AND captured_at < ?", (now() - days * 86400,)).rowcount
                if self.sync_ready:
                    self.db.execute("UPDATE sync_meta SET v='0' WHERE k='applying'")
            return removed
        return 0


class Hotkey(QObject):
    activated = Signal(int)
    status = Signal(bool)

    CHANGE_MESSAGE = 0x8000 + 77

    def __init__(self, shortcut: str = DEFAULT_HOTKEY):
        super().__init__()
        self.thread_id = 0
        self.running = True
        self.shortcut = shortcut
        self.pending_shortcut = None
        self.change_done = threading.Event()
        self.change_ok = False
        self.worker = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.worker.start()

    def _run(self):
        if os.name != "nt":
            self.status.emit(False); return
        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
        self.thread_id = kernel32.GetCurrentThreadId()
        # The second shortcut pauses capture; registration belongs to this thread.
        parts = hotkey_parts(self.shortcut) or hotkey_parts(DEFAULT_HOTKEY)
        registered = bool(user32.RegisterHotKey(None, 1, *parts))
        pause_registered = bool(user32.RegisterHotKey(None, 2, *hotkey_parts(PAUSE_HOTKEY)))
        self.status.emit(registered)
        msg = ctypes.wintypes.MSG()
        while self.running and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == 0x0312:
                self.activated.emit(int(msg.wParam))
            elif msg.message == self.CHANGE_MESSAGE:
                desired = self.pending_shortcut
                wanted_parts = hotkey_parts(desired) if desired else None
                if registered: user32.UnregisterHotKey(None, 1)
                self.change_ok = bool(wanted_parts and user32.RegisterHotKey(None, 1, *wanted_parts))
                if self.change_ok:
                    self.shortcut = desired
                    registered = True
                else:
                    registered = bool(user32.RegisterHotKey(None, 1, *parts))
                if self.change_ok: parts = wanted_parts
                self.status.emit(registered)
                self.change_done.set()
        if registered: user32.UnregisterHotKey(None, 1)
        if pause_registered: user32.UnregisterHotKey(None, 2)

    def stop(self):
        self.running = False
        if self.thread_id and os.name == "nt":
            ctypes.windll.user32.PostThreadMessageW(self.thread_id, 0x0012, 0, 0)

    def change(self, shortcut: str) -> bool:
        if not hotkey_parts(shortcut) or shortcut == PAUSE_HOTKEY or not self.thread_id:
            return False
        self.pending_shortcut = shortcut
        self.change_done.clear()
        ctypes.windll.user32.PostThreadMessageW(self.thread_id, self.CHANGE_MESSAGE, 0, 0)
        return self.change_done.wait(2) and self.change_ok


def app_icon() -> QIcon:
    pix = QPixmap(256, 256); pix.fill(Qt.transparent)
    p = QPainter(pix); p.setRenderHint(QPainter.Antialiasing); p.scale(4, 4)
    p.setPen(Qt.NoPen); p.setBrush(QColor("#2164c4")); p.drawRoundedRect(3, 3, 58, 58, 18, 18)
    p.setBrush(QColor("#88baff")); p.drawRoundedRect(14, 12, 31, 38, 6, 6)
    p.setBrush(QColor("#ffffff")); p.drawRoundedRect(19, 17, 31, 38, 6, 6)
    p.setBrush(QColor("#3679d8")); p.drawRoundedRect(25, 27, 19, 4, 2, 2); p.drawRoundedRect(25, 36, 15, 4, 2, 2)
    p.end(); return QIcon(pix)


def theme_accent() -> QColor:
    return QColor(DEFAULT_ACCENT)


def system_dark_mode() -> bool:
    if os.name != "nt":
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


def effective_dark_mode(mode: str) -> bool:
    return mode == "dark" or mode == "system" and system_dark_mode()


def dark_mode() -> bool:
    app = QApplication.instance()
    return bool(app and app.property("dark_mode"))


def selection_accent() -> QColor:
    return theme_accent().lighter(120) if dark_mode() else theme_accent()


def card_palette(kind: str) -> tuple[str, str]:
    light, dark = CARD_PALETTE.get(kind, CARD_PALETTE["text"])
    return dark if dark_mode() else light


DARK_COLORS = {
    "#fff": "#252a34", "#ffffff": "#252a34", "#faf8fa": "#191d25",
    "#f7f5f6": "#20252e", "#f1eef2": "#222833", "#f9f9fa": "#303745",
    "#f7f3f6": "#303745", "#f5f3f6": "#303745", "#eee9ed": "#39414e",
    "#e8e3e8": "#3b4350", "#e9e4e8": "#3b4350", "#e6e2e6": "#444d5a",
    "#e5e0e5": "#444d5a", "#dca9a6": "#697a9a", "#d9dce3": "#505b6d",
    "#292936": "#e8ebf2", "#282633": "#f0f2f6", "#302b35": "#e8ebf2",
    "#302d36": "#e8ebf2", "#202026": "#e8ebf2", "#423e48": "#d6dbe5",
    "#3c3a43": "#e8ebf2", "#928c96": "#a8b0bd", "#8c8590": "#a8b0bd",
    "#807b86": "#a8b0bd", "#746d78": "#b7beca", "#625c68": "#c3c9d4",
    "#55505b": "#d1d6e0", "#a9a5af": "#858e9e", "#aaa4ad": "#858e9e",
    "#eaf6f2": "#203630", "#25483f": "#d4eee4", "#63877d": "#a7c8ba",
    "#eef4fa": "#29374a", "#344b63": "#d9e8fa", "#f7e9ed": "#392b36",
    "#be778e": "#f1a9bf", "#151515": "#15191f", "#eaf7ed": "#20372a",
    "#ddf1e2": "#2c4936", "#fff6e5": "#433726", "#ffefd2": "#56442a",
    "#d5ebda": "#3e6548", "#f0dfb9": "#6a5735", "#f7e9e8": "#403039",
}


def themed_css(style: str) -> str:
    if not dark_mode():
        return style
    return re.sub(r"#[0-9a-fA-F]{3,8}\b", lambda match: DARK_COLORS.get(match.group().lower(), match.group()), style)


def themed_color(value: str) -> QColor:
    return QColor(themed_css(value))


def theme_tint(alpha: int = 25) -> QColor:
    color = theme_accent()
    base = QColor("#252a34" if dark_mode() else "#ffffff")
    return QColor(round(base.red() + (color.red() - base.red()) * alpha / 100),
                  round(base.green() + (color.green() - base.green()) * alpha / 100),
                  round(base.blue() + (color.blue() - base.blue()) * alpha / 100))


def theme_style() -> str:
    color = theme_accent()
    style = themed_css(STYLE.replace("#e8908d", color.name())
                 .replace("#edaaa7", color.lighter(155).name())
                 .replace("#d77a78", color.darker(115).name())
                 .replace("#dca9a6", color.lighter(155).name())
                  .replace("#f7e9e8", theme_tint(12).name()))
    if dark_mode():
        style += ("\nQPushButton#accent { color:#ffffff; }"
                  "\nQPushButton#accent:hover { color:#ffffff; }"
                  "\nQFrame#card { background:#111317; border-color:#36383d; }"
                  "\nQLabel#cardTitle { color:#f0eee9; }"
                  "\nQLabel#meta { color:#aaa9a7; }")
    return style


STYLE = """
QWidget { font-family: 'Segoe UI', 'Microsoft YaHei'; color: #292936; }
QLabel#brand { font-size: 17px; font-weight: 800; color: #282633; }
QLabel#subtle, QLabel#meta { color: #928c96; font-size: 11px; }
QLineEdit { background: #fff; border: 1px solid #e5e0e5; border-radius: 10px; padding: 8px 11px; font-size: 12px; selection-background-color: #edaaa7; }
QLineEdit:focus { border: 1px solid #e8908d; }
QLineEdit#searchField { background: transparent; border: 0; padding: 0; }
QKeySequenceEdit { background: #fff; border: 1px solid #e5e0e5; border-radius: 10px; padding: 6px 10px; min-height: 22px; }
QKeySequenceEdit:focus { border: 1px solid #e8908d; }
QPushButton { background: transparent; border: 0; border-radius: 9px; padding: 7px 11px; font-size: 12px; }
QPushButton:hover { background: #eee9ed; }
QPushButton#activeTab { background: #fff; color: #302b35; font-weight: 700; }
QPushButton#accent { background-color: #e8908d; border: 1px solid #e8908d; color: #fff; font-weight: 700; }
QPushButton#accent:hover { background-color: #d77a78; border-color: #d77a78; }
QPushButton#quiet { color: #827b86; }
QFrame#card { background: #fff; border: 1px solid #e8e3e8; border-radius: 15px; }
QFrame#card:hover { border: 1px solid #dca9a6; }
QLabel#cardTitle { font-size: 12px; font-weight: 700; }
QLabel#preview { font-size: 13px; color: #423e48; }
QScrollArea { border: 0; background: transparent; }
QMenu { background: transparent; border: 0; padding: 6px; }
QMenu::item { padding: 7px 25px 7px 13px; border-radius: 6px; }
QMenu::item:selected { background: #f7e9e8; }
QMenu::separator { height: 1px; background: #eee9ed; margin: 5px 8px; }
QDialog { background: #faf8fa; }
QDialog#settingsDialog { background: transparent; }
QFrame#settingsTabs { background: transparent; border: 0; border-bottom: 1px solid #e8e3e8; }
QFrame#settingsPanel { background: #ffffff; border: 1px solid #e8e3e8; border-radius: 16px; }
QFrame#settingsRow { background: transparent; border: 0; border-bottom: 1px solid #e8e3e8; }
QPushButton#settingsTab { background: transparent; padding: 7px 2px; color: #625c68; border: 0; border-bottom: 2px solid transparent; border-radius: 0; }
QPushButton#settingsTab:hover { color: #3679d8; }
QPushButton#settingsTab:checked { color: #3679d8; border-bottom: 2px solid #3679d8; font-weight: 700; }
QToolTip { background: #ffffff; color: #292936; border: 1px solid #e8e3e8; border-radius: 7px; padding: 5px 8px; }
QPushButton#secondaryAction { background: #fff; border: 1px solid #e5e0e5; }
QPushButton#secondaryAction:hover { border: 1px solid #dca9a6; background: #faf8fa; }
QPushButton#danger { color: #b94d5c; border: 1px solid #e8c5cb; background: #fff; }
QPushButton#danger:hover { background: #fff2f4; }
QTextEdit { background: #fff; border: 1px solid #e5e0e5; border-radius: 10px; padding: 10px; }
"""


class StyledComboBox(QPushButton):
    currentIndexChanged = Signal(int)

    def __init__(self):
        super().__init__()
        self.setFixedHeight(34)
        self._items = []
        self._index = -1
        self.align_popup_to_selection = False
        self._menu = RoundedMenu(self)
        self.clicked.connect(self.showPopup)

    def addItem(self, label: str, data=None):
        index = len(self._items)
        self._items.append((label, data))
        action = self._menu.addAction(label)
        action.triggered.connect(lambda checked=False, value=index: self.setCurrentIndex(value))
        if self._index < 0: self.setCurrentIndex(0)

    def addItems(self, labels):
        for label in labels: self.addItem(label)

    def replaceItems(self, items, selected_data=None):
        old_menu = self._menu
        old_menu.close()
        old_menu.deleteLater()
        self._menu = RoundedMenu(self)
        self._items = []
        self._index = -1
        self.blockSignals(True)
        for label, data in items:
            self.addItem(label, data)
        selected = next((i for i, (_, data) in enumerate(self._items) if data == selected_data), 0)
        self.setCurrentIndex(selected)
        self.blockSignals(False)
        self.update()

    def currentIndex(self) -> int:
        return self._index

    def count(self) -> int:
        return len(self._items)

    def itemData(self, index: int):
        return self._items[index][1]

    def setCurrentIndex(self, index: int):
        if not 0 <= index < len(self._items) or index == self._index: return
        self._index = index
        self.setAccessibleName(self._items[index][0])
        self.update()
        self.currentIndexChanged.emit(index)

    def currentData(self):
        return self._items[self._index][1] if self._index >= 0 else None

    def showPopup(self):
        self._menu.setMinimumWidth(self.width())
        if not self.align_popup_to_selection or not self._items:
            self._menu.popup(self.mapToGlobal(QPoint(0, self.height() + 4)))
            return
        self._menu._layout_rows()
        # Keep the first rows above the button; align the selected row once it
        # moves beyond Markdown, so the menu does not crowd the taskbar.
        anchor_index = min(max(2, self._index), len(self._menu._rows) - 1)
        anchor_y = round(self._menu._rows[anchor_index][1].center().y())
        button_top = self.mapToGlobal(QPoint(0, 0))
        self._menu.popup(QPoint(button_top.x(), button_top.y() + self.height() // 2 - anchor_y))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(theme_accent() if self.underMouse() or self.hasFocus() else themed_color("#e5e0e5"), 1))
        painter.setBrush(themed_color("#fff"))
        painter.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1), 10, 10)
        if self._index >= 0:
            painter.setPen(themed_color("#292936"))
            painter.drawText(self.rect().adjusted(4, 0, -25, 0), Qt.AlignCenter,
                             self._items[self._index][0])
        painter.setPen(QPen(themed_color("#8c8590"), 1.5))
        x, y = self.width() - 15, self.height() // 2
        painter.drawLine(x - 4, y - 2, x, y + 2)
        painter.drawLine(x, y + 2, x + 4, y - 2)
        painter.end()


class RoundedMenu(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent, Qt.Popup | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setMouseTracking(True)
        self._actions: list[QAction] = []
        self._submenus: dict[QAction, RoundedMenu] = {}
        self._rows: list[tuple[QAction, QRectF]] = []
        self._hovered: QAction | None = None
        self._selected: QAction | None = None
        self._loop: QEventLoop | None = None
        self._parent_menu: RoundedMenu | None = None
        self._open_child: RoundedMenu | None = None
        self._title = ""

    def setTitle(self, title: str):
        self._title = title

    def title(self) -> str:
        return self._title

    def addAction(self, label):
        action = label if isinstance(label, QAction) else QAction(label, self)
        self._actions.append(action)
        return action

    def addActions(self, actions):
        for action in actions: self.addAction(action)

    def actions(self):
        return list(self._actions)

    def addSeparator(self):
        action = QAction(self)
        action.setSeparator(True)
        self._actions.append(action)
        return action

    def addMenu(self, submenu):
        action = self.addAction(submenu.title())
        self._submenus[action] = submenu
        submenu._parent_menu = self
        return action

    def _layout_rows(self):
        metrics = self.fontMetrics()
        width = max(self.minimumWidth(), max((metrics.horizontalAdvance(a.text().replace("&", "")) for a in self._actions), default=40) + 48, 96)
        y = 6
        rows = []
        for action in self._actions:
            height = 10 if action.isSeparator() else 30
            rows.append((action, QRectF(5, y, width - 10, height)))
            y += height
        self._rows = rows
        self.resize(width, y + 6)

    def popup(self, pos):
        self._selected = None
        self._layout_rows()
        screen = QGuiApplication.screenAt(pos) or QGuiApplication.primaryScreen()
        available = screen.availableGeometry()
        x = min(max(pos.x(), available.left()), available.right() - self.width() + 1)
        y = min(max(pos.y(), available.top()), available.bottom() - self.height() + 1)
        self.move(x, y)
        self.show()
        self.raise_()
        self.setFocus(Qt.PopupFocusReason)

    def exec(self, pos):
        self.popup(pos)
        self._loop = QEventLoop(self)
        self._loop.exec()
        self._loop = None
        return self._selected

    def _root(self):
        menu = self
        while menu._parent_menu is not None: menu = menu._parent_menu
        return menu

    def _choose(self, action):
        root = self._root()
        root._selected = action
        if root._open_child: root._open_child.close()
        root.close()
        action.trigger()

    def _action_at(self, point):
        return next((a for a, rect in self._rows if rect.contains(point) and not a.isSeparator()), None)

    def _open_submenu(self, action):
        child = self._submenus.get(action)
        if child is None: return False
        if self._open_child and self._open_child is not child: self._open_child.close()
        self._open_child = child
        rect = next(rect for a, rect in self._rows if a is action)
        child.popup(self.mapToGlobal(QPoint(self.width() - 2, int(rect.top()))))
        return True

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(themed_color("#ffffff"))
        painter.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1), 11, 11)
        for action, rect in self._rows:
            if action.isSeparator():
                painter.setPen(QPen(themed_color("#eee9ed"), 1))
                painter.drawLine(QPointF(rect.left() + 5, rect.center().y()), QPointF(rect.right() - 5, rect.center().y()))
                painter.setPen(Qt.NoPen)
                continue
            if action is self._hovered and action.isEnabled():
                painter.setBrush(theme_tint(12))
                painter.drawRoundedRect(rect.adjusted(2, 1, -2, -1), 6, 6)
            swatch = action.data()
            has_swatch = isinstance(swatch, str) and swatch in BOARD_COLORS
            if has_swatch:
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(swatch))
                painter.drawEllipse(QPointF(rect.left() + 15, rect.center().y()), 4, 4)
            painter.setPen(themed_color("#292936" if action.isEnabled() else "#aaa4ad"))
            painter.drawText(rect.adjusted(27 if has_swatch else 12, 0, -20, 0),
                             Qt.AlignVCenter | Qt.AlignLeft, action.text().replace("&", ""))
            if action.isCheckable() and action.isChecked():
                painter.drawText(rect.adjusted(0, 0, -12, 0), Qt.AlignVCenter | Qt.AlignRight, "✓")
            if action in self._submenus:
                painter.drawText(rect.adjusted(0, 0, -12, 0), Qt.AlignVCenter | Qt.AlignRight, "›")
            painter.setPen(Qt.NoPen)
        painter.end()

    def mouseMoveEvent(self, event):
        hovered = self._action_at(event.position())
        if hovered is not self._hovered:
            self._hovered = hovered
            self.update()
            if hovered in self._submenus:
                QTimer.singleShot(180, lambda action=hovered: self._open_submenu(action) if self._hovered is action else None)

    def mouseReleaseEvent(self, event):
        action = self._action_at(event.position())
        if event.button() == Qt.LeftButton and action and action.isEnabled():
            if not self._open_submenu(action): self._choose(action)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.close(); return
        selectable = [a for a in self._actions if not a.isSeparator() and a.isEnabled()]
        if event.key() in (Qt.Key_Down, Qt.Key_Up) and selectable:
            index = selectable.index(self._hovered) if self._hovered in selectable else (-1 if event.key() == Qt.Key_Down else 0)
            self._hovered = selectable[(index + (1 if event.key() == Qt.Key_Down else -1)) % len(selectable)]
            self.update(); return
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Right) and self._hovered:
            if not self._open_submenu(self._hovered): self._choose(self._hovered)
            return
        if event.key() == Qt.Key_Left and self._parent_menu:
            self.close(); self._parent_menu.setFocus(); return
        super().keyPressEvent(event)

    def hideEvent(self, event):
        if self._open_child:
            self._open_child.close()
            self._open_child = None
        if self._loop and self._loop.isRunning(): self._loop.quit()
        super().hideEvent(event)

class RoundedPanel(QFrame):
    def __init__(self):
        super().__init__()
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.backdrop = QPixmap()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        app = QApplication.instance()
        bounds = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        shape = QPainterPath()
        shape.addRoundedRect(bounds, 22, 22)
        painter.setClipPath(shape)
        if not self.backdrop.isNull():
            painter.drawPixmap(self.rect(), self.backdrop)
        surface = QColor("#26252b" if dark_mode() else "#f7f5f6")
        surface.setAlpha(255 if self.property("solid_surface") else round(255 * int(app.property("acrylic_opacity") or 70) / 100))
        painter.fillPath(shape, surface)
        sheen = QLinearGradient(0, 0, 0, self.height())
        sheen.setColorAt(0, QColor(255, 255, 255, 18 if dark_mode() else 32))
        sheen.setColorAt(0.32, QColor(255, 255, 255, 4 if dark_mode() else 7))
        sheen.setColorAt(1, QColor(0, 0, 0, 16 if dark_mode() else 10))
        painter.fillPath(shape, sheen)
        painter.setClipping(False)
        border = QColor(234, 231, 227, 52) if dark_mode() else QColor(255, 255, 255, 145)
        painter.setPen(QPen(border, 1))
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(bounds, 22, 22)
        painter.end()


def capture_backdrop_behind(window: QWidget) -> QPixmap:
    """Capture the changing desktop beneath the shelf without capturing the shelf itself."""
    if os.name != "nt" or QGuiApplication.platformName() != "windows":
        return QPixmap()
    screen = QGuiApplication.screenAt(window.geometry().center()) or QGuiApplication.primaryScreen()
    if screen is None:
        return QPixmap()
    global_pos = window.panel.mapToGlobal(QPoint(0, 0))
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    set_affinity = user32.SetWindowDisplayAffinity
    set_affinity.argtypes = (ctypes.wintypes.HWND, ctypes.wintypes.DWORD)
    set_affinity.restype = ctypes.wintypes.BOOL
    hwnd = int(window.winId())
    try:
        if not set_affinity(hwnd, 0x11):  # WDA_EXCLUDEFROMCAPTURE
            return QPixmap()
        origin = screen.geometry().topLeft()
        pos = global_pos - origin
        shot = screen.grabWindow(0, pos.x(), pos.y(), window.panel.width(), window.panel.height())
    except (OSError, RuntimeError, ValueError):
        return QPixmap()
    finally:
        try:
            set_affinity(hwnd, 0)  # Keep ordinary screenshots and screen sharing usable.
        except (OSError, RuntimeError, ValueError):
            pass
    if shot.isNull():
        return QPixmap()
    image = shot.toImage().scaled(max(1, shot.width() // 28), max(1, shot.height() // 28),
                                  Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    return QPixmap.fromImage(image.scaled(window.panel.size(), Qt.IgnoreAspectRatio,
                                         Qt.SmoothTransformation))


def exec_standard_rounded_menu(widget, event):
    original = widget.createStandardContextMenu()
    menu = RoundedMenu(widget)
    menu.addActions(original.actions())
    menu.exec(event.globalPos())
    menu.deleteLater()
    original.deleteLater()


class RoundedLineEdit(QLineEdit):
    def contextMenuEvent(self, event):
        exec_standard_rounded_menu(self, event)


class SearchField(RoundedLineEdit):
    expand_requested = Signal()
    collapse_requested = Signal()

    def __init__(self):
        super().__init__()
        self.setObjectName("searchField")
        self.setFixedHeight(34)
        self.setFixedWidth(34)
        self.setTextMargins(35, 0, 8, 0)
        self.expanded = False
        self.set_expanded(False)

    def set_expanded(self, expanded: bool):
        self.expanded = expanded
        self.setReadOnly(not expanded)
        self.setPlaceholderText(tr("搜索剪贴板  Ctrl + F") if expanded else "")
        self.setToolTip(tr("点击放大镜收起搜索") if expanded else tr("展开搜索（Ctrl + F）"))
        self.setCursor(Qt.IBeamCursor if expanded else Qt.PointingHandCursor)
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(theme_accent() if self.expanded and self.hasFocus() else themed_color("#e5e0e5"), 1))
        painter.setBrush(themed_color("#ffffff"))
        progress = max(0.0, min(1.0, (self.width() - 34) / 201))
        radius = 17 - 7 * progress
        painter.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1), radius, radius)
        painter.end()
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        pen = QPen(themed_color("#807b86"), 1.8)
        pen.setCapStyle(Qt.RoundCap)
        painter.setPen(pen)
        painter.drawEllipse(QRectF(9.5, 9.5, 11, 11))
        painter.drawLine(QPointF(19.5, 19.5), QPointF(24.5, 24.5))
        painter.end()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and (not self.expanded or event.position().x() < 32):
            (self.collapse_requested if self.expanded else self.expand_requested).emit()
            event.accept()
            return
        super().mousePressEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape and self.expanded:
            self.collapse_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class RoundedTextEdit(QTextEdit):
    def contextMenuEvent(self, event):
        exec_standard_rounded_menu(self, event)


class RecordingStatusButton(QPushButton):
    def __init__(self):
        super().__init__()
        self.setFixedSize(34, 34)
        self.setCursor(Qt.PointingHandCursor)
        self.set_paused(False)

    def set_paused(self, paused: bool):
        self.paused = paused
        if paused:
            self.state_text = tr("已暂停记录")
            self.indicator_color = themed_color("#d6a13d")
            self.setToolTip(tr("记录已暂停，点击恢复"))
        else:
            self.state_text = tr("正在记录")
            self.indicator_color = themed_color("#43aa6a")
            self.setToolTip(tr("正在记录，点击暂停"))
        self.setAccessibleName(self.state_text)
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        active = self.underMouse()
        background = "#ffefd2" if active and self.paused else "#ddf1e2" if active else "#fff6e5" if self.paused else "#eaf7ed"
        border = "#f0dfb9" if self.paused else "#d5ebda"
        painter.setPen(QPen(themed_color(border), 1))
        painter.setBrush(themed_color(background))
        painter.drawEllipse(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1))
        painter.setPen(Qt.NoPen)
        painter.setBrush(self.indicator_color)
        painter.drawEllipse(QPointF(self.width() / 2, self.height() / 2), 4.2, 4.2)
        painter.end()

    def enterEvent(self, event):
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.update()
        super().leaveEvent(event)


class BoardTabButton(QPushButton):
    def __init__(self, label: str, color: str, selected: bool):
        super().__init__(label)
        self.indicator_color = QColor(color)
        self.selected = selected
        self.setFixedHeight(31)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.setCursor(Qt.PointingHandCursor)

    def sizeHint(self):
        return QSize(max(58, self.fontMetrics().horizontalAdvance(self.text()) + 40), 31)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        pen = QPen(selection_accent() if self.selected else themed_color("#e6e2e6"), 1.6 if self.selected else 1)
        pen.setJoinStyle(Qt.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(theme_tint(28 if dark_mode() else 13) if self.selected else themed_color("#f9f9fa" if self.underMouse() else "#ffffff"))
        painter.drawRoundedRect(QRectF(1.5, 1.5, self.width() - 3, self.height() - 3), 9, 9)
        painter.setPen(Qt.NoPen)
        painter.setBrush(self.indicator_color)
        painter.drawEllipse(QPointF(14, self.height() / 2), 3.5, 3.5)
        font = self.font()
        font.setBold(self.selected)
        painter.setFont(font)
        painter.setPen(QColor("#b9d5ff") if self.selected and dark_mode() else theme_accent() if self.selected else themed_color("#202026"))
        painter.drawText(QRectF(25, 0, self.width() - 33, self.height()),
                         Qt.AlignLeft | Qt.AlignVCenter, self.text())
        painter.end()


class HeaderIconButton(QPushButton):
    def __init__(self, symbol: str):
        super().__init__()
        self.symbol = symbol
        self.setFixedSize(34, 34)
        self.setCursor(Qt.PointingHandCursor)
        if symbol == "pin": self.setCheckable(True)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        checked = self.symbol == "pin" and self.isChecked()
        painter.setPen(QPen(theme_accent().lighter(155) if checked else themed_color("#e5e0e5"), 1))
        painter.setBrush(theme_tint(13) if checked else themed_color("#f7f3f6" if self.underMouse() else "#fff"))
        painter.drawEllipse(QRectF(0.5, 0.5, 33, 33))
        icon_pen = QPen(theme_accent() if checked else themed_color("#807b86"), 1.8)
        icon_pen.setCapStyle(Qt.RoundCap)
        icon_pen.setJoinStyle(Qt.RoundJoin)
        painter.setPen(icon_pen)
        painter.setBrush(Qt.NoBrush)
        if self.symbol == "search":
            painter.drawEllipse(QRectF(9.5, 9.5, 11, 11))
            painter.drawLine(QPointF(19.5, 19.5), QPointF(24.5, 24.5))
        else:
            # Match the rounded pushpin shown in the design reference.
            painter.save()
            painter.translate(9, 9)
            painter.scale(16 / 24, 16 / 24)
            painter.setPen(QPen(theme_accent() if checked else themed_color("#807b86"), 2,
                                Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            head = QPainterPath(QPointF(9, 10.76))
            head.lineTo(9, 7)
            head.cubicTo(9, 6.45, 8.55, 6, 8, 6)
            head.cubicTo(6.9, 6, 6, 5.1, 6, 4)
            head.cubicTo(6, 2.9, 6.9, 2, 8, 2)
            head.lineTo(16, 2)
            head.cubicTo(17.1, 2, 18, 2.9, 18, 4)
            head.cubicTo(18, 5.1, 17.1, 6, 16, 6)
            head.cubicTo(15.45, 6, 15, 6.45, 15, 7)
            head.lineTo(15, 10.76)
            head.cubicTo(15, 11.52, 15.43, 12.21, 16.11, 12.55)
            head.lineTo(17.89, 13.45)
            head.cubicTo(18.57, 13.79, 19, 14.48, 19, 15.24)
            head.lineTo(19, 16)
            head.cubicTo(19, 16.55, 18.55, 17, 18, 17)
            head.lineTo(6, 17)
            head.cubicTo(5.45, 17, 5, 16.55, 5, 16)
            head.lineTo(5, 15.24)
            head.cubicTo(5, 14.48, 5.43, 13.79, 6.11, 13.45)
            head.lineTo(7.89, 12.55)
            head.cubicTo(8.57, 12.21, 9, 11.52, 9, 10.76)
            painter.drawPath(head)
            painter.drawLine(QPointF(12, 17), QPointF(12, 23.5))
            painter.restore()
        painter.end()

    def enterEvent(self, event):
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.update()
        super().leaveEvent(event)


class HeaderTextButton(QPushButton):
    def __init__(self, label: str):
        super().__init__(label)
        self.setFixedSize(max(52, self.fontMetrics().horizontalAdvance(label) + 20), 34)
        self.setCursor(Qt.PointingHandCursor)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(themed_color("#e5e0e5"), 1))
        painter.setBrush(themed_color("#f7f3f6" if self.underMouse() else "#fff"))
        painter.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1), 10, 10)
        painter.setPen(themed_color("#746d78"))
        painter.drawText(self.rect(), Qt.AlignCenter, self.text())
        painter.end()

    def enterEvent(self, event):
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.update()
        super().leaveEvent(event)


class ShelfScrollArea(QScrollArea):
    def wheelEvent(self, event):
        # A horizontal shelf uses both mouse wheels and trackpad swipes for navigation.
        pixel = event.pixelDelta()
        angle = event.angleDelta()
        delta = pixel.x() or pixel.y()
        if not delta:
            delta = round((angle.x() or angle.y()) * 0.8)
        bar = self.horizontalScrollBar()
        if delta and bar.maximum():
            bar.setValue(bar.value() - delta)
        event.accept()


class SelectionOutline(QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.selected = False
        self.drop_before: bool | None = None

    def set_state(self, selected: bool | None = None, drop_before: bool | None = None):
        if selected is not None: self.selected = selected
        self.drop_before = drop_before
        self.setVisible(self.selected or self.drop_before is not None)
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setBrush(Qt.NoBrush)
        if self.selected:
            pen = QPen(selection_accent(), 1.6)
            pen.setJoinStyle(Qt.RoundJoin)
            painter.setPen(pen)
            painter.drawRoundedRect(QRectF(1.5, 1.5, self.width() - 3, self.height() - 3), 14, 14)
        if self.drop_before is not None:
            painter.setPen(QPen(selection_accent().darker(115), 4, Qt.SolidLine, Qt.RoundCap))
            x = 3 if self.drop_before else self.width() - 3
            painter.drawLine(QPointF(x, 12), QPointF(x, self.height() - 12))
        painter.end()


class TypeChip(QLabel):
    def __init__(self, text: str, kind: str, tint: str):
        super().__init__(text)
        self.kind = kind
        self.tint = QColor(tint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAlignment(Qt.AlignCenter)
        font = self.font(); font.setPixelSize(10); font.setWeight(QFont.ExtraBold)
        self.setFont(font)
        self.setFixedHeight(22)
        self.setFixedWidth(max(38, self.fontMetrics().horizontalAdvance(text) + 18))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        fill = QColor(self.tint)
        if self.kind != "text":
            fill.setAlpha(205 if dark_mode() else 170)
        painter.setPen(Qt.NoPen)
        painter.setBrush(fill)
        painter.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1), 7, 7)
        painter.setPen(QColor("#f5f1ec" if dark_mode() or self.kind == "code" else "#302d36"))
        painter.drawText(self.rect(), Qt.AlignCenter, self.text())
        painter.end()


class FileNameTooltip(QWidget):
    """Opaque, rounded filename popup that does not inherit the system tooltip skin."""

    def __init__(self, filename: str, parent: QWidget):
        super().__init__(parent, Qt.ToolTip | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 9, 12, 9)
        label = QLabel(filename)
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        label.setFixedWidth(min(320, max(150, label.fontMetrics().horizontalAdvance(filename) + 2)))
        label.setStyleSheet("background:transparent;color:#292936;font-size:12px;")
        layout.addWidget(label)
        self.adjustSize()

    def show_near(self, card: QWidget):
        center = card.mapToGlobal(QPoint(card.width() // 2, 0))
        screen = QGuiApplication.screenAt(center) or QGuiApplication.primaryScreen()
        bounds = screen.availableGeometry()
        x = center.x() - self.width() // 2
        y = center.y() - self.height() - 8
        if y < bounds.top() + 6:
            y = card.mapToGlobal(QPoint(0, card.height() + 8)).y()
        x = max(bounds.left() + 6, min(x, bounds.right() - self.width() - 6))
        y = max(bounds.top() + 6, min(y, bounds.bottom() - self.height() - 6))
        self.move(x, y)
        self.show()
        self.raise_()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setBrush(QColor("#ffffff"))
        painter.setPen(QPen(QColor("#d9dde2"), 1))
        painter.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1), 10, 10)
        painter.end()


class Card(QFrame):
    clicked = Signal(int)
    menu_requested = Signal(int, object)
    key_requested = Signal(object)
    drop_requested = Signal(int, int, bool)
    drag_finished = Signal()

    def __init__(self, clip, image_data: bytes | None = None):
        super().__init__(); self.clip = clip
        self.setObjectName("card"); self.setFixedSize(CARD_WIDTH, CARD_HEIGHT); self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAcceptDrops(True)
        self.drag_enabled = False
        self._press_pos = None
        self._dragging = False
        self._file_name = ""
        self._file_name_label = None
        self._file_tooltip = None
        outer = QVBoxLayout(self); outer.setContentsMargins(0, 0, 0, 0); outer.setSpacing(0)
        kind = clip["kind"]
        surface, chip_color = card_palette(kind)
        surface_color = QColor(surface)
        lit = surface_color.lighter(130 if dark_mode() else 104).name()
        shade = surface_color.darker(115 if dark_mode() else 105).name()
        face = (f"qlineargradient(x1:0,y1:0,x2:1,y2:1,"
                f"stop:0 {lit},stop:0.52 {surface},stop:1 {shade})")
        edge = "rgba(255,255,255,0.08)" if dark_mode() else "rgba(45,50,60,0.08)"
        hover = selection_accent().name()
        self.setStyleSheet(f"QFrame#card {{ background:{face};border:1px solid {edge};border-radius:15px; }}"
                           f"QFrame#card:hover {{ border-color:{hover}; }}")
        unit = QFrame(); unit.setObjectName("previewUnit")
        unit.setStyleSheet("QFrame#previewUnit { background:transparent; }")
        unit.setFixedHeight(CARD_HEIGHT - 32)
        unit_layout = QVBoxLayout(unit); unit_layout.setContentsMargins(0, 0, 0, 0); unit_layout.setSpacing(0)
        header = QFrame(); header.setStyleSheet("background:transparent;"); header.setFixedHeight(37)
        header_layout = QHBoxLayout(header); header_layout.setContentsMargins(11, 10, 11, 5)
        type_name = tr(KIND_NAMES.get(kind, kind))
        head = TypeChip(type_name, kind, chip_color)
        header_layout.addWidget(head); header_layout.addStretch(1)
        unit_layout.addWidget(header)
        body = QFrame(); body.setStyleSheet("background:transparent;")
        b = QVBoxLayout(body); b.setContentsMargins(11, 4, 11, 6)
        custom_name = (clip["user_title"] if "user_title" in clip.keys() else None) or ""
        if custom_name and kind not in ("link", "files"):
            custom_label = QLabel()
            custom_label.setTextFormat(Qt.PlainText)
            custom_label.setFixedHeight(18)
            custom_font = custom_label.font()
            custom_font.setPixelSize(11)
            custom_font.setWeight(QFont.DemiBold)
            custom_label.setFont(custom_font)
            custom_label.setText(custom_label.fontMetrics().elidedText(custom_name, Qt.ElideRight, CARD_WIDTH - 32))
            custom_label.setToolTip(custom_name)
            custom_label.setStyleSheet(themed_css("background:transparent;color:#292936;"))
            b.addWidget(custom_label)
        preview = QLabel(); preview.setObjectName("preview"); preview.setWordWrap(True)
        preview.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        if kind == "image":
            preview.setAlignment(Qt.AlignCenter)
            if image_data:
                pixmap = QPixmap(); pixmap.loadFromData(image_data)
                preview.setPixmap(pixmap.scaled(CARD_WIDTH - 26, 80 if custom_name else 100,
                                                Qt.KeepAspectRatio, Qt.SmoothTransformation))
            else:
                preview.setText(tr("▧  图片预览"))
            preview.setStyleSheet(f"background:transparent;color:{'#deb0c1' if dark_mode() else '#be778e'};font-size:15px;")
        elif kind == "color":
            color = clip["text_data"].strip(); color = color if color.startswith("#") else "#" + color
            preview.setText(color.upper()); preview.setAlignment(Qt.AlignCenter)
            preview.setStyleSheet(f"background:{color};border-radius:7px;color:{'#fff' if QColor(color).lightness()<140 else '#25212a'};font-weight:800;")
        elif kind == "files":
            file_paths = json.loads(clip["files_data"])
            path = file_paths[0] if file_paths else ""
            file_box = QFrame(); file_box.setObjectName("filePreview")
            file_box.setStyleSheet("QFrame#filePreview { background:transparent; }")
            file_layout = QVBoxLayout(file_box)
            file_layout.setContentsMargins(0, 0, 0, 0)
            file_layout.setSpacing(2)
            file_layout.setAlignment(Qt.AlignVCenter)
            file_icon = QLabel(); file_icon.setObjectName("fileIcon")
            file_icon.setFixedHeight(66)
            file_icon.setAlignment(Qt.AlignCenter)
            file_icon.setPixmap(file_type_icon(path, len(file_paths), compact=True))
            file_icon.setStyleSheet("background:transparent;")
            file_layout.addWidget(file_icon)
            file_name = QLabel(); file_name.setObjectName("fileName")
            file_name.setTextFormat(Qt.PlainText)
            file_name.setFixedHeight(18)
            file_name.setAlignment(Qt.AlignCenter)
            font = file_name.font(); font.setPixelSize(11); font.setWeight(QFont.DemiBold)
            file_name.setFont(font)
            filename = Path(path).name if path else tr("文件")
            shown_name = custom_name or filename
            file_name.setText(file_name.fontMetrics().elidedText(
                shown_name, Qt.ElideRight if custom_name else Qt.ElideMiddle, CARD_WIDTH - 34))
            if file_name.text() != shown_name or custom_name:
                self._file_name = f"{shown_name}\n{filename}" if custom_name else filename
                self._file_name_label = file_name
                file_name.setToolTip(self._file_name)
                file_name.installEventFilter(self)
            file_name.setStyleSheet(f"background:transparent;color:{'#f2eee7' if dark_mode() else '#423b35'};")
            file_layout.addWidget(file_name)
            preview = file_box
        elif kind == "link":
            name, host, glyph, color = link_identity(clip["text_data"])
            name = display_title(clip)
            site = clip["preview_site"] or link_identity(clip["text_data"])[0]
            link_box = QFrame()
            link_box.setObjectName("linkPreview")
            link_box.setStyleSheet("QFrame#linkPreview { background:transparent; }")
            link_layout = QVBoxLayout(link_box)
            link_layout.setContentsMargins(0, 1, 0, 1)
            link_layout.setSpacing(2)
            link_layout.setAlignment(Qt.AlignBottom)
            badge = QLabel(glyph)
            badge.setAlignment(Qt.AlignCenter)
            badge.setFixedSize(34, 34)
            if clip["preview_icon"]:
                icon_image = QPixmap(); icon_image.loadFromData(clip["preview_icon"])
                if not icon_image.isNull():
                    badge.setPixmap(link_icon_tile(icon_image))
                else:
                    badge.setText(glyph)
                badge.setStyleSheet("background:transparent;")
            else:
                badge.setStyleSheet(f"background:{color};color:white;border-radius:8px;font-size:14px;font-weight:800;")
            link_layout.addWidget(badge)
            name_label = QLabel(name)
            name_label.setTextFormat(Qt.PlainText)
            name_label.setWordWrap(False)
            name_label.setFixedHeight(30)
            name_font = name_label.font(); name_font.setPixelSize(12); name_font.setWeight(QFont.Bold)
            name_label.setFont(name_font)
            name_label.setStyleSheet(f"background:transparent;color:{'#f1f6f2' if dark_mode() else '#25483f'};")
            name_label.setText(two_line_elided(name, name_font, CARD_WIDTH - 34))
            if name_label.text().replace("\n", " ") != " ".join(name.split()):
                name_label.setToolTip(compact_tooltip(name))
            link_layout.addWidget(name_label)
            domain = QLabel(site if site != name else host)
            domain.setTextFormat(Qt.PlainText)
            domain.setWordWrap(False)
            domain.setFixedHeight(14)
            domain.setStyleSheet(f"background:transparent;font-size:10px;color:{'#9eb6aa' if dark_mode() else '#63877d'};")
            full_domain = domain.text()
            domain.setText(domain.fontMetrics().elidedText(full_domain, Qt.ElideRight, CARD_WIDTH - 34))
            if domain.text() != full_domain:
                domain.setToolTip(full_domain)
            link_layout.addWidget(domain)
            preview = link_box
        else:
            value = clip["text_data"].strip()
            preview.setText(value[:230] + ("…" if len(value) > 230 else ""))
            if kind == "code": preview.setStyleSheet("background:transparent;color:#ffffff;font-family:Consolas;font-size:10px;")
            elif kind == "markdown":
                preview.setStyleSheet(f"background:transparent;color:{'#d8e4ef' if dark_mode() else '#344b63'};font-family:Consolas;font-size:10px;")
            else:
                preview.setStyleSheet(f"background:transparent;color:{'#f1f0ed' if dark_mode() else '#302d36'};font-size:13px;")
        preview.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding); b.addWidget(preview)
        unit_layout.addWidget(body, 1)
        outer.addWidget(unit)
        foot = QFrame(); foot.setFixedHeight(32); foot.setStyleSheet("background:transparent;")
        fl = QVBoxLayout(foot); fl.setContentsMargins(10, 4, 10, 8); fl.setSpacing(0)
        age = max(0, now() - clip["captured_at"])
        when = tr("刚刚") if age < 60 else f"{age//60}{tr(' 分钟前')}" if age < 3600 else f"{age//3600}{tr(' 小时前')}" if age < 86400 else f"{age//86400}{tr(' 天前')}"
        meta = QLabel(friendly_source(clip["source"]) + " · " + when + ("  ◆" if clip["board_id"] else "")); meta.setObjectName("meta")
        meta.setStyleSheet(f"background:transparent;color:{'#b8b7b2' if dark_mode() else '#77727c'};font-size:10px;")
        meta.setFixedHeight(16)
        meta.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        fl.addWidget(meta, alignment=Qt.AlignRight | Qt.AlignTop)
        outer.addWidget(foot)
        self.outline = SelectionOutline(self)
        self.outline.setGeometry(self.rect())
        self.outline.hide()

    def set_selected(self, selected: bool):
        self.setProperty("selected", selected)
        self.outline.set_state(selected=selected)
        if self.outline.isVisible(): self.outline.raise_()

    def eventFilter(self, watched, event):
        if watched is self._file_name_label:
            if event.type() == QEvent.ToolTip:
                if self._file_tooltip is None:
                    self._file_tooltip = FileNameTooltip(self._file_name, self)
                self._file_tooltip.show_near(self)
                return True
            if event.type() in (QEvent.Leave, QEvent.Hide) and self._file_tooltip is not None:
                self._file_tooltip.hide()
        return super().eventFilter(watched, event)

    def hideEvent(self, event):
        if self._file_tooltip is not None:
            self._file_tooltip.hide()
        super().hideEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._press_pos = event.position().toPoint()
            self._dragging = False
            event.accept()
            return
        if event.button() == Qt.RightButton: self.menu_requested.emit(self.clip["id"], event.globalPosition().toPoint())
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if (self.drag_enabled and self._press_pos is not None and event.buttons() & Qt.LeftButton
                and (event.position().toPoint() - self._press_pos).manhattanLength() >= QApplication.startDragDistance()):
            self._dragging = True
            mime = QMimeData()
            mime.setData("application/x-clipnest-board-card", f"{self.clip['board_id']}:{self.clip['id']}".encode())
            drag = QDrag(self)
            drag.setMimeData(mime)
            drag.setPixmap(self.grab())
            drag.setHotSpot(self._press_pos)
            drag.exec(Qt.MoveAction)
            self._press_pos = None
            self._dragging = False
            self.drag_finished.emit()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            if self._press_pos is not None and not self._dragging and self.rect().contains(event.position().toPoint()):
                self.clicked.emit(self.clip["id"])
            self._press_pos = None
            self._dragging = False
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _drag_source(self, event):
        if not self.drag_enabled or not event.mimeData().hasFormat("application/x-clipnest-board-card"):
            return None
        try:
            board_id, clip_id = bytes(event.mimeData().data("application/x-clipnest-board-card")).decode().split(":")
            if int(board_id) == self.clip["board_id"] and int(clip_id) != self.clip["id"]:
                return int(clip_id)
        except (ValueError, UnicodeError):
            pass
        return None

    def dragEnterEvent(self, event):
        if self._drag_source(event) is None: event.ignore(); return
        event.acceptProposedAction()
        self.outline.set_state(drop_before=event.position().x() < self.width() / 2)
        self.outline.raise_()

    def dragMoveEvent(self, event):
        if self._drag_source(event) is None: event.ignore(); return
        event.acceptProposedAction()
        self.outline.set_state(drop_before=event.position().x() < self.width() / 2)

    def dragLeaveEvent(self, event):
        self.outline.set_state()
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        source = self._drag_source(event)
        before = event.position().x() < self.width() / 2
        self.outline.set_state()
        if source is None: event.ignore(); return
        event.acceptProposedAction()
        self.drop_requested.emit(source, self.clip["id"], before)

    def keyPressEvent(self, event):
        self.key_requested.emit(event)


class SettingsCheckBox(QCheckBox):
    def __init__(self, text: str, parent=None):
        super().__init__(text, parent)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(50, 34)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.setAttribute(Qt.WA_Hover)

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        checked = self.isChecked()
        enabled = self.isEnabled()
        accent = theme_accent()
        if self.underMouse():
            painter.fillRect(self.rect().adjusted(0, 0, 0, -1), themed_color("#f9f9fa"))
        track = QRectF(6, (self.height() - 22) / 2, 38, 22)
        painter.setPen(Qt.NoPen)
        painter.setBrush(accent if checked and enabled else themed_color("#a9a5af"))
        painter.drawRoundedRect(track, 11, 11)
        painter.setBrush(QColor("#ffffff"))
        thumb_x = track.right() - 20 if checked else track.left() + 2
        painter.drawEllipse(QRectF(thumb_x, track.top() + 2, 18, 18))
        painter.end()


class UpdateActionButton(QPushButton):
    """The check button itself becomes the download progress indicator."""

    def __init__(self):
        super().__init__(tr("检查更新"))
        self.download_percent = None

    def set_download_percent(self, percent: int | None):
        self.download_percent = None if percent is None else max(0, min(100, percent))
        if percent is None:
            self.setMinimumWidth(0)
            self.setMaximumWidth(16777215)
            self.setText(tr("检查更新"))
        else:
            self.setFixedWidth(210)
            self.setText(f"{tr('正在下载 ')}{self.download_percent}%")
        self.updateGeometry()
        self.update()

    def paintEvent(self, event):
        if self.download_percent is None:
            return super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        bounds = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        shape = QPainterPath()
        shape.addRoundedRect(bounds, 9, 9)
        accent = theme_accent()
        painter.fillPath(shape, theme_tint(16))
        painter.setClipPath(shape)
        fill = QRectF(bounds.left(), bounds.top(), bounds.width() * self.download_percent / 100, bounds.height())
        painter.fillRect(fill, accent)
        painter.setClipping(False)
        painter.setPen(QPen(accent, 1))
        painter.drawPath(shape)
        font = painter.font()
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(themed_color("#292936"))
        painter.drawText(self.rect(), Qt.AlignCenter, self.text())
        painter.setClipRect(fill)
        painter.setPen(QColor("#ffffff"))
        painter.drawText(self.rect(), Qt.AlignCenter, self.text())
        painter.end()


class UpdateBridge(QObject):
    checked = Signal(object)
    progress = Signal(int, int)
    downloaded = Signal(object)


class SettingsCloseButton(QPushButton):
    """Paint a centered close mark inside a visible, rounded button."""

    def __init__(self):
        super().__init__()
        self.setObjectName("settingsClose")
        self.setAccessibleName(tr("关闭"))
        self.setFixedSize(32, 32)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        bounds = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        shape = QPainterPath()
        shape.addRoundedRect(bounds, 9, 9)
        fill = "#eee9ed" if self.isDown() else "#f1eef2" if self.underMouse() else "#ffffff"
        painter.fillPath(shape, themed_color(fill))
        painter.setPen(QPen(themed_color("#e5e0e5"), 1))
        painter.drawPath(shape)
        pen = QPen(themed_color("#292936"), 1.6)
        pen.setCapStyle(Qt.RoundCap)
        painter.setPen(pen)
        center = bounds.center()
        offset = 3.4
        painter.drawLine(QPointF(center.x() - offset, center.y() - offset),
                         QPointF(center.x() + offset, center.y() + offset))
        painter.drawLine(QPointF(center.x() + offset, center.y() - offset),
                         QPointF(center.x() - offset, center.y() + offset))
        painter.end()


class AppDialog(QDialog):
    """Shared rounded shell for ClipNest-owned preview and message windows."""

    def __init__(self, parent, title: str, subtitle: str = "", width: int = 600):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setObjectName("appDialog")
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setMinimumWidth(width)
        self._drag_offset = None
        window = QVBoxLayout(self)
        window.setContentsMargins(1, 1, 1, 1)
        self.surface = RoundedPanel()
        self.surface.setProperty("solid_surface", True)
        window.addWidget(self.surface)
        outer = QVBoxLayout(self.surface)
        outer.setContentsMargins(20, 15, 20, 18)
        outer.setSpacing(12)
        self.drag_header = QFrame()
        self.drag_header.setFixedHeight(43 if subtitle else 36)
        self.drag_header.installEventFilter(self)
        head = QHBoxLayout(self.drag_header)
        head.setContentsMargins(0, 0, 0, 0)
        headings = QVBoxLayout()
        headings.setSpacing(2)
        heading = QLabel(title)
        heading.setStyleSheet("font-size:16px;font-weight:800;background:transparent;")
        heading.setAttribute(Qt.WA_TransparentForMouseEvents)
        headings.addWidget(heading)
        if subtitle:
            detail = QLabel(subtitle)
            detail.setObjectName("subtle")
            detail.setAttribute(Qt.WA_TransparentForMouseEvents)
            headings.addWidget(detail)
        head.addLayout(headings, 1)
        close = SettingsCloseButton()
        close.clicked.connect(self.reject)
        head.addWidget(close, 0, Qt.AlignTop)
        outer.addWidget(self.drag_header)
        self.body = QVBoxLayout()
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(10)
        outer.addLayout(self.body, 1)
        self.footer = QHBoxLayout()
        self.footer.setContentsMargins(0, 0, 0, 0)
        self.footer.setSpacing(8)
        outer.addLayout(self.footer)

    def eventFilter(self, watched, event):
        if watched is self.drag_header:
            if event.type() == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
                self._drag_offset = event.globalPosition().toPoint() - self.pos()
                return True
            if event.type() == QEvent.MouseMove and self._drag_offset is not None:
                self.move(event.globalPosition().toPoint() - self._drag_offset)
                return True
            if event.type() == QEvent.MouseButtonRelease:
                self._drag_offset = None
                return True
        return super().eventFilter(watched, event)


def app_message(parent, title: str, message: str, confirm: bool = False) -> int:
    """Show short application messages without the Windows default title bar."""
    dialog = AppDialog(parent, title, width=470)
    label = QLabel(str(message))
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    label.setStyleSheet(themed_css("background:#ffffff;border:1px solid #e8e3e8;border-radius:14px;padding:15px;font-size:12px;"))
    dialog.body.addWidget(label)
    dialog.footer.addStretch(1)
    if confirm:
        cancel = QPushButton(tr("取消"))
        cancel.setObjectName("secondaryAction")
        cancel.clicked.connect(dialog.reject)
        dialog.footer.addWidget(cancel)
    accept = QPushButton(tr("继续") if confirm else tr("确定"))
    accept.setObjectName("accent")
    accept.clicked.connect(dialog.accept)
    dialog.footer.addWidget(accept)
    rows = max(1, (len(str(message)) + 33) // 34)
    dialog.resize(470, min(440, max(190, 130 + rows * 23)))
    return QMessageBox.Yes if dialog.exec() == QDialog.Accepted else QMessageBox.No


def app_warning(parent, title: str, message: str) -> int:
    return app_message(parent, title, message)


def app_information(parent, title: str, message: str) -> int:
    return app_message(parent, title, message)


def app_question(parent, title: str, message: str) -> int:
    return app_message(parent, title, message, confirm=True)


def app_input_text(parent, title: str, label: str, text: str = "") -> tuple[str, bool]:
    dialog = AppDialog(parent, title, width=430)
    caption = QLabel(label)
    dialog.body.addWidget(caption)
    field = QLineEdit()
    field.setText(text)
    field.selectAll()
    field.returnPressed.connect(dialog.accept)
    dialog.body.addWidget(field)
    dialog.footer.addStretch(1)
    cancel = QPushButton(tr("取消"))
    cancel.setObjectName("secondaryAction")
    cancel.clicked.connect(dialog.reject)
    dialog.footer.addWidget(cancel)
    save = QPushButton(tr("保存"))
    save.setObjectName("accent")
    save.clicked.connect(dialog.accept)
    dialog.footer.addWidget(save)
    dialog.resize(430, 205)
    QTimer.singleShot(0, field.setFocus)
    accepted = dialog.exec() == QDialog.Accepted
    return field.text(), accepted


class SettingsDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent); self.parent_app = parent
        self.page_surfaces = []
        self.help_details = []
        self.setWindowTitle(tr("ClipNest 设置"))
        self.setObjectName("settingsDialog")
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setFixedSize(690 if language() == "en" else 600, 590 if language() == "en" else 560)
        self._drag_offset = None
        window_layout = QVBoxLayout(self)
        window_layout.setContentsMargins(1, 1, 1, 1)
        self.surface = RoundedPanel()
        self.surface.setProperty("solid_surface", True)
        window_layout.addWidget(self.surface)
        outer = QVBoxLayout(self.surface); outer.setContentsMargins(20, 14, 20, 18); outer.setSpacing(11)
        header = QFrame(); header.setFixedHeight(38)
        self.drag_header = header
        header.installEventFilter(self)
        header_layout = QHBoxLayout(header); header_layout.setContentsMargins(0, 0, 0, 0)
        title = QLabel(tr("偏好设置")); title.setStyleSheet("font-size:20px;font-weight:800;")
        title.setAttribute(Qt.WA_TransparentForMouseEvents)
        header_layout.addWidget(title); header_layout.addStretch(1)
        close = SettingsCloseButton()
        close.clicked.connect(self.reject); header_layout.addWidget(close)
        outer.addWidget(header)
        tabs = QFrame(); tabs.setObjectName("settingsTabs")
        navigation = QHBoxLayout(tabs); navigation.setContentsMargins(0, 0, 0, 0); navigation.setSpacing(18)
        self.nav_buttons = []
        for index, label in enumerate((tr("外观"), tr("个性化"), tr("数据与隐私"), tr("关于"))):
            button = QPushButton(label.replace("&", "&&")); button.setObjectName("settingsTab")
            button.setCheckable(True); button.setFixedHeight(34)
            button.clicked.connect(lambda checked=False, page=index: self.select_page(page))
            navigation.addWidget(button); self.nav_buttons.append(button)
        navigation.addStretch(1)
        outer.addWidget(tabs)
        panel = QFrame(); panel.setObjectName("settingsPanel")
        panel_layout = QVBoxLayout(panel); panel_layout.setContentsMargins(16, 10, 16, 14)
        self.pages = QStackedWidget(); panel_layout.addWidget(self.pages)
        outer.addWidget(panel, 1)

        appearance = self.new_page()
        self.appearance_mode = StyledComboBox()
        for label, value in (("跟随系统", "system"), ("默认", "default"), ("黑暗模式", "dark")):
            self.appearance_mode.addItem(tr(label), value)
        mode = parent.store.setting("appearance_mode", "system")
        self.appearance_mode.setCurrentIndex(next(
            (i for i in range(self.appearance_mode.count()) if self.appearance_mode.itemData(i) == mode), 0))
        self.appearance_mode.currentIndexChanged.connect(
            lambda index: self.parent_app.apply_appearance_mode(self.appearance_mode.itemData(index), save=True))
        self.appearance_mode.setFixedWidth(180)
        self.add_settings_row(appearance, "外观模式", self.appearance_mode)

        self.language_choice = StyledComboBox()
        for label, value in ((tr("跟随系统语言"), "system"), ("简体中文", "zh_CN"),
                             ("繁體中文", "zh_TW"), ("English", "en")):
            self.language_choice.addItem(label, value)
        saved_language = parent.store.setting("language", "system")
        self.language_choice.setCurrentIndex(next(
            (i for i in range(self.language_choice.count()) if self.language_choice.itemData(i) == saved_language), 0))
        self.language_choice.currentIndexChanged.connect(self.change_language)
        self.language_choice.setFixedWidth(180)
        self.add_settings_row(appearance, "界面语言", self.language_choice, "切换后立即更新所有窗口。")

        self.acrylic_opacity = StyledComboBox()
        for label, value in ACRYLIC_OPACITIES:
            self.acrylic_opacity.addItem(tr(label), value)
        try:
            opacity = int(parent.store.setting("acrylic_opacity", "70"))
        except ValueError:
            opacity = 70
        self.acrylic_opacity.setCurrentIndex(next(
            (i for i, (_, value) in enumerate(ACRYLIC_OPACITIES) if value == opacity), 1))
        self.acrylic_opacity.currentIndexChanged.connect(self.change_acrylic_opacity)
        self.acrylic_opacity.setFixedWidth(180)
        self.add_settings_row(appearance, "窗口透明度", self.acrylic_opacity, "默认与黑暗模式共用。")
        appearance.addStretch(1)

        personal = self.new_page()
        hotkey_control = QWidget()
        hotkey_line = QHBoxLayout(hotkey_control)
        hotkey_line.setContentsMargins(0, 0, 0, 0)
        hotkey_line.setSpacing(7)
        self.hotkey_edit = QKeySequenceEdit(QKeySequence(parent.store.setting("hotkey", DEFAULT_HOTKEY)))
        hotkey_line.addWidget(self.hotkey_edit, 1)
        save_hotkey = QPushButton(tr("应用快捷键"))
        save_hotkey.setObjectName("secondaryAction")
        save_hotkey.clicked.connect(self.change_hotkey)
        hotkey_line.addWidget(save_hotkey)
        hotkey_control.setFixedWidth(330 if language() == "en" else 300)
        self.add_settings_row(personal, "呼出窗口快捷键", hotkey_control, "点击后可重新设置。")

        self.autopaste = SettingsCheckBox("")
        self.autopaste.setAccessibleName(tr("选择卡片后直接粘贴到刚才的应用"))
        self.autopaste.setChecked(parent.store.setting("autopaste", "1") == "1")
        self.autopaste.toggled.connect(self.change_autopaste)
        self.add_settings_row(personal, "选择后直接粘贴", self.autopaste,
                              "选中卡片后粘贴回原应用。")
        self.front_pasted_items = SettingsCheckBox("")
        self.front_pasted_items.setAccessibleName(tr("前置粘贴项"))
        self.front_pasted_items.setChecked(parent.store.setting("front_pasted_items", "1") == "1")
        self.front_pasted_items.setToolTip(tr("再次粘贴历史记录后，将它移到全部历史的第一位"))
        self.front_pasted_items.toggled.connect(self.change_front_pasted_items)
        self.add_settings_row(personal, "前置粘贴项", self.front_pasted_items,
                              "再次使用的记录移到前面。")
        self.autostart = SettingsCheckBox("")
        self.autostart.setAccessibleName(tr("登录 Windows 时自动启动（驻留托盘）"))
        try:
            self.autostart.setChecked(startup_enabled())
        except OSError:
            self.autostart.setChecked(False)
        if startup_command() is None:
            self.autostart.setEnabled(False)
            self.autostart.setToolTip(tr("此选项在 ClipNest.exe 中可用"))
        if PREVIEW:
            self.autostart.setEnabled(False)
        self.autostart.toggled.connect(self.change_startup)
        self.add_settings_row(personal, "开机启动", self.autostart, "登录后驻留系统托盘。")

        help_button = QPushButton(tr("查看说明"))
        help_button.setObjectName("secondaryAction")
        self.add_settings_row(personal, "快捷键说明", help_button)
        help_container = QWidget()
        help_layout = QVBoxLayout(help_container)
        help_layout.setContentsMargins(0, 0, 0, 0)
        help_layout.setSpacing(5)
        for heading, instruction in (
            (tr("卡片"), tr("左键粘贴 · 右键更多操作 · 空格预览")),
            (tr("导航"), tr("← / → 选择 · Enter 粘贴 · Shift + Enter 纯文本")),
            (tr("搜索"), tr("Ctrl + F 展开 · 点击搜索栏外收起")),
            (tr("收藏夹"), tr("Ctrl + 1～9、Ctrl + 0 切换全部历史及前九个收藏夹；更多收藏夹可右键设置快捷键")),
            (tr("快速使用"), tr("Alt + 1～9 使用当前列表的前九项")),
        ):
            self.add_help_row(help_layout, heading, instruction)
        self.help_note = self.add_help_row(
            help_layout, tr("窗口"), f"{parent.store.setting('hotkey', DEFAULT_HOTKEY)}{tr(' 呼出/收起 · Esc 收起')}")
        self.add_help_row(help_layout, tr("记录"), tr("Ctrl + Shift + C 暂停/恢复记录").replace(
            "Ctrl + Shift + C", PAUSE_HOTKEY.replace("+", " + ")))
        help_container.hide()
        help_button.clicked.connect(lambda: help_container.setVisible(not help_container.isVisible()))
        personal.addWidget(help_container)
        personal.addStretch(1)

        history = self.new_page()
        self.retention = StyledComboBox()
        self.retention.addItems([tr("1 天"), tr("7 天"), tr("30 天"), tr("365 天"), tr("永久")])
        self.retention.setFixedWidth(106)
        self.retention_values = ["1", "7", "30", "365", "0"]
        setting = parent.store.setting("retention", "30")
        self.retention.setCurrentIndex(self.retention_values.index(setting) if setting in self.retention_values else 2)
        self.retention.currentIndexChanged.connect(self.change_retention)
        self.add_settings_row(history, "历史保留时间", self.retention, "收藏夹不会自动删除。")

        self.link_titles = SettingsCheckBox("")
        self.link_titles.setAccessibleName(tr("自动获取网页标题和图标"))
        self.link_titles.setChecked(parent.store.setting("link_titles", "1") == "1")
        self.link_titles.toggled.connect(self.change_link_titles)
        self.link_titles.setToolTip(tr("开启后会访问复制链接指向的公开网页及其声明的图标地址；不使用第三方预览服务。"))
        self.add_settings_row(history, "网页标题与图标", self.link_titles,
                              "获取公开网页的标题和图标。")

        storage_control = QWidget()
        storage = QHBoxLayout(storage_control)
        storage.setContentsMargins(0, 0, 0, 0)
        storage.setSpacing(7)
        self.storage_path = RoundedLineEdit(str(parent.store.path.parent))
        self.storage_path.setReadOnly(True)
        self.storage_path.setCursorPosition(0)
        self.storage_path.setToolTip(compact_tooltip(str(parent.store.path)))
        storage.addWidget(self.storage_path, 1)
        move = QPushButton(tr("更改…"))
        move.setObjectName("secondaryAction")
        move.clicked.connect(self.change_storage)
        storage.addWidget(move)
        storage_control.setFixedWidth(370 if language() == "en" else 330)
        self.add_settings_row(history, "记录保存位置", storage_control, "迁移前会备份并校验。")

        from sync_ui import add_sync_row
        add_sync_row(self, history)
        backup = QPushButton(tr("备份数据库…"))
        backup.setObjectName("secondaryAction")
        backup.clicked.connect(self.backup)
        self.add_settings_row(history, "备份数据库", backup)
        clear = QPushButton(tr("清空未收藏的历史"))
        clear.setObjectName("danger")
        clear.clicked.connect(self.clear)
        self.add_settings_row(history, "清空历史", clear, "只清除未收藏记录，需确认。")
        history.addStretch(1)

        about = self.new_page()
        version_label = QLabel(f"Version {VERSION}")
        version_label.setStyleSheet("font-size:22px;font-weight:800;")
        about.addWidget(version_label)
        github_button = QPushButton(tr("GitHub 页面"))
        github_button.setObjectName("secondaryAction")
        github_button.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(GITHUB_URL)))
        about.addWidget(github_button, 0, Qt.AlignLeft)
        about.addSpacing(20)
        self.update_status = QLabel(tr("点击按钮检查 GitHub 上的最新版本。"))
        self.update_status.setObjectName("subtle")
        self.update_status.setWordWrap(True)
        about.addWidget(self.update_status)
        update_actions = QHBoxLayout()
        self.check_update_button = UpdateActionButton()
        self.check_update_button.setObjectName("accent")
        self.style_check_update_button()
        self.check_update_button.clicked.connect(self.check_updates)
        if PREVIEW:
            self.check_update_button.hide()
            self.update_status.setText(tr("独立预览版，数据与正式版分开保存。"))
        update_actions.addWidget(self.check_update_button)
        update_actions.addStretch(1)
        about.addLayout(update_actions)
        about.addStretch(1)

        self.update_bridge = UpdateBridge(self)
        self.update_bridge.checked.connect(self.on_update_checked)
        self.update_bridge.progress.connect(self.on_update_progress)
        self.update_bridge.downloaded.connect(self.on_update_downloaded)
        self.latest_release = None
        self.refresh_theme()

        saved_page = parent.store.setting("settings_page_v2", "")
        if not saved_page.isdigit():
            old_page = parent.store.setting("settings_page", "0")
            saved_page = str({0: 0, 1: 2, 2: 2, 3: 1, 4: 3}.get(int(old_page) if old_page.isdigit() else 0, 0))
        self.select_page(int(saved_page), persist=False)

    def eventFilter(self, watched, event):
        if watched is self.drag_header:
            if event.type() == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
                self._drag_offset = event.globalPosition().toPoint() - self.pos()
                return True
            if event.type() == QEvent.MouseMove and self._drag_offset is not None:
                self.move(event.globalPosition().toPoint() - self._drag_offset)
                return True
            if event.type() == QEvent.MouseButtonRelease:
                self._drag_offset = None
                return True
        return super().eventFilter(watched, event)

    def style_check_update_button(self):
        update_color = theme_accent()
        update_color_hex = update_color.name()
        update_hover_hex = update_color.darker(115).name()
        self.check_update_button.setStyleSheet(
            f"QPushButton {{ background-color:{update_color_hex}; border:1px solid {update_color_hex}; "
            "color:#ffffff; border-radius:9px; padding:7px 11px; font-weight:700; } "
            f"QPushButton:hover {{ background-color:{update_hover_hex}; border-color:{update_hover_hex}; }} "
            f"QPushButton:disabled {{ background-color:{themed_css('#e8e3e8')}; "
            f"border-color:{themed_css('#e8e3e8')}; color:{themed_css('#928c96')}; }}"
        )

    def refresh_theme(self):
        for scroll, page in self.page_surfaces:
            scroll.setStyleSheet("QScrollArea { background:transparent; border:0; }")
            scroll.viewport().setStyleSheet("background:transparent;")
            page.setStyleSheet("QWidget#settingsPage { background:transparent; }")
        for detail in self.help_details:
            detail.setStyleSheet(themed_css("background:#f5f3f6;border-radius:8px;padding:7px;color:#55505b;font-size:12px;"))
        self.style_check_update_button()
        self.update()

    def new_page(self) -> QVBoxLayout:
        scroll = QScrollArea(); scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.NoFrame)
        page = QWidget(); page.setObjectName("settingsPage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 4, 0); layout.setSpacing(5)
        scroll.setWidget(page); self.pages.addWidget(scroll)
        self.page_surfaces.append((scroll, page))
        return layout

    def add_settings_row(self, layout: QVBoxLayout, heading: str, control: QWidget,
                         hint: str = "") -> QFrame:
        row = QFrame(); row.setObjectName("settingsRow")
        line = QHBoxLayout(row); line.setContentsMargins(0, 10, 2, 10); line.setSpacing(12)
        caption = QWidget()
        caption.setFixedWidth(190 if language() == "en" else 160)
        captions = QVBoxLayout(caption); captions.setContentsMargins(0, 0, 0, 0); captions.setSpacing(4)
        title = QLabel(tr(heading)); title.setStyleSheet("font-size:12px;font-weight:700;")
        captions.addWidget(title)
        if hint:
            detail = QLabel(tr(hint)); detail.setObjectName("subtle"); detail.setWordWrap(True)
            captions.addWidget(detail)
        line.addWidget(caption)
        line.addWidget(control, 0, Qt.AlignVCenter)
        line.addStretch(1)
        layout.addWidget(row)
        return row

    def select_page(self, index: int, persist: bool = True):
        index = max(0, min(index, len(self.nav_buttons) - 1))
        self.pages.setCurrentIndex(index)
        for position, button in enumerate(self.nav_buttons): button.setChecked(position == index)
        if persist: self.parent_app.store.set_setting("settings_page_v2", str(index))

    def check_updates(self):
        self.check_update_button.setEnabled(False)
        self.check_update_button.setText(tr("正在检查…"))
        self.update_status.setText(tr("正在连接 GitHub 检查更新…"))

        def worker():
            try:
                self.update_bridge.checked.emit({"release": latest_github_release()})
            except Exception as exc:
                self.update_bridge.checked.emit({"error": str(exc)})

        threading.Thread(target=worker, daemon=True).start()

    def on_update_checked(self, result: dict):
        self.check_update_button.setEnabled(True)
        self.check_update_button.setText(tr("检查更新"))
        if "error" in result:
            self.update_status.setText(tr("检查更新失败。"))
            app_warning(self, tr("检查更新失败"), result["error"])
            return
        release = result["release"]
        current = version_parts(VERSION)
        latest = release["parsed_version"]
        if current is None or latest <= current:
            self.update_status.setText(f"{tr('已是最新版本：Version ')}{VERSION}")
            app_information(self, tr("检查更新"), f"{tr('当前已是最新版本：Version ')}{VERSION}")
            return
        try:
            matching_installer(release)
        except Exception as exc:
            self.update_status.setText(tr("发现新版本，但安装包不可用。"))
            app_warning(self, tr("更新不可用"), str(exc))
            return
        self.latest_release = release
        version_text = str(release["tag_name"]).removeprefix("v").removeprefix("V")
        self.update_status.setText(f"{tr('发现新版本：Version ')}{version_text}")
        message = AppDialog(self, tr("发现新版本"), f"Version {version_text} · ClipNest", width=520)
        notes = QTextEdit()
        notes.setReadOnly(True)
        notes.setPlainText(release_notes_for_language(release.get("body") or "")[:3500])
        message.body.addWidget(notes)
        message.footer.addStretch(1)
        ignore = QPushButton(tr("忽略本次更新"))
        ignore.setObjectName("secondaryAction")
        ignore.clicked.connect(message.reject)
        message.footer.addWidget(ignore)
        install = QPushButton(tr("立即更新"))
        install.setObjectName("accent")
        install.clicked.connect(message.accept)
        message.footer.addWidget(install)
        message.resize(520, min(570, max(310, 220 + len(notes.toPlainText()) // 55 * 19)))
        if message.exec() == QDialog.Accepted:
            self.start_update_download()

    def start_update_download(self):
        if self.latest_release is None:
            return
        self.check_update_button.setEnabled(False)
        self.update_status.setText(tr("正在下载并校验更新安装包…"))
        self.check_update_button.set_download_percent(0)
        release = self.latest_release

        def worker():
            try:
                destination = download_update(
                    release, lambda done, total: self.update_bridge.progress.emit(done, total))
                self.update_bridge.downloaded.emit({"path": str(destination)})
            except Exception as exc:
                self.update_bridge.downloaded.emit({"error": str(exc)})

        threading.Thread(target=worker, daemon=True).start()

    def on_update_progress(self, done: int, total: int):
        percent = min(100, max(0, round(done * 100 / total))) if total else 0
        self.check_update_button.set_download_percent(percent)
        self.update_status.setText(tr("正在下载并校验更新安装包…"))

    def on_update_downloaded(self, result: dict):
        self.check_update_button.setEnabled(True)
        if "error" in result:
            self.check_update_button.set_download_percent(None)
            self.update_status.setText(tr("更新下载失败。"))
            app_warning(self, tr("更新失败"), result["error"])
            return
        installer = result["path"]
        try:
            subprocess.Popen(
                [installer, "/SP-", "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART"],
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS,
                close_fds=True,
            )
        except OSError as exc:
            self.check_update_button.set_download_percent(None)
            self.update_status.setText(tr("无法启动更新安装程序。"))
            app_warning(self, tr("更新失败"), str(exc))
            return
        self.update_status.setText(tr("安装程序已启动，ClipNest 即将退出。"))
        QTimer.singleShot(0, QApplication.instance().quit)

    def add_help_row(self, layout: QVBoxLayout, heading: str, text_value: str) -> QLabel:
        label = QLabel(heading); label.setStyleSheet("font-weight:700;")
        layout.addWidget(label)
        detail = QLabel(text_value); detail.setWordWrap(True)
        detail.setStyleSheet(themed_css("background:#f5f3f6;border-radius:8px;padding:7px;color:#55505b;font-size:12px;"))
        self.help_details.append(detail)
        layout.addWidget(detail); layout.addSpacing(1)
        return detail

    def change_appearance_mode(self, index: int):
        self.parent_app.apply_appearance_mode(APPEARANCE_MODES[index][1], save=True)

    def change_language(self, index: int):
        selected = self.language_choice.itemData(index)
        if selected != self.parent_app.store.setting("language", "system"):
            self.parent_app.store.set_setting("language", selected)
            apply_language_choice(selected)
            self.parent_app.refresh_language()
            position = self.pos()
            parent = self.parent_app
            self.accept()
            def reopen():
                dialog = SettingsDialog(parent)
                dialog.move(position)
                dialog.exec()
            QTimer.singleShot(0, reopen)

    def change_acrylic_opacity(self, index: int):
        self.parent_app.apply_acrylic_opacity(ACRYLIC_OPACITIES[index][1])

    def change_front_pasted_items(self, enabled: bool):
        if self.save_checkbox(self.front_pasted_items, "front_pasted_items", enabled):
            self.parent_app.refresh()

    def change_retention(self, index: int):
        previous = self.parent_app.store.setting("retention", "30")
        selected = self.retention_values[index]
        if selected == previous: return
        count = self.parent_app.store.expiring_count(int(selected))
        if count and app_question(self, tr("清理过期记录"), f"{tr('应用新期限后会立即删除 ')}{count}{tr(' 条未收藏的过期记录。继续吗？')}") != QMessageBox.Yes:
            self.retention.blockSignals(True)
            self.retention.setCurrentIndex(self.retention_values.index(previous))
            self.retention.blockSignals(False)
            return
        self.parent_app.store.set_setting("retention", selected)
        self.parent_app.store.prune()
        self.parent_app.refresh()

    def change_storage(self):
        if self.parent_app.sync and self.parent_app.sync.busy:
            app_information(self, APP, tr("请等待同步完成后再移动记录。"))
            return
        directory = QFileDialog.getExistingDirectory(self, tr("选择记录保存目录"), str(self.parent_app.store.path.parent))
        if not directory: return
        if Path(directory).resolve() == self.parent_app.store.path.parent.resolve(): return
        if app_question(self, tr("移动记录"), f"{tr('将现有记录移动到：\n')}{directory}{tr('\n\n完成并校验后，原位置的数据库文件会删除。继续吗？')}") != QMessageBox.Yes:
            return
        if self.parent_app.sync and self.parent_app.sync.busy:
            app_information(self, APP, tr("请等待同步完成后再移动记录。"))
            return
        try:
            self.parent_app.store = move_store(self.parent_app.store, Path(directory))
        except Exception as exc:
            app_warning(self, tr("移动失败"), str(exc)); return
        self.storage_path.setText(str(self.parent_app.store.path.parent))
        self.storage_path.setToolTip(compact_tooltip(str(self.parent_app.store.path)))
        self.parent_app.refresh_tabs(); self.parent_app.refresh()
        app_information(self, tr("移动完成"), tr("剪贴记录已迁移到新位置。"))

    def change_hotkey(self):
        shortcut = self.hotkey_edit.keySequence().toString(QKeySequence.PortableText)
        if not hotkey_parts(shortcut) or shortcut == PAUSE_HOTKEY:
            app_warning(self, tr("快捷键无效"), tr("请设置带 Ctrl、Alt、Shift 或 Win 的字母、数字、F1–F12 或空格组合，且不要使用 Ctrl+Shift+C。").replace("Ctrl+Shift+C", PAUSE_HOTKEY))
            return
        if shortcut in local_shortcut_sequences(self.parent_app.store.boards()):
            app_warning(self, tr("快捷键已占用"), tr("这个组合已用于收藏夹切换或快速粘贴，请换一个。"))
            return
        if shortcut == self.parent_app.store.setting("hotkey", DEFAULT_HOTKEY): return
        if not self.parent_app.hotkey.change(shortcut):
            app_warning(self, tr("快捷键不可用"), tr("这个组合键已被其他应用占用，请换一个组合。"))
            return
        self.parent_app.store.set_setting("hotkey", shortcut)
        self.help_note.setText(f"{shortcut}{tr(' 呼出/收起 · Esc 收起')}")
        self.parent_app.set_status(f"{tr('呼出快捷键已改为 ')}{shortcut}")

    def save_checkbox(self, checkbox: QCheckBox, key: str, enabled: bool) -> bool:
        try:
            self.parent_app.store.set_setting(key, "1" if enabled else "0")
            return True
        except Exception as exc:
            checkbox.blockSignals(True)
            checkbox.setChecked(not enabled)
            checkbox.blockSignals(False)
            app_warning(self, tr("设置保存失败"), str(exc))
            return False

    def change_autopaste(self, enabled: bool):
        self.save_checkbox(self.autopaste, "autopaste", enabled)

    def change_link_titles(self, enabled: bool):
        if self.save_checkbox(self.link_titles, "link_titles", enabled):
            QTimer.singleShot(0, self.parent_app.refresh)

    def change_startup(self, enabled: bool):
        try:
            set_startup_enabled(enabled)
            if startup_enabled() != enabled:
                raise RuntimeError(tr("无法确认开机启动设置，请重试。"))
        except Exception as exc:
            self.autostart.blockSignals(True)
            try: self.autostart.setChecked(startup_enabled())
            except Exception: self.autostart.setChecked(not enabled)
            self.autostart.blockSignals(False)
            app_warning(self, tr("开机启动设置失败"), str(exc))

    def clear(self):
        prompt = "清空所有未收藏的历史记录？此操作无法撤销。"
        if self.parent_app.store.sync_ready:
            prompt = "清空未收藏记录？下次同步时，其他设备上的对应记录也会删除。"
        if app_question(self, tr("清空历史"), tr(prompt)) == QMessageBox.Yes:
            self.parent_app.store.clear_history(); self.parent_app.refresh()

    def backup(self):
        path, _ = QFileDialog.getSaveFileName(self, tr("备份 ClipNest 数据"), str(Path.home() / "ClipNest-backup.db"), tr("SQLite 数据库 (*.db)"))
        if path:
            destination = Path(path)
            staging = Path(str(destination) + ".backup-migrating")
            if destination.exists() or store_key_path(destination).exists():
                app_warning(self, tr("备份失败"), tr("目标位置已有备份或密钥文件，请选择新的文件名。"))
                return
            if staging.exists():
                app_warning(self, tr("备份失败"), tr("目标位置已有未完成的备份文件，请选择其他文件名。"))
                return
            target = None
            try:
                target = sqlite3.connect(staging)
                set_database_key(target, self.parent_app.store.key)
                with target:
                    self.parent_app.store.db.backup(target)
                if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise RuntimeError(tr("备份校验失败。"))
                target.close()
                target = None
                save_store_key(store_key_path(destination), self.parent_app.store.key)
                os.replace(staging, destination)
                app_information(self, tr("备份完成"), tr("已保存加密数据库及同名 .key 密钥文件。同一 Windows 账户恢复时，两者都需要保留。"))
            except Exception as exc:
                if target is not None:
                    target.close()
                staging.unlink(missing_ok=True)
                store_key_path(destination).unlink(missing_ok=True)
                app_warning(self, tr("备份失败"), str(exc))


class Shelf(QWidget):
    link_title_ready = Signal(str, str, str, bytes)

    def __init__(self, store: Store):
        super().__init__(); self.store = store; self.selected_id = None; self.board_id = None; self.last_target = 0
        self.pairing = False
        self.capture_paused = False; self.pinned_open = False; self.hotkey_ok = False; self.own_sequence = 0; self.last_sequence = 0
        self.setWindowTitle(APP); self.setWindowIcon(app_icon())
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Tool | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setObjectName("shelfWindow")
        self._link_attempted: set[str] = set()
        self._link_limit = threading.Semaphore(2)
        self.link_title_ready.connect(self._apply_link_title)
        self.link_refresh_timer = QTimer(self)
        self.link_refresh_timer.setSingleShot(True)
        self.link_refresh_timer.setInterval(70)
        self.link_refresh_timer.timeout.connect(self._refresh_link_cards)
        shell = QVBoxLayout(self)
        shell.setContentsMargins(*(SHELF_SHADOW_MARGIN,) * 4)
        panel = RoundedPanel(); panel.setObjectName("shelf")
        panel.setFixedHeight(246); shell.addWidget(panel)
        self.panel = panel
        root = QVBoxLayout(panel); root.setContentsMargins(18, 10, 18, 8); root.setSpacing(5)
        top = QHBoxLayout(); top.setSpacing(9)
        self.tab_strip = QWidget()
        self.tab_strip.setObjectName("boardTabStrip")
        self.tabs = QHBoxLayout(self.tab_strip)
        self.tabs.setContentsMargins(0, 0, 0, 0)
        self.tabs.setSpacing(3)
        self.tab_scroller = ShelfScrollArea()
        self.tab_scroller.setWidgetResizable(False)
        self.tab_scroller.setFrameShape(QFrame.NoFrame)
        self.tab_scroller.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.tab_scroller.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.tab_scroller.setFixedHeight(34)
        self.tab_scroller.setStyleSheet("background:transparent;border:0;")
        self.tab_scroller.setWidget(self.tab_strip)
        top.addWidget(self.tab_scroller, 1)
        self.search = SearchField(); self.search.setAccessibleName(tr("搜索"))
        self.search.expand_requested.connect(self.expand_search)
        self.search.collapse_requested.connect(self.collapse_search)
        self.search.textChanged.connect(self.refresh); top.addWidget(self.search)
        self.search.returnPressed.connect(lambda: QTimer.singleShot(0, self._focus_selected))
        self.search_open = False
        self.search_animation = QPropertyAnimation(self.search, b"maximumWidth", self)
        self.search_animation.setDuration(180)
        self.search_animation.setEasingCurve(QEasingCurve.OutCubic)
        self.search_animation.valueChanged.connect(lambda width: self.search.setMinimumWidth(int(width)))
        self.search_animation.finished.connect(self._search_animation_finished)
        pin = HeaderIconButton("pin"); pin.setToolTip(tr("固定窗口，点击外部时保持显示")); pin.setAccessibleName(tr("固定窗口"))
        pin.toggled.connect(self.set_pinned); top.addWidget(pin); self.pin_button = pin
        pause = RecordingStatusButton(); pause.clicked.connect(self.toggle_pause); top.addWidget(pause); self.pause_button = pause
        from toolbar import ToolbarButton
        self.kind_filter = ToolbarButton()
        self.kind_filter.currentIndexChanged.connect(self.refresh)
        top.addWidget(self.kind_filter)
        self.settings_button = ToolbarButton(settings=True)
        self.settings_button.clicked.connect(lambda: SettingsDialog(self).exec())
        top.addWidget(self.settings_button)
        root.addLayout(top)
        self.scroll = ShelfScrollArea(); self.scroll.setWidgetResizable(True); self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff); self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff); self.scroll.setFixedHeight(189)
        self.scroll.setFocusPolicy(Qt.StrongFocus)
        self.scroll.setStyleSheet("background:transparent;")
        self.holder = QWidget(); self.holder.setFixedHeight(188)
        self.holder.setStyleSheet("background:transparent;")
        self.cards = QHBoxLayout(self.holder); self.cards.setContentsMargins(6, 10, 6, 10); self.cards.setSpacing(CARD_GAP); self.cards.setAlignment(Qt.AlignLeft)
        self.scroll.setWidget(self.holder); root.addWidget(self.scroll)
        self.scroll.horizontalScrollBar().valueChanged.connect(self._update_visible_cards)
        self.empty_label = None
        self.card_widgets = {}
        self.board_shortcuts = []
        self._pending_drag_cards = []
        self._rows = []
        self._row_indices = {}
        self._visible_range = (-1, -1)
        self._building_cards = False
        self._card_stride = CARD_WIDTH + CARD_GAP
        self.last_status = tr("剪贴板历史")
        self.setFixedHeight(246 + SHELF_SHADOW_MARGIN * 2)
        self.slide = QPropertyAnimation(self, b"pos", self)
        self.slide.finished.connect(self._slide_finished)
        self._slide_target = "hidden"
        self._after_hide = None
        self._focus_guard_until = 0.0
        self.focus_timer = QTimer(self)
        self.focus_timer.setInterval(90)
        self.focus_timer.timeout.connect(self._dismiss_if_inactive)
        self.clipboard = QApplication.clipboard(); self.clipboard.dataChanged.connect(self.capture)
        summon_shortcut = self.store.setting("hotkey", DEFAULT_HOTKEY)
        if summon_shortcut in local_shortcut_sequences(self.store.boards()):
            summon_shortcut = DEFAULT_HOTKEY
            self.store.set_setting("hotkey", summon_shortcut)
        self.hotkey = Hotkey(summon_shortcut); self.hotkey.activated.connect(self.on_hotkey); self.hotkey.status.connect(self.set_hotkey_status); self.hotkey.start()
        self.timer = QTimer(self); self.timer.timeout.connect(self.poll_clipboard); self.timer.start(600)
        self.prune_timer = QTimer(self); self.prune_timer.timeout.connect(self.prune_history); self.prune_timer.start(3600_000)
        self.theme_timer = QTimer(self)
        self.theme_timer.setInterval(2000)
        self.theme_timer.timeout.connect(self.check_system_theme)
        self.theme_timer.start()
        self.backdrop_timer = QTimer(self)
        self.backdrop_timer.setInterval(160)
        self.backdrop_timer.timeout.connect(self._update_backdrop)
        self.live_blur = LiveBlurHost()
        self._live_blur_active = False
        self._last_blur_sync = 0.0
        self._runtime_prompted = False
        self.blur_probe_timer = QTimer(self)
        self.blur_probe_timer.setInterval(50)
        self.blur_probe_timer.setTimerType(Qt.PreciseTimer)
        self.blur_probe_timer.timeout.connect(self._probe_live_blur)
        self.tray = QSystemTrayIcon(app_icon(), self); self.tray.setToolTip(APP + " · " + self.last_status)
        menu = RoundedMenu(); self.tray_menu = menu
        show_action = menu.addAction(tr("打开 ClipNest")); show_action.triggered.connect(self.reveal); self.tray_show_action = show_action
        pause_action = menu.addAction(tr("暂停记录")); pause_action.triggered.connect(self.toggle_pause); self.tray_pause_action = pause_action
        menu.addSeparator(); exit_action = menu.addAction(tr("退出")); exit_action.triggered.connect(QApplication.quit); self.tray_exit_action = exit_action
        self.tray.activated.connect(self.on_tray_activated); self.tray.show()
        from sync_engine import SyncEngine
        self.sync = SyncEngine(self, DEFAULT_DATA_DIR / 'sync.bin', _protect_local_key, set_database_key)
        self.store.prune(); self.refresh_tabs(); self.refresh()
        QApplication.instance().installEventFilter(self)
        if os.name == "nt": self.last_sequence = ctypes.windll.user32.GetClipboardSequenceNumber()

    def showEvent(self, event):
        super().showEvent(event)
        self.backdrop_timer.start()
        QTimer.singleShot(0, self._update_backdrop)
        if self.live_blur.executable is not None:
            self.blur_probe_timer.setInterval(50)
            self.blur_probe_timer.start()
            QTimer.singleShot(0, self._sync_live_blur)

    def hideEvent(self, event):
        self.backdrop_timer.stop()
        self.blur_probe_timer.stop()
        self.live_blur.hide()
        self._live_blur_active = False
        super().hideEvent(event)

    def moveEvent(self, event):
        super().moveEvent(event)
        if hasattr(self, "live_blur") and self.isVisible():
            self._sync_live_blur()

    def _sync_live_blur(self):
        if not self.isVisible() or self.live_blur.executable is None:
            return
        active = self.live_blur.sync(int(self.winId()), self.devicePixelRatioF())
        self._last_blur_sync = time.monotonic()
        if active:
            self.backdrop_timer.stop()
            if not self._live_blur_active:
                self._live_blur_active = True
                self.panel.backdrop = QPixmap()
                self.panel.update()
            self.blur_probe_timer.setInterval(16)
        elif self._live_blur_active:
            self._live_blur_active = False
            self.backdrop_timer.start()
            self._update_backdrop()
            self.blur_probe_timer.setInterval(50)
        if self.live_blur.executable is None:
            self.blur_probe_timer.stop()
            if self.live_blur.missing_runtime and not self._runtime_prompted:
                self._runtime_prompted = True
                QTimer.singleShot(0, self._show_runtime_prompt)

    def _probe_live_blur(self):
        """Repair host drift promptly without repositioning an aligned host."""
        if (not self._live_blur_active
                or time.monotonic() - self._last_blur_sync >= 1.0
                or not self.live_blur.is_aligned(int(self.winId()),
                                                 self.devicePixelRatioF())):
            self._sync_live_blur()

    def _show_runtime_prompt(self):
        message = AppDialog(self, tr("安装 .NET 8 Runtime"), width=480)
        explanation = QLabel(tr("实时模糊需要 .NET 8 Runtime（x64）。") + "\n\n" +
                             tr("当前仍可使用 ClipNest；安装运行库后重启，即可启用实时模糊。"))
        explanation.setWordWrap(True)
        message.body.addWidget(explanation)
        message.footer.addStretch(1)
        later = QPushButton(tr("稍后"))
        later.setObjectName("secondaryAction")
        later.clicked.connect(message.reject)
        message.footer.addWidget(later)
        download = QPushButton(tr("打开官方下载页"))
        download.setObjectName("accent")
        download.clicked.connect(message.accept)
        message.footer.addWidget(download)
        message.accepted.connect(lambda: QDesktopServices.openUrl(
            QUrl("https://dotnet.microsoft.com/download/dotnet/8.0")))
        message.resize(480, 230)
        self._runtime_dialog = message
        message.open()

    def _update_backdrop(self):
        if self._live_blur_active or not self.isVisible() or QApplication.activeModalWidget() is not None:
            return
        backdrop = capture_backdrop_behind(self)
        if not backdrop.isNull():
            self.panel.backdrop = backdrop
            self.panel.update()

    def refresh_surface(self):
        if not self._live_blur_active:
            self._update_backdrop()
        self.panel.update()
        self.update()

    def apply_acrylic_opacity(self, opacity: int):
        if opacity not in {value for _, value in ACRYLIC_OPACITIES}:
            return
        self.store.set_setting("acrylic_opacity", str(opacity))
        QApplication.instance().setProperty("acrylic_opacity", opacity)
        self.refresh_surface()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setBrush(Qt.NoBrush)
        margin = SHELF_SHADOW_MARGIN
        for spread in range(margin, 0, -1):
            inset = margin - spread
            shade = QColor(0, 0, 0, 2 + round((margin - spread) * 3 / margin))
            painter.setPen(QPen(shade, 1.5))
            painter.drawRoundedRect(
                QRectF(inset + 0.75, inset + 0.75,
                       self.width() - 2 * inset - 1.5,
                       self.height() - 2 * inset - 1.5),
                22 + spread, 22 + spread)
        painter.end()

    def set_hotkey_status(self, ok: bool):
        self.hotkey_ok = ok
        if not ok: self.set_status(tr("全局快捷键被占用；可从系统托盘打开 ClipNest"))

    def set_status(self, message: str):
        self.last_status = message
        if hasattr(self, "tray"):
            self.tray.setToolTip(APP + " · " + message)

    def refresh_language(self):
        self.search.setAccessibleName(tr("搜索"))
        self.search.set_expanded(self.search_open)
        self.pin_button.setToolTip(tr("取消固定窗口") if self.pinned_open else tr("固定窗口，点击外部时保持显示"))
        self.pin_button.setAccessibleName(tr("取消固定窗口") if self.pinned_open else tr("固定窗口"))
        self.pause_button.set_paused(self.capture_paused)
        self.kind_filter.retranslate()
        self.settings_button.retranslate()
        self.tray_show_action.setText(tr("打开 ClipNest"))
        self.tray_pause_action.setText(tr("恢复记录") if self.capture_paused else tr("暂停记录"))
        self.tray_exit_action.setText(tr("退出"))
        self.set_status(tr("记录已暂停") if self.capture_paused else tr("剪贴板历史"))
        self.refresh_tabs()
        self.refresh_preserving_view()

    def apply_appearance_mode(self, mode: str, save: bool = False):
        if mode not in {value for _, value in APPEARANCE_MODES}:
            mode = "system"
        if save:
            self.store.set_setting("appearance_mode", mode)
        app = QApplication.instance()
        dark = effective_dark_mode(mode)
        if dark == dark_mode():
            return
        app.setProperty("dark_mode", dark)
        app.setStyleSheet(theme_style())
        self.refresh_surface()
        self.refresh_tabs()
        self.refresh_preserving_view()
        self.update()
        dialog = QApplication.activeModalWidget()
        if isinstance(dialog, SettingsDialog):
            dialog.refresh_theme()

    def check_system_theme(self):
        if self.store.setting("appearance_mode", "system") == "system":
            self.apply_appearance_mode("system")

    def prune_history(self):
        if self.store.prune(): self.refresh()

    def _positions(self, screen=None):
        screen = screen or QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        work = screen.availableGeometry()
        full = screen.geometry()
        side_gap = min(18 - SHELF_SHADOW_MARGIN, max(0, (work.width() - 1) // 2))
        bottom_gap = min(14 - SHELF_SHADOW_MARGIN, max(0, work.height() - self.height()))
        self.setFixedWidth(max(1, work.width() - side_gap * 2))
        x = work.x() + side_gap
        return (QPoint(x, work.y() + work.height() - self.height() - bottom_gap),
                QPoint(x, full.y() + full.height() + 2))

    def _foreground_window(self) -> int:
        return int(ctypes.windll.user32.GetForegroundWindow() or 0) if os.name == "nt" else 0

    def reveal(self):
        if os.name == "nt":
            foreground = self._foreground_window()
            if foreground and foreground != int(self.winId()): self.last_target = foreground
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        self.adapt_card_width(screen.availableGeometry().width())
        visible, hidden = self._positions(screen)
        if self.isVisible() and self._slide_target == "shown":
            self.raise_(); self.activateWindow(); self._focus_selected(); return
        was_visible = self.isVisible()
        self.slide.stop()
        self._slide_target = "shown"; self._after_hide = None
        self._focus_guard_until = time.monotonic() + 0.38
        if not was_visible:
            self.move(hidden)
            self.show()
        self.raise_(); self.activateWindow(); self._focus_selected()
        self.slide.setDuration(230)
        self.slide.setEasingCurve(QEasingCurve.OutCubic)
        self.slide.setStartValue(self.pos())
        self.slide.setEndValue(visible)
        self.slide.start()
        self.focus_timer.start()

    def adapt_card_width(self, logical_width: int):
        global CARD_WIDTH
        target = card_width_for_work_area(logical_width)
        if target == CARD_WIDTH:
            return
        CARD_WIDTH = target
        self._card_stride = CARD_WIDTH + CARD_GAP
        self.refresh_preserving_view()

    def dismiss(self, after=None):
        if not self.isVisible():
            if after: QTimer.singleShot(0, after)
            return
        if self.pinned_open: self.pin_button.setChecked(False)
        if self._slide_target == "hidden":
            if after: self._after_hide = after
            return
        screen = QGuiApplication.screenAt(self.geometry().center()) or QGuiApplication.primaryScreen()
        _, hidden = self._positions(screen)
        self.slide.stop()
        self._slide_target = "hidden"; self._after_hide = after
        self.focus_timer.stop()
        self.slide.setDuration(190)
        self.slide.setEasingCurve(QEasingCurve.InCubic)
        self.slide.setStartValue(self.pos())
        self.slide.setEndValue(hidden)
        self.slide.start()

    def _slide_finished(self):
        if self._slide_target == "hidden":
            self.hide()
            after = self._after_hide; self._after_hide = None
            if after: QTimer.singleShot(40, after)
        elif self._slide_target == "shown":
            self._focus_selected()

    def _dismiss_if_inactive(self):
        if not self.isVisible() or self.pinned_open or self._slide_target != "shown" or time.monotonic() < self._focus_guard_until:
            return
        if QApplication.activePopupWidget() or QApplication.activeModalWidget():
            return
        if os.name == "nt":
            foreground = self._foreground_window()
            if foreground and foreground != int(self.winId()):
                self.dismiss()
        elif not self.isActiveWindow():
            self.dismiss()

    def event(self, event):
        """Handle focus dismissal and keep the blur host behind Z-order changes."""
        if event.type() == QEvent.WindowDeactivate:
            QTimer.singleShot(60, self._dismiss_if_inactive)
        z_order_changed = event.type() == QEvent.ZOrderChange
        handled = super().event(event)
        if z_order_changed and hasattr(self, "live_blur") and self.isVisible():
            # Raising the Qt shelf can put another topmost app between its two
            # windows; reattach the blur host before the next periodic probe.
            QTimer.singleShot(0, self._sync_live_blur)
        return handled

    def mousePressEvent(self, event):
        if not self.panel.geometry().contains(event.position().toPoint()):
            if not self.pinned_open: self.dismiss()
            event.accept()
            return
        super().mousePressEvent(event)

    def eventFilter(self, watched, event):
        if (event.type() == QEvent.MouseButtonRelease and self.search_open
                and not QApplication.activeModalWidget()
                and isinstance(watched, QWidget) and (watched is self or self.isAncestorOf(watched))
                and watched is not self.search and not self.search.isAncestorOf(watched)):
            # Run after the clicked control receives its release (card paste, menu, etc.).
            QTimer.singleShot(0, self.collapse_search)
        if (event.type() == QEvent.KeyPress and event.key() == Qt.Key_F
                and event.modifiers() & Qt.ControlModifier and self.isVisible()
                and not QApplication.activeModalWidget() and isinstance(watched, QWidget)
                and (watched is self or self.isAncestorOf(watched))):
            self.expand_search()
            event.accept()
            return True
        if (event.type() == QEvent.KeyPress and event.key() in (Qt.Key_Left, Qt.Key_Right)
                and self.isVisible() and self.selected_id and not QApplication.activeModalWidget()
                and not QApplication.activePopupWidget() and isinstance(watched, QWidget)
                and (watched is self or self.isAncestorOf(watched))):
            self.navigate_selection(event.key())
            event.accept()
            return True
        return super().eventFilter(watched, event)

    def on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.Trigger:
            self.reveal()
        elif reason == QSystemTrayIcon.Context:
            self.tray_menu.popup(QCursor.pos())

    def on_hotkey(self, key: int):
        if key == 2: self.toggle_pause()
        elif QApplication.activeModalWidget(): return
        elif self.isVisible(): self.dismiss()
        else: self.reveal()

    def toggle_pause(self):
        self.capture_paused = not self.capture_paused
        self.pause_button.set_paused(self.capture_paused)
        self.tray_pause_action.setText(tr("恢复记录") if self.capture_paused else tr("暂停记录"))
        self.set_status(tr("记录已暂停") if self.capture_paused else tr("记录已恢复"))

    def set_pinned(self, pinned: bool):
        self.pinned_open = pinned
        self.pin_button.setToolTip(tr("取消固定窗口") if pinned else tr("固定窗口，点击外部时保持显示"))
        self.pin_button.setAccessibleName(tr("取消固定窗口") if pinned else tr("固定窗口"))
        if not pinned: QTimer.singleShot(70, self._dismiss_if_inactive)

    def toggle_search(self):
        if self.search_open: self.collapse_search()
        else: self.expand_search()

    def expand_search(self):
        if self.search_open:
            self.search.setFocus(Qt.ShortcutFocusReason)
            return
        self.search_open = True
        self.search.set_expanded(True)
        self.search_animation.stop()
        start_width = self.search.width()
        self.search.setMinimumWidth(start_width)
        self.search.setMaximumWidth(start_width)
        self.search.setFocus(Qt.OtherFocusReason)
        self.search_animation.setStartValue(start_width)
        self.search_animation.setEndValue(235)
        self.search_animation.start()

    def collapse_search(self):
        if not self.search_open: return
        self.search_open = False
        self.search.clear()
        self.search.set_expanded(False)
        self.search_animation.stop()
        start_width = self.search.width()
        self.search.setMinimumWidth(start_width)
        self.search.setMaximumWidth(start_width)
        self.search_animation.setStartValue(start_width)
        self.search_animation.setEndValue(34)
        self.search_animation.start()

    def _search_animation_finished(self):
        if self.search_open:
            self.search.setFocus(Qt.OtherFocusReason)
        else:
            self._focus_selected()

    def poll_clipboard(self):
        if os.name != "nt": return
        seq = ctypes.windll.user32.GetClipboardSequenceNumber()
        if seq != self.last_sequence:
            self.last_sequence = seq; self.capture()

    def capture(self):
        if self.pairing:
            if os.name == "nt":
                self.last_sequence = ctypes.windll.user32.GetClipboardSequenceNumber()
            return
        if self.capture_paused: return
        seq = ctypes.windll.user32.GetClipboardSequenceNumber() if os.name == "nt" else 0
        if seq and seq == self.own_sequence: return
        if seq: self.last_sequence = seq
        mime = self.clipboard.mimeData()
        if not mime: return
        formats = set(mime.formats())
        for item in formats:
            if "ExcludeClipboardContentFromMonitorProcessing" in item:
                return
            if "CanIncludeInClipboardHistory" in item:
                marker = bytes(mime.data(item))
                if marker in (b"0", b"\0", b"\0\0\0\0"):
                    return
        source = source_app()
        if source.lower() in {"clipnest.exe", "clipnestpreview.exe", "python.exe", "pythonw.exe"} and self.isActiveWindow(): return
        try:
            if mime.hasUrls() and all(u.isLocalFile() for u in mime.urls()):
                files = [u.toLocalFile() for u in mime.urls()]
                saved = self.store.save("files", files=files, source=source)
            elif (text := preferred_spreadsheet_text(mime, source)):
                rich = collect_rich_formats(mime)
                saved = self.store.save("text", text=text, html=mime.html() if mime.hasHtml() else "", source=source, mime_formats=rich)
            elif (markdown_text := clipboard_markdown(mime)):
                saved = self.store.save("markdown", text=markdown_text,
                                        html=mime.html() if mime.hasHtml() else "", source=source,
                                        mime_formats=collect_rich_formats(mime))
            elif mime.hasImage():
                image = self.clipboard.image()
                if image.isNull(): return
                data = QByteArray(); buffer = QBuffer(data); buffer.open(QIODevice.WriteOnly)
                image.save(buffer, "PNG"); buffer.close()
                saved = self.store.save("image", image=bytes(data), source=source)
            elif (url_text := clipboard_url_without_text(mime)):
                saved = self.store.save("link", text=url_text, html=mime.html() if mime.hasHtml() else "", source=source,
                                        mime_formats=collect_rich_formats(mime))
            elif mime.hasText():
                text = mime.text()
                if not text.strip(): return
                rich = collect_rich_formats(mime)
                saved = self.store.save(classify(text), text=text, html=mime.html() if mime.hasHtml() else "", source=source, mime_formats=rich)
            else: return
            if saved: self.refresh()
        except Exception as exc:
            self.set_status(f"{tr('读取剪贴板失败：')}{exc}")

    def refresh_tabs(self):
        for shortcut in self.board_shortcuts:
            shortcut.setEnabled(False)
            shortcut.deleteLater()
        self.board_shortcuts = []
        while self.tabs.count():
            item = self.tabs.takeAt(0)
            if item.widget():
                item.widget().hide()
                item.widget().deleteLater()
        history = BoardTabButton(tr("全部历史"), theme_accent().name(), self.board_id is None)
        history.setToolTip(tr("切换到全部历史（Ctrl+1）"))
        history.clicked.connect(lambda: self.select_board(None))
        self.tabs.addWidget(history)
        boards = self.store.boards()
        assignments = [(None, default_board_shortcut(0))]
        selected_tab = history if self.board_id is None else None
        for position, board in enumerate(boards, 1):
            board_id = board["id"]
            button = BoardTabButton(board["name"], board["color"], self.board_id == board_id)
            sequence = default_board_shortcut(position) or normalize_board_shortcut(board["shortcut"])
            button.setToolTip(f"{tr('切换到')}{board['name']}（{sequence}）" if sequence else f"{tr('切换到')}{board['name']}{tr('（右键设置快捷键）')}")
            if sequence:
                assignments.append((board_id, sequence))
            button.clicked.connect(lambda checked=False, ident=board_id: self.select_board(ident))
            if board_id == self.board_id:
                selected_tab = button
            button.setContextMenuPolicy(Qt.CustomContextMenu)
            button.customContextMenuRequested.connect(
                lambda point, ident=board_id, btn=button: self.board_menu(ident, btn.mapToGlobal(point)))
            self.tabs.addWidget(button)
        add = QPushButton(tr("＋ 新建收藏夹"))
        add.setFixedHeight(31)
        add.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        add.clicked.connect(self.add_board)
        self.tabs.addWidget(add)
        # Newly inserted widgets are still pending a show event here. Measuring the
        # layout before showing them can return zero and collapse the whole tab strip.
        for index in range(self.tabs.count()):
            self.tabs.itemAt(index).widget().show()
        self.tabs.invalidate()
        self.tabs.activate()
        self.tab_strip.adjustSize()
        self.tab_strip.setFixedSize(max(1, self.tabs.sizeHint().width()), 34)
        if selected_tab is not None:
            QTimer.singleShot(0, lambda tab=selected_tab: self.tab_scroller.ensureWidgetVisible(tab))
        for board_id, sequence in assignments:
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.WindowShortcut)
            shortcut.activated.connect(lambda ident=board_id: self.activate_board_shortcut(ident))
            self.board_shortcuts.append(shortcut)

    def activate_board_shortcut(self, board_id):
        if self.isVisible() and self.isActiveWindow() and not QApplication.activeModalWidget():
            self.select_board(board_id)

    def select_board(self, board_id):
        self.board_id = board_id; self.refresh_tabs(); self.refresh(); self._focus_selected()

    def add_board(self):
        name, ok = app_input_text(self, tr("新建收藏夹"), tr("名称"))
        if ok and name.strip():
            try: self.board_id = self.store.add_board(name.strip()); self.refresh_tabs(); self.refresh()
            except sqlite3.IntegrityError: app_information(self, APP, tr("这个收藏夹名称已存在。"))

    def board_menu(self, board_id, pos):
        boards = self.store.boards()
        board = next((item for item in boards if item["id"] == board_id), None)
        if board is None: return
        position = next(index for index, item in enumerate(boards, 1) if item["id"] == board_id)
        menu = RoundedMenu(self)
        colors = RoundedMenu(menu); colors.setTitle(tr("指示点颜色"))
        color_actions = {}
        for label, color in BOARD_RAINBOW:
            action = colors.addAction(tr(label))
            action.setData(color)
            action.setCheckable(True)
            action.setChecked(board["color"] == color)
            color_actions[action] = color
        menu.addMenu(colors)
        menu.addSeparator()
        current = default_board_shortcut(position) or normalize_board_shortcut(board["shortcut"])
        current_action = menu.addAction(f"{tr('快捷键：')}{current or tr('未设置')}")
        current_action.setEnabled(False)
        edit_shortcut = menu.addAction(tr("设置快捷键…")) if position >= 10 else None
        reset_shortcut = menu.addAction(tr("移除快捷键")) if position >= 10 else None
        if reset_shortcut is not None:
            reset_shortcut.setEnabled(bool(board["shortcut"]))
        menu.addSeparator()
        remove = menu.addAction(tr("删除收藏夹"))
        result = menu.exec(pos)
        if result in color_actions:
            self.store.set_board_color(board_id, color_actions[result])
            self.refresh_tabs()
        elif result == edit_shortcut:
            self.edit_board_shortcut(board_id, board["name"], board["shortcut"], position)
        elif result == reset_shortcut:
            self.store.set_board_shortcut(board_id, "")
            self.refresh_tabs()
        elif result == remove and app_question(self, tr("删除收藏夹"), tr("删除收藏夹？其中的内容会保留在历史中。")) == QMessageBox.Yes:
            self.store.delete_board(board_id); self.board_id = None; self.refresh_tabs(); self.refresh()

    def edit_board_shortcut(self, board_id: int, name: str, current: str, position: int):
        if position < 10:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("设置收藏夹快捷键"))
        dialog.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        dialog.setAttribute(Qt.WA_TranslucentBackground)
        dialog.setFixedSize(380, 196)
        window_layout = QVBoxLayout(dialog)
        window_layout.setContentsMargins(1, 1, 1, 1)
        surface = RoundedPanel()
        surface.setProperty("solid_surface", True)
        window_layout.addWidget(surface)
        body = QVBoxLayout(surface)
        body.setContentsMargins(20, 18, 20, 18)
        body.setSpacing(12)
        heading = QLabel(f"{name}{tr(' · 快捷键')}")
        heading.setStyleSheet("font-size:16px;font-weight:700;")
        body.addWidget(heading)
        hint = QLabel(tr("按下想使用的组合键，保存后在 ClipNest 窗口内生效。"))
        hint.setObjectName("subtle")
        body.addWidget(hint)
        editor = QKeySequenceEdit(QKeySequence(current))
        editor.setMaximumSequenceLength(1)
        body.addWidget(editor)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton(tr("取消"))
        cancel.setObjectName("secondaryAction")
        cancel.clicked.connect(dialog.reject)
        buttons.addWidget(cancel)
        save = QPushButton(tr("保存快捷键"))
        save.setObjectName("accent")
        buttons.addWidget(save)
        body.addLayout(buttons)

        def save_shortcut():
            sequence = normalize_board_shortcut(editor.keySequence().toString(QKeySequence.PortableText))
            if not sequence:
                app_warning(dialog, tr("快捷键不可用"), tr("请按下带修饰键的组合；Ctrl+数字、搜索键和快速粘贴键已保留。"))
                return
            if sequence == self.store.setting("hotkey", DEFAULT_HOTKEY):
                app_warning(dialog, tr("快捷键已占用"), tr("这个组合已用于呼出 ClipNest，请换一个。"))
                return
            for index, board in enumerate(self.store.boards(), 1):
                other_shortcut = default_board_shortcut(index) or normalize_board_shortcut(board["shortcut"])
                if board["id"] != board_id and sequence == other_shortcut:
                    app_warning(dialog, tr("快捷键已占用"), f"{tr('这个组合已用于收藏夹「')}{board['name']}」。")
                    return
            self.store.set_board_shortcut(board_id, sequence)
            dialog.accept()

        save.clicked.connect(save_shortcut)
        editor.setFocus()
        if dialog.exec() == QDialog.Accepted:
            self.refresh_tabs()
            self.activateWindow()

    def _clear_cards(self):
        while self.cards.count():
            item = self.cards.takeAt(0)
            widget = item.widget()
            if widget:
                widget.hide()
                if isinstance(widget, Card) and widget._dragging:
                    self._pending_drag_cards.append(widget)
                else:
                    widget.deleteLater()
        self.card_widgets = {}

    def _finish_card_drag(self):
        for card in self._pending_drag_cards: card.deleteLater()
        self._pending_drag_cards.clear()
        self._update_visible_cards()

    def _update_visible_cards(self, _value=None):
        if self._building_cards or not self._rows:
            return
        offset = self.scroll.horizontalScrollBar().value()
        width = max(1, self.scroll.viewport().width())
        first = max(0, (offset - 6) // self._card_stride - 3)
        last = min(len(self._rows), (offset + width + self._card_stride - 1) // self._card_stride + 3)
        if (first, last) == self._visible_range:
            return
        self._building_cards = True
        try:
            focused = QApplication.focusWidget()
            had_card_focus = any(focused is card or card.isAncestorOf(focused) for card in self.card_widgets.values()) if focused else False
            retained = self.card_widgets
            while self.cards.count():
                self.cards.takeAt(0)
            visible_ids = {row["id"] for row in self._rows[first:last]}
            for clip_id, card in retained.items():
                if clip_id not in visible_ids:
                    card.hide()
                    if card._dragging:
                        self._pending_drag_cards.append(card)
                    else:
                        card.deleteLater()
            self.card_widgets = {}
            self._visible_range = (first, last)
            if first:
                self.cards.addSpacerItem(QSpacerItem(first * self._card_stride - CARD_GAP, 1, QSizePolicy.Fixed, QSizePolicy.Minimum))
            for row in self._rows[first:last]:
                card = retained.get(row["id"])
                if card is None:
                    image_data = self.store.image_data(row["id"]) if row["kind"] == "image" else None
                    display_row = dict(row) if row["kind"] == "link" else row
                    if row["kind"] == "link": display_row["preview_icon"] = self.store.link_icon(row["text_data"])
                    card = Card(display_row, image_data)
                    card.clicked.connect(self._card_clicked)
                    card.menu_requested.connect(self.clip_menu)
                    card.key_requested.connect(self.keyPressEvent)
                    card.drag_enabled = self.board_id is not None and not self.search.text().strip() and not self.kind_filter.currentData()
                    card.drop_requested.connect(self.reorder_board_clip)
                    card.drag_finished.connect(self._finish_card_drag)
                    if card.drag_enabled: card.setAccessibleDescription(tr("按住并拖动以调整收藏顺序"))
                self.cards.addWidget(card)
                self.card_widgets[row["id"]] = card
                if row["id"] not in retained:
                    card.set_selected(row["id"] == self.selected_id)
                    if row["kind"] == "link": self._schedule_link_title(row)
            remaining = len(self._rows) - last
            if remaining:
                self.cards.addSpacerItem(QSpacerItem(remaining * self._card_stride - CARD_GAP, 1, QSizePolicy.Fixed, QSizePolicy.Minimum))
            if had_card_focus:
                (self.card_widgets.get(self.selected_id) or self.scroll).setFocus(Qt.OtherFocusReason)
            self.holder.update()
        finally:
            self._building_cards = False

    def refresh(self):
        self._building_cards = True
        self._clear_cards()
        self._visible_range = (-1, -1)
        self.empty_label = None
        self._rows = self.store.clips(self.board_id, self.search.text().strip(), self.kind_filter.currentData())
        self._row_indices = {row["id"]: index for index, row in enumerate(self._rows)}
        self.selected_id = self._rows[0]["id"] if self._rows else None
        if not self._rows:
            self.holder.setMinimumWidth(0)
            empty = QLabel(tr("还没有记录。复制文字、链接、图片或文件后，它们会出现在这里。") if not self.search.text() else tr("没有找到匹配的内容"))
            empty.setObjectName("subtle"); empty.setAlignment(Qt.AlignCenter)
            self.empty_label = empty; self._size_empty_label(); self.cards.addWidget(empty)
        else:
            self.holder.setMinimumWidth(len(self._rows) * self._card_stride - CARD_GAP + 12)
        self.scroll.horizontalScrollBar().setValue(0)
        self._building_cards = False
        self._update_visible_cards()

    def refresh_preserving_view(self):
        selected = self.selected_id
        offset = self.scroll.horizontalScrollBar().value()
        self.refresh()
        self.scroll.horizontalScrollBar().setValue(offset)
        if selected in self._row_indices:
            self.select_clip(selected, focus=False)

    def reorder_board_clip(self, clip_id: int, target_id: int, before: bool):
        if self.board_id is None or self.search.text().strip() or self.kind_filter.currentData(): return
        if self.store.reorder_board_clip(self.board_id, clip_id, target_id, before):
            self.refresh()
            self.select_clip(clip_id)

    def _schedule_link_title(self, row, retry=False):
        if self.store.setting("link_titles", "1") != "1": return
        url = row["text_data"]
        if not self.store.link_preview_due(url, retry): return
        if url in self._link_attempted and not retry: return
        self._link_attempted.add(url)

        def load():
            with self._link_limit:
                title, site, icon = fetch_link_preview(url)
            try: self.link_title_ready.emit(url, title, site, icon)
            except RuntimeError: pass

        threading.Thread(target=load, daemon=True).start()

    def _apply_link_title(self, url: str, title: str, site: str, icon: bytes):
        if self.store.setting("link_titles", "1") != "1": return
        if self.store.set_link_preview(url, title, site, icon):
            self.link_refresh_timer.start()

    def _refresh_link_cards(self):
        selected = self.selected_id
        offset = self.scroll.horizontalScrollBar().value()
        self.refresh()
        self.scroll.horizontalScrollBar().setValue(offset)
        if selected in self._row_indices:
            self.selected_id = selected
            for ident, card in self.card_widgets.items(): card.set_selected(ident == selected)

    def select_clip(self, clip_id, focus=True):
        index = self._row_indices.get(clip_id)
        if index is not None:
            bar = self.scroll.horizontalScrollBar()
            start = 6 + index * self._card_stride
            end = start + CARD_WIDTH
            if start < bar.value():
                bar.setValue(start)
            elif end > bar.value() + self.scroll.viewport().width():
                bar.setValue(end - self.scroll.viewport().width())
            self._update_visible_cards()
        self.selected_id = clip_id
        for ident, card in self.card_widgets.items():
            card.set_selected(ident == clip_id)
        card = self.card_widgets.get(clip_id)
        if card:
            if focus: card.setFocus(Qt.OtherFocusReason)

    def _focus_selected(self):
        card = self.card_widgets.get(self.selected_id)
        if card: card.setFocus(Qt.OtherFocusReason)
        elif self.selected_id in self._row_indices: self.select_clip(self.selected_id)
        else: self.search.setFocus(Qt.OtherFocusReason)

    def _card_clicked(self, clip_id):
        self.select_clip(clip_id)
        self.use_clip(clip_id)

    def _size_empty_label(self):
        if self.empty_label:
            self.empty_label.setFixedWidth(max(1, self.scroll.viewport().width() - 8))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        QTimer.singleShot(0, self._size_empty_label)
        QTimer.singleShot(0, self._update_visible_cards)
        if hasattr(self, "live_blur") and self.isVisible():
            self._sync_live_blur()

    def clip_menu(self, clip_id, pos, host_dialog=None):
        menu = RoundedMenu(self)
        row = self.store.get(clip_id)
        if not row: return
        rich = bool(row["html_data"] or row["mime_data"] or row["kind"] == "markdown")
        paste = menu.addAction(tr("保留格式粘贴") if rich else tr("粘贴"))
        plain = menu.addAction(tr("粘贴 Markdown 源码") if row["kind"] == "markdown" else tr("无格式粘贴"))
        plain.setEnabled(bool(row["text_data"]))
        copy = menu.addAction(tr("仅复制到剪贴板"))
        preview = menu.addAction(tr("预览")) if host_dialog is None else None
        retry_link = menu.addAction(tr("重新获取链接预览")) if row["kind"] == "link" else None
        rename = menu.addAction(tr("重命名"))
        reset_label = tr("恢复自动网页标题") if row["kind"] == "link" else tr("恢复默认名称")
        reset_title = menu.addAction(reset_label) if row["user_title"] else None
        edit = menu.addAction(tr("编辑文字")) if row["kind"] not in ("image", "files") else None
        pin = RoundedMenu(menu); pin.setTitle(tr("添加到收藏夹")); menu.addMenu(pin)
        board_actions = {}
        for board in self.store.boards(): board_actions[pin.addAction(board["name"])] = board["id"]
        unpin = menu.addAction(tr("从收藏夹移除")) if row["board_id"] else None
        menu.addSeparator(); delete = menu.addAction(tr("删除记录"))
        chosen = menu.exec(pos)
        if chosen and host_dialog is not None: host_dialog.accept()
        if chosen == paste: self.use_clip(clip_id)
        elif chosen == plain: self.use_clip(clip_id, plain=True)
        elif chosen == copy: self.use_clip(clip_id, paste=False)
        elif preview is not None and chosen == preview: self.preview_clip(clip_id)
        elif retry_link is not None and chosen == retry_link: self._schedule_link_title(row, retry=True)
        elif chosen == rename:
            title, ok = app_input_text(self, tr("重命名"), tr("标题"), text=display_title(row))
            if ok and title.strip(): self.store.rename(clip_id, title.strip()); self.refresh()
        elif reset_title is not None and chosen == reset_title:
            self.store.clear_user_title(clip_id); self.refresh()
        elif edit is not None and chosen == edit: self.edit_clip(clip_id)
        elif chosen in board_actions: self.store.set_board(clip_id, board_actions[chosen]); self.refresh()
        elif unpin is not None and chosen == unpin: self.store.set_board(clip_id, None); self.refresh()
        elif chosen == delete: self.store.delete(clip_id); self.refresh()

    def build_mime_data(self, row, plain=False):
        from PySide6.QtCore import QMimeData, QUrl
        mime = QMimeData()
        if row["kind"] == "image" and not plain:
            image = QImage.fromData(row["image_data"]); mime.setImageData(image)
        elif row["kind"] == "files" and not plain:
            mime.setUrls([QUrl.fromLocalFile(x) for x in json.loads(row["files_data"])])
        else:
            if not plain:
                for name, data in unpack_mime(row["mime_data"]).items():
                    mime.setData(name, QByteArray(data))
                if row["html_data"]:
                    mime.setHtml(row["html_data"])
                elif row["kind"] == "markdown":
                    mime.setHtml(markdown_html(row["text_data"]))
                if row["kind"] == "markdown" and not any(
                        name.lower().split(";", 1)[0] == "text/markdown"
                        for name in mime.formats()):
                    mime.setData("text/markdown; charset=UTF-8", QByteArray(row["text_data"].encode("utf-8")))
            mime.setText(row["text_data"])
        return mime

    def clipboard_write(self, row, plain=False):
        mime = self.build_mime_data(row, plain)
        self.clipboard.setMimeData(mime)
        if os.name == "nt": self.own_sequence = ctypes.windll.user32.GetClipboardSequenceNumber(); self.last_sequence = self.own_sequence

    def use_clip(self, clip_id: int, plain=False, paste=True):
        row = self.store.get(clip_id)
        if not row: return
        self.clipboard_write(row, plain)
        if paste and self.store.setting("autopaste", "1") == "1" and self.last_target and os.name == "nt":
            if self.pinned_open:
                QTimer.singleShot(40, lambda ident=clip_id: self.send_paste(ident))
            else:
                self.dismiss(after=lambda ident=clip_id: self.send_paste(ident))
        else:
            self.set_status(tr("已复制到剪贴板，可在目标应用中按 Ctrl + V"))

    def send_paste(self, clip_id: int):
        user32 = ctypes.windll.user32
        restored = bool(user32.SetForegroundWindow(self.last_target))
        if not restored or user32.GetForegroundWindow() != self.last_target:
            self.set_status(tr("已复制到剪贴板；请在目标应用按 Ctrl + V"))
            return
        # VK_CONTROL and VK_V. keybd_event is sufficient for ordinary desktop apps.
        user32.keybd_event(0x11, 0, 0, 0); user32.keybd_event(0x56, 0, 0, 0)
        user32.keybd_event(0x56, 0, 2, 0); user32.keybd_event(0x11, 0, 2, 0)
        if self.store.setting("front_pasted_items", "1") == "1":
            try:
                self.store.mark_pasted(clip_id)
                if self.board_id is None:
                    self.refresh()
            except Exception as exc:
                self.set_status(f"{tr('已发送粘贴快捷键，但前置记录失败：')}{exc}")

    def preview_clip(self, clip_id):
        """Render the captured item by type inside ClipNest's shared dialog shell."""
        row = self.store.get(clip_id)
        if not row: return
        kind = row["kind"]
        kind_name = tr(KIND_NAMES.get(kind, kind))
        dialog = AppDialog(self, f"{tr('预览')} · {kind_name}", friendly_source(row["source"]), width=620)
        panel = QFrame()
        panel.setObjectName("previewDetailPanel")
        panel.setStyleSheet(themed_css(
            "QFrame#previewDetailPanel { background:#ffffff; border:1px solid #e8e3e8; border-radius:15px; }"
            "QFrame#previewDetailPanel QLabel { background:transparent; border:0; }"))
        body = QVBoxLayout(panel)
        body.setContentsMargins(16, 14, 16, 14)
        body.setSpacing(10)
        custom_name = row["user_title"] or ""
        if custom_name and kind not in ("link", "files"):
            title = QLabel(custom_name)
            title.setTextFormat(Qt.PlainText)
            title.setWordWrap(True)
            title.setStyleSheet("font-size:14px;font-weight:700;")
            body.addWidget(title)
        content = panel
        if kind == "image":
            image = QPixmap()
            image.loadFromData(row["image_data"] or b"")
            available = (QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()).availableGeometry()
            max_height = max(180, min(500, available.height() - 210))
            image_label = QLabel()
            image_label.setAlignment(Qt.AlignCenter)
            image_label.setStyleSheet(themed_css("background:#f0f1f5;border-radius:10px;"))
            if image.isNull():
                image_label.setText(tr("无法预览图片"))
                image_label.setFixedHeight(180)
            else:
                fitted = image.scaled(550, max_height, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                image_label.setPixmap(fitted)
                image_label.setFixedHeight(max(100, fitted.height() + 20))
            body.addWidget(image_label)
            dialog.resize(620, image_label.height() + (165 if custom_name else 145))
            content = image_label
        elif kind == "color":
            raw = row["text_data"].strip()
            color = QColor(raw if raw.startswith("#") else f"#{raw}")
            details = QHBoxLayout()
            details.setSpacing(16)
            swatch = QFrame()
            swatch.setFixedSize(195, 145)
            swatch.setStyleSheet(f"background:{color.name() if color.isValid() else '#e8e3e8'};border-radius:12px;")
            details.addWidget(swatch)
            labels = QVBoxLayout()
            labels.addStretch(1)
            hex_label = QLabel(color.name().upper() if color.isValid() else raw)
            hex_label.setStyleSheet("font-size:22px;font-weight:800;")
            labels.addWidget(hex_label)
            if color.isValid():
                labels.addWidget(QLabel(f"RGB  {color.red()}, {color.green()}, {color.blue()}"))
            labels.addStretch(1)
            details.addLayout(labels, 1)
            body.addLayout(details)
            dialog.resize(620, 280 if custom_name else 255)
        elif kind == "link":
            site, host, glyph, fallback = link_identity(row["text_data"])
            heading = QHBoxLayout()
            heading.setSpacing(14)
            badge = QLabel(glyph)
            badge.setFixedSize(48, 48)
            badge.setAlignment(Qt.AlignCenter)
            badge.setStyleSheet(f"background:{fallback};color:white;border-radius:11px;font-weight:800;")
            if row["preview_icon"]:
                pixmap = QPixmap()
                if pixmap.loadFromData(row["preview_icon"]):
                    badge.setPixmap(link_icon_tile(pixmap).scaled(48, 48, Qt.KeepAspectRatio, Qt.SmoothTransformation))
                    badge.setStyleSheet("background:transparent;")
            heading.addWidget(badge)
            headings = QVBoxLayout()
            name = QLabel(display_title(row))
            name.setTextFormat(Qt.PlainText)
            name.setWordWrap(True)
            name.setStyleSheet("font-size:15px;font-weight:700;")
            headings.addWidget(name)
            headings.addWidget(QLabel(row["preview_site"] or site))
            heading.addLayout(headings, 1)
            body.addLayout(heading)
            body.addWidget(QLabel(tr("链接地址")))
            url = QLabel(row["text_data"])
            url.setTextFormat(Qt.PlainText)
            url.setTextInteractionFlags(Qt.TextSelectableByMouse)
            url.setWordWrap(True)
            body.addWidget(url)
            dialog.resize(620, 275)
        elif kind == "files":
            try:
                paths = json.loads(row["files_data"] or "[]")
            except (TypeError, ValueError):
                paths = []
            first = paths[0] if paths else ""
            heading = QHBoxLayout()
            icon = QLabel()
            icon.setFixedSize(68, 68)
            icon.setAlignment(Qt.AlignCenter)
            icon.setPixmap(file_type_icon(first, len(paths), compact=True))
            heading.addWidget(icon)
            names = QVBoxLayout()
            name = QLabel(custom_name or Path(first).name or tr("文件"))
            name.setTextFormat(Qt.PlainText)
            name.setWordWrap(True)
            name.setStyleSheet("font-size:15px;font-weight:700;")
            names.addWidget(name)
            if custom_name and first:
                names.addWidget(QLabel(Path(first).name))
            heading.addLayout(names, 1)
            body.addLayout(heading)
            body.addWidget(QLabel(tr("原始路径")))
            path_list = QTextEdit()
            path_list.setReadOnly(True)
            path_list.setPlainText("\n".join(paths))
            path_list.setFixedHeight(min(230, max(70, 28 * max(1, len(paths)))))
            body.addWidget(path_list)
            dialog.resize(620, min(530, 220 + path_list.height()))
            content = path_list
        else:
            edit = QTextEdit()
            edit.setReadOnly(True)
            if kind == "markdown":
                edit.setMarkdown(row["text_data"])
            elif row["html_data"] and kind == "text":
                edit.setHtml(row["html_data"])
            else:
                edit.setPlainText(row["text_data"])
            body.addWidget(edit)
            lines = max(row["text_data"].count("\n") + 1, (len(row["text_data"]) + 54) // 55)
            dialog.resize(620, min(650, max(210, 150 + min(lines, 20) * 22 + (25 if custom_name else 0))))
            content = edit
        dialog.body.addWidget(panel)
        for target in {content, panel}:
            target.setContextMenuPolicy(Qt.CustomContextMenu)
            target.customContextMenuRequested.connect(
                lambda point, widget=target: self.clip_menu(clip_id, widget.mapToGlobal(point), dialog))
        dialog.exec()

    def edit_clip(self, clip_id):
        row = self.store.get(clip_id)
        if not row: return
        dialog = AppDialog(self, tr("编辑文字"), width=590)
        edit = RoundedTextEdit()
        edit.setPlainText(row["text_data"])
        dialog.body.addWidget(edit)
        dialog.footer.addStretch(1)
        save = QPushButton(tr("保存"))
        save.setObjectName("accent")
        save.clicked.connect(dialog.accept)
        dialog.footer.addWidget(save)
        dialog.resize(590, 420)
        if dialog.exec() == QDialog.Accepted: self.store.edit_text(clip_id, edit.toPlainText()); self.refresh()

    def navigate_selection(self, key):
        if not self._rows: return
        current = self._row_indices.get(self.selected_id, 0)
        next_index = max(0, min(len(self._rows) - 1, current + (-1 if key == Qt.Key_Left else 1)))
        row = self._rows[next_index]
        self.select_clip(row["id"])
        self.set_status(tr("选中：") + display_title(row))

    def keyPressEvent(self, event):
        key, mods = event.key(), event.modifiers()
        if key == Qt.Key_Escape: self.dismiss(); return
        if key == Qt.Key_F and mods & Qt.ControlModifier: self.expand_search(); return
        if key == Qt.Key_Space and self.selected_id and not self.search.hasFocus(): self.preview_clip(self.selected_id); return
        if key in (Qt.Key_Return, Qt.Key_Enter) and self.selected_id and not self.search.hasFocus():
            self.use_clip(self.selected_id, plain=bool(mods & Qt.ShiftModifier)); return
        if key in (Qt.Key_Left, Qt.Key_Right) and self.selected_id:
            self.navigate_selection(key); return
        if Qt.Key_1 <= key <= Qt.Key_9 and mods & Qt.AltModifier and not mods & (Qt.ControlModifier | Qt.MetaModifier):
            index = key - Qt.Key_1
            if index < len(self._rows): self.use_clip(self._rows[index]["id"], plain=bool(mods & Qt.ShiftModifier))
            return
        super().keyPressEvent(event)

    def closeEvent(self, event):
        event.ignore(); self.dismiss()

    def shutdown(self):
        QApplication.instance().removeEventFilter(self)
        self.sync.timer.stop()
        self.sync.cancel.set()
        self.live_blur.stop()
        self.hotkey.stop(); self.tray.hide(); self.store.db.close()


def main():
    if sys.platform != "win32":
        print("ClipNest is a Windows desktop application.", file=sys.stderr); return 1
    if "--purge-user-data" in sys.argv[1:]:
        try:
            purge_user_data()
            return 0
        except (OSError, ValueError) as error:
            print(f"{tr('ClipNest 数据清理失败：')}{error}", file=sys.stderr)
            return 1
    app = QApplication(sys.argv); app.setQuitOnLastWindowClosed(False)
    background = "--background" in sys.argv[1:]
    quit_request = "--quit" in sys.argv[1:]
    server_name = APP + "-" + hashlib.sha256(str(Path.home()).encode()).hexdigest()[:12]
    client = QLocalSocket(); client.connectToServer(server_name)
    if client.waitForConnected(250):
        client.write(b"quit" if quit_request else (b"background" if background else b"show")); client.flush(); client.waitForBytesWritten(250); client.disconnectFromServer()
        return 0
    if quit_request:
        return 0
    QLocalServer.removeServer(server_name)
    server = QLocalServer(); server.listen(server_name)
    store = Store(resolve_db_path())
    first_launch_for_version = store.setting("last_started_version", "") != VERSION
    apply_language_choice(store.setting("language", "system"))
    app.setProperty("dark_mode", effective_dark_mode(store.setting("appearance_mode", "system")))
    try:
        opacity = int(store.setting("acrylic_opacity", "70"))
    except ValueError:
        opacity = 70
    app.setProperty("acrylic_opacity", opacity if opacity in {value for _, value in ACRYLIC_OPACITIES} else 70)
    app.setStyleSheet(theme_style())
    shelf = Shelf(store); app.aboutToQuit.connect(shelf.shutdown)
    QTimer.singleShot(15000, clear_update_cache)
    def another_launch():
        connection = server.nextPendingConnection()
        request = b"show"
        if connection:
            connection.waitForReadyRead(100)
            request = bytes(connection.readAll())
            connection.disconnectFromServer()
        if request == b"quit": app.quit()
        elif request != b"background": shelf.reveal()
    server.newConnection.connect(another_launch)
    if first_launch_for_version:
        store.set_setting("last_started_version", VERSION)
    if not background or first_launch_for_version:
        QTimer.singleShot(0, shelf.reveal)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
