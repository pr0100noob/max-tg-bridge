"""Диагностика и надёжная установка пакетов. Только стандартная библиотека Python.

Что умеет:
  * probe(url) / probe_tcp(host, port): проверить доступ и назвать причину отказа простым языком;
  * install_packages(): поставить пакеты (сначала только готовые, без компилятора), при неудаче
    определить причину и написать понятный текст;
  * write_report(): собрать файл data/diagnostic.txt для отправки тому, кто дал программу.
Файл отчёта не содержит токенов, паролей, номеров телефонов и имени пользователя Windows.
Программа сама ничего никуда не отправляет.

Командная строка (для bootstrap.ps1):  python diagnose.py install requirements.txt
Коды возврата: 0 пакеты стоят; 2 для этого Python нет готового пакета; 3 другая причина.
"""
from __future__ import annotations

import getpass
import os
import platform
import re
import socket
import ssl
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
REPORT = DATA / "diagnostic.txt"
PIP_LOG = DATA / "pip-install.log"

EXIT_OK, EXIT_NO_WHEEL, EXIT_OTHER = 0, 2, 3

# ---------------------------------------------------------------- проверка доступа

# Узлы, которые нужны программе. kind помогает написать подсказку.
HOSTS = {
    "telegram": "api.telegram.org",
    "pypi": "pypi.org",
    "pypi_files": "files.pythonhosted.org",
    "max": "api2.oneme.ru",
}


def classify(exc: BaseException) -> str:
    """Короткий код причины отказа: dns, timeout, cert, ssl, refused, reset, proxy, other."""
    if isinstance(exc, urllib.error.URLError) and not isinstance(exc, urllib.error.HTTPError):
        inner = exc.reason if isinstance(exc.reason, BaseException) else exc
        text = str(exc.reason)
        if "Tunnel connection failed" in text or "Proxy" in text:
            return "proxy"
        exc = inner
    if isinstance(exc, ssl.SSLCertVerificationError):
        return "cert"
    if isinstance(exc, ssl.SSLError):
        return "ssl"
    if isinstance(exc, socket.gaierror):
        return "dns"
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "timeout"
    if isinstance(exc, ConnectionRefusedError):
        return "refused"
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError)):
        return "reset"
    code = getattr(exc, "winerror", None)
    if code == 10060:
        return "timeout"
    if code == 10061:
        return "refused"
    if code in (10053, 10054):
        return "reset"
    if "Tunnel connection failed" in str(exc):
        return "proxy"
    return "other"


def has_certifi() -> bool:
    try:
        import certifi  # noqa: F401
        return True
    except ImportError:
        return False


def tls_context() -> ssl.SSLContext:
    """Проверка сертификатов ВКЛЮЧЕНА всегда. Доверяем хранилищу системы и, если установлен необязательный пакет
    certifi, ещё и списку корневых сертификатов Mozilla: на части компьютеров хранилище Windows устарело и не
    содержит нужного корня, хотя сертификат сайта настоящий."""
    ctx = ssl.create_default_context()
    try:
        import certifi
        ctx.load_verify_locations(certifi.where())
    except Exception:  # noqa: BLE001  нет certifi: остаётся хранилище системы
        pass
    return ctx


def ensure_certifi(timeout: int = 180) -> bool:
    """Пробует поставить необязательный пакет certifi. Любая неудача допустима и никому не мешает."""
    if has_certifi():
        return True
    try:
        subprocess.run(_pip_base() + ["install", "certifi", "--disable-pip-version-check", "-q"],
                       capture_output=True, timeout=timeout)
        import importlib
        importlib.invalidate_caches()
    except Exception:  # noqa: BLE001
        return False
    return has_certifi()


def probe(url: str, timeout: int = 8) -> tuple[bool, str, str]:
    """(доступно, код_причины, подробности). Любой ответ сервера, даже ошибка 404, считается «доступно»."""
    try:
        urllib.request.urlopen(url, timeout=timeout, context=tls_context()).close()
        return True, "", ""
    except urllib.error.HTTPError:
        return True, "", ""
    except Exception as e:  # noqa: BLE001
        return False, classify(e), f"{type(e).__name__}: {e}"[:200]


