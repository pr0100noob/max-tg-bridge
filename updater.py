"""Автообновление программы с GitHub при каждом запуске, без вопросов.

Как работает:
  1. Спрашивает у GitHub номер последней версии (коммит) ветки main.
  2. Если он отличается от установленного (файл .version), скачивает архив ТОЛЬКО этой версии.
  3. Проверяет архив: нужные файлы на месте, весь код .py без синтаксических ошибок.
  4. Сохраняет текущие файлы в папку .prev, заменяет файлы, при необходимости доустанавливает пакеты.
  5. Пробует импортировать новый код. Не получилось: возвращает прежние файлы и запоминает,
     что эта версия плохая (.bad_version), чтобы не повторять попытку на каждом запуске.
Если GitHub недоступен или что-то пошло не так, программа просто запускается на текущей версии.
Папка data (вход в Max, токен бота, настройки) никогда не трогается.
start.bat и start.sh не обновляются автоматически (они выполняются в этот момент).
"""
from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
REPO = "pr0100noob/max-tg-bridge"
BRANCH = "main"
# адреса можно подменить только для проверок кода
API_SHA = os.environ.get("MAXTG_UPDATE_API", f"https://api.github.com/repos/{REPO}/commits/{BRANCH}")
ZIP_BASE = os.environ.get("MAXTG_UPDATE_ZIP", f"https://codeload.github.com/{REPO}/zip/")

VERSION_FILE = BASE / ".version"
BAD_FILE = BASE / ".bad_version"
PREV_DIR = BASE / ".prev"

REQUIRED = {"core.py", "wizard.py", "errors.py", "updater.py", "diagnose.py", "requirements.txt"}
SKIP = {"start.bat", "start.sh"}  # выполняются прямо сейчас, подменять их на лету нельзя
ALLOWED_SUFFIX = {".py", ".ps1", ".txt", ".md"}
ALLOWED_NAMES = {"LICENSE"}
MAX_TOTAL = 5 * 1024 * 1024


def say(text: str) -> None:
    print(text, flush=True)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _latest_sha() -> str | None:
    req = urllib.request.Request(API_SHA, headers={"Accept": "application/vnd.github.sha", "User-Agent": "max-tg-bridge-updater"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            sha = r.read(200).decode("ascii", "ignore").strip()
    except Exception:  # noqa: BLE001  нет сети, лимит GitHub, прокси: это не ошибка, просто не обновляемся
        return None
    return sha if len(sha) == 40 and all(c in "0123456789abcdef" for c in sha) else None


def _download(sha: str) -> bytes:
    req = urllib.request.Request(ZIP_BASE + sha, headers={"User-Agent": "max-tg-bridge-updater"})
    with urllib.request.urlopen(req, timeout=40) as r:
        data = r.read(MAX_TOTAL + 1)
    if len(data) > MAX_TOTAL:
        raise ValueError("архив больше 5 МБ")
    return data


def _extract(data: bytes) -> dict[str, bytes]:
    """Достаёт из архива только файлы верхнего уровня из белого списка и проверяет их."""
    files: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            parts = info.filename.split("/")
            if len(parts) != 2:  # первая часть это папка архива, дальше только файлы прямо в корне
                continue
            name = parts[1]
            if not name or name in SKIP or name.startswith("."):
                continue
            if Path(name).suffix not in ALLOWED_SUFFIX and name not in ALLOWED_NAMES:
                continue
            files[name] = z.read(info)
    missing = REQUIRED - set(files)
    if missing:
        raise ValueError("в архиве нет файлов: " + ", ".join(sorted(missing)))
    for name, content in files.items():
        if name.endswith(".py"):
            compile(content, name, "exec")  # SyntaxError, если код сломан
        if name.endswith(".ps1"):
            text = content.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")  # PowerShell 5.1 любит CRLF
            files[name] = text
    return files


def _backup(names: list[str]) -> None:
    if PREV_DIR.exists():
        shutil.rmtree(PREV_DIR, ignore_errors=True)
    PREV_DIR.mkdir(exist_ok=True)
    existing = []
    for n in names:
        p = BASE / n
        if p.exists():
            shutil.copy2(p, PREV_DIR / n)
            existing.append(n)
    (PREV_DIR / "_existing.txt").write_text("\n".join(existing), encoding="utf-8")


def _rollback(names: list[str]) -> None:
    existing = set(_read(PREV_DIR / "_existing.txt").splitlines())
    for n in names:
        p = BASE / n
        if n in existing and (PREV_DIR / n).exists():
            shutil.copy2(PREV_DIR / n, p)
        elif p.exists():
            p.unlink()  # такого файла раньше не было


def _smoke_ok() -> bool:
    try:
        r = subprocess.run([sys.executable, "-c", "import core, errors, diagnose, aiohttp, pymax"], cwd=str(BASE),
                           capture_output=True, timeout=90)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def check_and_update() -> bool:
    """Возвращает True, если файлы заменены и программу нужно запустить заново."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, OSError):
            pass
    sha = _latest_sha()
    if not sha:
        say("Проверка обновлений: нет связи с GitHub, запускаю текущую версию.")
        return False
    if sha == _read(VERSION_FILE) or sha == _read(BAD_FILE):
        return False
    say(f"Найдена новая версия ({sha[:7]}). Обновляюсь, это займёт несколько секунд...")
    names: list[str] = []
    try:
        files = _extract(_download(sha))
        old_req = _read(BASE / "requirements.txt")
        names = sorted(files)
        _backup(names)
        for n in names:
            tmp = BASE / (n + ".new")
            tmp.write_bytes(files[n])
            os.replace(tmp, BASE / n)
        if _read(BASE / "requirements.txt") != old_req:
            say("Обновляю пакеты...")
            r = subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-q",
                                "-r", str(BASE / "requirements.txt")], cwd=str(BASE), capture_output=True, timeout=600)
            if r.returncode != 0:
                raise RuntimeError("не удалось поставить новые пакеты")
        if not _smoke_ok():
            raise RuntimeError("новый код не запускается")
    except Exception as e:  # noqa: BLE001
        if names:
            try:
                _rollback(names)
            except Exception:  # noqa: BLE001
                pass
        try:
            BAD_FILE.write_text(sha, encoding="utf-8")
        except OSError:
            pass
        say(f"Обновление не удалось ({e}). Вернул прежнюю версию и запускаю её.")
        return False
    VERSION_FILE.write_text(sha, encoding="utf-8")
    say(f"Обновлено до версии {sha[:7]}. Запускаю заново.")
    return True