def probe_tcp(host: str, port: int, timeout: int = 8) -> tuple[bool, str, str]:
    try:
        socket.create_connection((host, port), timeout=timeout).close()
        return True, "", ""
    except Exception as e:  # noqa: BLE001
        return False, classify(e), f"{type(e).__name__}: {e}"[:200]


def cert_issuer(host: str, port: int = 443, timeout: int = 8) -> str:
    """Кто выдал сертификат, который предъявляет узел. Только чтение: соединение открывается без передачи
    данных и сразу закрывается. Если определить нельзя, возвращает пустую строку."""
    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with socket.create_connection((host, port), timeout=timeout) as raw:
            with ctx.wrap_socket(raw, server_hostname=host) as s:
                der = s.getpeercert(binary_form=True)
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as f:
            f.write(ssl.DER_cert_to_PEM_cert(der))
            name = f.name
        try:
            info = ssl._ssl._test_decode_cert(name)  # type: ignore[attr-defined]  # закрытая функция CPython
        finally:
            os.unlink(name)
        parts = [v for rdn in info.get("issuer", ()) for (k, v) in rdn if k in ("organizationName", "commonName")]
        return ", ".join(dict.fromkeys(parts))[:120]
    except Exception:  # noqa: BLE001
        return ""


def human(kind: str, code: str, host: str = "") -> str:
    """Причина отказа простым языком и что делать."""
    h = host or HOSTS.get(kind, "")
    if code == "cert":
        who = cert_issuer(h)
        whose = f"«{who}»" if who else "неизвестного издателя"
        if not has_certifi():
            return (f"Сертификат {h} выдан {whose}, но в Windows нет нужного корневого сертификата "
                    "(хранилище устарело). Программа может обойти это, поставив необязательное дополнение certifi: "
                    "запустите start.bat ещё раз при работающем интернете. Проверка сертификата при этом остаётся "
                    "включённой.")
        return (f"Сертификат {h} выдан {whose}, но ему не доверяют ни Windows, ни список сертификатов Mozilla. "
                "Обычно это значит, что защищённое соединение перехватывает антивирус, фильтр сети или провайдер, "
                "и передавать через него данные бота небезопасно. Отключите проверку HTTPS в антивирусе для этого "
                "сайта, включите VPN на весь компьютер или подключитесь к другой сети.")
    if code == "proxy":
        return (f"Прокси-сервер отказал в доступе к {h}. Проверьте настройки прокси в Windows "
                "(Параметры, Сеть, Прокси) или отключите его.")
    base = {
        "dns": f"Не находится адрес {h}: нет интернета или имя заблокировано.",
        "timeout": f"{h} не отвечает: медленный интернет или блокировка.",
        "refused": f"{h} отказывает в соединении: обычно блокировка.",
        "reset": f"Соединение с {h} обрывается: обычно блокировка.",
        "ssl": f"Не удалось установить защищённое соединение с {h}.",
        "other": f"Нет связи с {h}.",
    }.get(code, f"Нет связи с {h}.")
    if kind == "telegram":
        return (base + " Если в браузере Telegram открывается, а здесь нет, значит VPN включён только "
                "в браузере (расширением). Включите VPN на весь компьютер.")
    return base + " Проверьте интернет; если сайт блокируется, включите VPN или прокси на весь компьютер."


# ---------------------------------------------------------------- очистка отчёта от личного

def sanitize(text: str) -> str:
    text = re.sub(r"\d{6,}:[A-Za-z0-9_-]{30,}", "<токен>", text)           # токен Telegram-бота
    # телефоны: с плюсом или российский вид 8/7 и 10 цифр; даты и время (2026-12-01 18:35:28) не задеваем
    text = re.sub(r"\+\d[\d\s()-]{8,}\d", "<номер>", text)
    text = re.sub(r"(?<![\w.:-])[78][\s(-]*\d{3}[\s)-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}(?![\w:-])", "<номер>", text)
    text = re.sub(r"(//)[^/\s:@]+:[^/\s@]+@", r"\1***@", text)               # пароль в адресе прокси
    names = {getpass.getuser(), Path.home().name}
    for n in filter(None, names):
        if len(n) >= 2:
            text = re.sub(re.escape(n), "<пользователь>", text, flags=re.IGNORECASE)
    return text


# ---------------------------------------------------------------- установка пакетов

def _pip_base() -> list[str]:
    fake = os.environ.get("MAXTG_PIP_FAKE")  # только для проверок кода: подставной pip
    if fake:
        return [sys.executable, fake]
    return [sys.executable, "-m", "pip"]


def _run_pip(args: list[str], say, shown: set[str], log: list[str]) -> int:
    p = subprocess.Popen(
        _pip_base() + ["install"] + args + ["--disable-pip-version-check"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
    )
    assert p.stdout is not None
    for ln in p.stdout:
        ln = ln.rstrip()
        log.append(ln)
        if ln.startswith("Collecting "):
            name = ln.split()[1]
            if name not in shown:
                shown.add(name)
                say("  Скачиваю: " + name)
        elif ln.startswith("Installing collected"):
            say("  Устанавливаю скачанное...")
    p.wait()
    return p.returncode


_RE_NO_WHEEL = re.compile(
    r"Microsoft Visual C\+\+|Failed to build|vcvarsall|Building wheel for|metadata-generation-failed|"
    r"subprocess-exited-with-error|error: command .* failed|No matching distribution found", re.I)
_RE_NET = re.compile(
    r"ProxyError|SSLError|Max retries exceeded|timed out|Temporary failure|getaddrinfo|Name or service|"
    r"Connection (?:aborted|broken|reset|refused)|NewConnectionError|Could not fetch URL", re.I)


def cause_of(log: list[str]) -> tuple[str, str]:
    """(код_причины, имя_пакета): no_wheel, net или other."""
    text = "\n".join(log)
    pkg = ""
    m = re.search(r"Failed to build\W+([A-Za-z0-9_.\-]+)", text) or re.search(
        r"No matching distribution found for ([A-Za-z0-9_.\-]+)", text)
    if m:
        pkg = m.group(1)
    if _RE_NO_WHEEL.search(text):
        return "no_wheel", pkg
    if _RE_NET.search(text):
        return "net", pkg
    return "other", pkg


def python_info() -> str:
    bits = struct.calcsize("P") * 8
    return f"Python {platform.python_version()}, {bits} бит, {platform.machine()}"


def install_packages(req: Path, say=print) -> tuple[bool, str, str, list[str]]:
    """Ставит пакеты. Возвращает (успех, код_причины, имя_пакета, журнал).

    Порядок: 1) только готовые пакеты (компилятор не нужен); 2) повтор с обновлением pip или с
    паузой при сбое сети; 3) обычная установка, на случай чистого Python-пакета без колеса.
    """
    shown: set[str] = set()
    log: list[str] = []
    r = ["-r", str(req)]
    binary = ["--only-binary=:all:"]
    if _run_pip(r + binary, say, shown, log) == 0:
        return True, "", "", log
    first_cause, _ = cause_of(log)
    if first_cause == "net":
        say("  Сбой сети, пробую ещё раз...")
        time.sleep(3)
        ok = _run_pip(r + binary + ["--retries", "5", "--timeout", "30"], say, shown, log) == 0
    else:
        say("  Обновляю установщик пакетов и пробую ещё раз...")
        _run_pip(["--upgrade", "pip"], say, shown, [])
        ok = _run_pip(r + binary, say, shown, log) == 0
    if ok:
        return True, "", "", log
    say("  Пробую обычную установку...")
    if _run_pip(r, say, shown, log) == 0:
        return True, "", "", log
    code, pkg = cause_of(log[-60:])
    return False, code, pkg, log


def explain_install_failure(code: str, pkg: str) -> list[str]:
    """Понятный текст о том, почему пакеты не встали и что делать."""
    who = f" «{pkg}»" if pkg else ""
    if code == "no_wheel" and sys.version_info[:2] > (3, 13):
        return [
            f"Ваш Python {platform.python_version()} слишком новый: для него ещё нет готового пакета{who}, "
            "а собрать его на этом компьютере нечем.",
            "Решение: Python 3.12 или 3.13 (на Windows его поставит start.bat рядом с вашим, ваш при этом не меняется).",
        ]
    if code == "no_wheel":
        return [
            f"Для вашего Python ({python_info()}) нет готового пакета{who}, а собрать его на этом компьютере нечем.",
            "Обычно это значит, что стоит нестандартный или 32-битный Python.",
            "Решение: официальный 64-битный Python с https://www.python.org/downloads/ (на Windows его поставит start.bat).",
        ]
    if code == "net":
        out = []
        for kind in ("pypi", "pypi_files"):
            ok, c, _ = probe(f"https://{HOSTS[kind]}/", 8)
            if not ok:
                out.append(human(kind, c))
        return out or ["Сбой сети при скачивании пакетов. Проверьте интернет, VPN или прокси и повторите."]
    return ["Не удалось установить пакеты по неизвестной причине. Подробности в файле отчёта."]


def _pip_version() -> str:
    try:
        r = subprocess.run(_pip_base() + ["--version"], capture_output=True, text=True, timeout=30)
        return (r.stdout or r.stderr).strip().split(" from ")[0]
    except Exception:  # noqa: BLE001
        return "не определена"


def write_report(extra: list[str] | None = None) -> Path | None:
    """Собирает data/diagnostic.txt. Возвращает путь или None, если писать некуда."""
    lines = [
        "Отчёт диагностики max-tg-bridge",
        "Время: " + time.strftime("%Y-%m-%d %H:%M:%S"),
        "Система: " + platform.platform(),
        "Python: " + python_info() + " | " + sys.version.split("\n")[0],
        "Откуда запущен Python: " + sys.executable,
        "pip: " + _pip_version(),
    ]
    try:
        lines.append("Версия программы: " + (BASE / ".version").read_text(encoding="utf-8").strip()[:7])
    except OSError:
        lines.append("Версия программы: не определена")
    try:
        prox = {k: v for k, v in urllib.request.getproxies().items()}
    except Exception:  # noqa: BLE001
        prox = {}
    lines.append("Прокси, которые видит Python: " + (str(prox) if prox else "нет"))
    lines.append("")
    lines.append("Проверки доступа:")
    for kind in ("telegram", "pypi", "pypi_files"):
        url = "https://api.telegram.org/bot0/getMe" if kind == "telegram" else f"https://{HOSTS[kind]}/"
        ok, c, d = probe(url, 8)
        lines.append(f"  {HOSTS[kind]}: {'доступен' if ok else 'НЕТ (' + c + '): ' + d}")
        if not ok and c == "cert":
            lines.append(f"    сертификат выдан: {cert_issuer(HOSTS[kind]) or 'определить не удалось'}")
    ok, c, d = probe_tcp(HOSTS["max"], 443, 8)
    lines.append(f"  {HOSTS['max']}:443: {'доступен' if ok else 'НЕТ (' + c + '): ' + d}")
    if extra:
        lines.append("")
        lines.extend(extra)
    try:
        DATA.mkdir(exist_ok=True)
        REPORT.write_text(sanitize("\n".join(lines)) + "\n", encoding="utf-8")
        return REPORT
    except OSError:
        return None


def main(argv: list[str]) -> int:
    if len(argv) >= 3 and argv[1] == "install":
        ok, code, pkg, log = install_packages(Path(argv[2]))
        if ok:
            print("Пакеты установлены.")
            return EXIT_OK
        print("\nНе удалось установить пакеты.")
        for ln in explain_install_failure(code, pkg):
            print("  " + ln)
        path = write_report(["Журнал установки (последние строки):"] + log[-60:])
        if path:
            print(f"\nОтчёт для того, кто дал вам программу: {path}")
        return EXIT_NO_WHEEL if code == "no_wheel" else EXIT_OTHER
    if len(argv) >= 2 and argv[1] == "report":
        path = write_report()
        print(f"Отчёт записан: {path}" if path else "Не удалось записать отчёт.")
        return 0
    print("Использование: python diagnose.py install requirements.txt | report")
    return 1


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass
    sys.exit(main(sys.argv))
