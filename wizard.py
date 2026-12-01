"""Мастер настройки и запуска моста Max -> Telegram.

Запуск: двойной щелчок по start.bat (Windows) или ./start.sh (Linux, Mac).
Все шаги с пояснениями, можно возвращаться назад и повторять любой шаг.
Модуль до проверки зависимостей использует только стандартную библиотеку Python.
"""
from __future__ import annotations

import asyncio
import getpass
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# Автообновление с GitHub при каждом запуске, без вопросов (подробности в updater.py).
# Любая ошибка здесь не мешает запуску. MAXTG_NO_UPDATE=1 отключает проверку (нужно для проверок кода).
if os.environ.get("MAXTG_NO_UPDATE") != "1" and os.environ.get("MAXTG_UPDATED") != "1":
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import updater

        if updater.check_and_update():
            sys.exit(subprocess.call([sys.executable, str(Path(__file__).resolve())] + sys.argv[1:],
                                     env=dict(os.environ, MAXTG_UPDATED="1")))
    except Exception:  # noqa: BLE001  обновление не должно мешать запуску
        pass

import diagnose
from errors import explain, explain_telegram

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
SETTINGS = DATA / "settings.json"
REQ = BASE / "requirements.txt"
MIN_PY = (3, 10)
TG_API = os.environ.get("MAXTG_TG_API", "https://api.telegram.org")  # переменная нужна только для проверок кода
MAX_HOST = ("api2.oneme.ru", 443)

OK, BAD = "[ OK ]", "[ !! ]"


# ---------------------------------------------------------------- вспомогательное

class LoginCancelled(Exception):
    pass


class InputClosed(Exception):
    """Ввод закрыт (окно закрыто или нажато Ctrl+Z): продолжать некому."""


class TgFail(Exception):
    def __init__(self, code: int, desc: str) -> None:
        super().__init__(f"{code}: {desc}")
        self.code, self.desc = code, desc


def load() -> dict:
    try:
        return json.loads(SETTINGS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save(st: dict) -> None:
    DATA.mkdir(exist_ok=True)
    SETTINGS.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(SETTINGS, 0o600)  # на Windows не действует, на Linux и Mac закрывает файл от других
    except OSError:
        pass


def line() -> None:
    print("-" * 66)


def title(text: str) -> None:
    print()
    line()
    print(text)
    line()


def say(text: str = "") -> None:
    print(text)


def ask(prompt: str, secret: bool = False) -> str:
    try:
        return (getpass.getpass(prompt) if secret else input(prompt)).strip()
    except EOFError:
        raise InputClosed() from None


def choose(options: list[tuple[str, str]], prompt: str = "Ваш выбор") -> str:
    keys = {k for k, _ in options}
    while True:
        for k, label in options:
            say(f"  {k} - {label}")
        ans = ask(f"{prompt}: ").lower()
        if ans in keys:
            return ans
        say("  Такого пункта нет. Введите цифру из списка.")


def session_exists() -> bool:
    f = DATA / "max_session.db"
    return f.exists() and f.stat().st_size > 0


def tg_api(token: str, method: str, http_timeout: int = 30, **params):
    url = f"{TG_API}/bot{token}/{method}"
    req = urllib.request.Request(
        url, data=json.dumps(params).encode(), headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=http_timeout, context=diagnose.tls_context()) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            body = json.load(e)
        except ValueError:
            raise TgFail(e.code, str(e.reason)) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise TgFail(0, "нет связи с Telegram") from None
    if not body.get("ok"):
        raise TgFail(int(body.get("error_code", 0)), body.get("description", ""))
    return body["result"]


def tg_message(e: TgFail) -> str:
    return explain_telegram(e.code, e.desc)


# ---------------------------------------------------------------- шаг 1: проверка компьютера

def _pip_cmd() -> list[str]:
    return [sys.executable, "-m", "pip", "install", "-r", str(REQ)]


def _missing_packages() -> list[str]:
    missing = []
    try:
        import aiohttp  # noqa: F401
    except ImportError:
        missing.append("aiohttp")
    try:
        import pymax  # noqa: F401
    except ImportError:
        missing.append("maxapi-python")
    return missing


def confirm(prompt: str) -> bool:
    while True:
        a = ask(f"{prompt} (y - да, n - нет): ").lower()
        if a in ("y", "yes", "д", "да"):
            return True
        if a in ("n", "no", "н", "нет"):
            return False
        say("  Введите y или n.")


def _pip_install() -> bool:
    """Ставит пакеты с автоисправлением (см. diagnose.py). При неудаче объясняет причину и пишет отчёт."""
    ok, code, pkg, log = diagnose.install_packages(REQ, say)
    if ok:
        return True
    say("\nНе удалось установить пакеты.")
    for ln in diagnose.explain_install_failure(code, pkg):
        say("  " + ln)
    if code == "no_wheel" and os.name == "nt":
        say("  Закройте это окно и запустите start.bat: он сам поставит официальный Python и повторит установку.")
    path = diagnose.write_report(["Журнал установки (последние строки):"] + log[-60:])
    if path:
        say(f"\nОтчёт для того, кто дал вам программу: {path}")
    return False


def step_check(st: dict) -> str:
    title("ШАГ 1. Проверка компьютера")
    say("Сначала я только смотрю, ничего не меняется и никуда не отправляется.\n")
    while True:
        problems = []

        py_ok = sys.version_info >= MIN_PY
        say(f"{OK if py_ok else BAD} Python {sys.version_info.major}.{sys.version_info.minor} (нужен {MIN_PY[0]}.{MIN_PY[1]} или новее)")
        if not py_ok:
            problems.append("python")

        missing = _missing_packages()
        say(f"{OK if not missing else BAD} Нужные пакеты Python" + ("" if not missing else f" (не хватает: {', '.join(missing)})"))
        if missing:
            problems.append("packages")

        # Проверяем тем же адресом, каким пользуется мост (запрос getMe), а не главной страницей:
        # главная перенаправляет на другой сайт, и проверка могла падать зря.
        tg_ok, tg_code, tg_detail = diagnose.probe(f"{TG_API}/bot0/getMe")
        if not tg_ok and tg_code == "cert" and not diagnose.has_certifi() and not missing:
            # В Windows может не быть нужного корневого сертификата. Необязательное дополнение certifi это обходит
            # без отключения проверки. Не получилось: ничего страшного, идём дальше.
            say("  Проверяю список сертификатов: ставлю необязательное дополнение certifi...")
            if diagnose.ensure_certifi():
                tg_ok, tg_code, tg_detail = diagnose.probe(f"{TG_API}/bot0/getMe")
        say(f"{OK if tg_ok else BAD} Доступ к Telegram")
        if not tg_ok:
            problems.append("telegram")

        max_ok, max_code, max_detail = diagnose.probe_tcp(*MAX_HOST)
        say(f"{OK if max_ok else BAD} Доступ к серверу Max")
        if not max_ok:
            problems.append("max")

        try:
            DATA.mkdir(exist_ok=True)
            probe = DATA / ".probe"
            probe.write_text("x")
            probe.unlink()
            disk_ok = True
        except OSError:
            disk_ok = False
        say(f"{OK if disk_ok else BAD} Запись в папку data рядом с программой")
        if not disk_ok:
            problems.append("disk")

        if not problems:
            st["checked"] = True
            save(st)
            say("\nВсё готово.")
            return "ok"

        st["checked"] = False
        say("\nЧто нужно сделать:")
        if "python" in problems:
            say("  - Нужен Python 3.10 или новее. Эта программа сейчас запущена со старым Python.")
            say("    Windows: закройте окно и запустите start.bat, он сам скачает и установит Python (спросит y/n).")
            say("    Linux/Mac: установите Python 3.10+ (Ubuntu: sudo apt install python3 python3-venv; Mac: brew install python)")
            say("    и запустите start.sh заново.")
        if "telegram" in problems:
            say("  - " + diagnose.human("telegram", tg_code))
        if "max" in problems:
            say("  - " + diagnose.human("max", max_code))
        if "telegram" in problems or "max" in problems:
            rep = diagnose.write_report()
            if rep:
                say(f"    Подробности для того, кто дал вам программу: {rep}")
        if "disk" in problems:
            say("  - Нет прав на запись: перенесите папку программы туда, где они есть (например, на рабочий стол).")

        if "packages" in problems and "python" not in problems:
            pypi_ok, pypi_code, _ = diagnose.probe("https://pypi.org/simple/")
            say("  - Скачать с pypi.org и установить пакеты: aiohttp, maxapi-python и их зависимости (около 5 МБ).")
            say("    Вручную это команда:")
            say("    " + " ".join(f'"{x}"' if " " in x else x for x in _pip_cmd()))
            if not pypi_ok:
                say("    Внимание: " + diagnose.human("pypi", pypi_code))
            say()
            if pypi_ok and confirm("Скачать и установить пакеты сейчас?"):
                say("\nУстанавливаю пакеты, это займёт до минуты...")
                if _pip_install():
                    say("Пакеты установлены. Проверяю заново.\n")
                    continue
                say("\nУстановка не удалась. Проверьте интернет, VPN или прокси и повторите.")
            elif pypi_ok:
                say("\nХорошо, ничего не сделано. Без этих пакетов программа работать не сможет.")

        say()
        # Сеть (Telegram, Max) только предупреждает: установку и настройку она не блокирует,
        # а настоящую связь покажут следующие шаги.
        only_network = all(p in ("telegram", "max") for p in problems)
        options = [("1", "Проверить ещё раз")]
        if only_network:
            options.append(("2", "Продолжить, несмотря на предупреждение"))
        options.append(("0", "Вернуться в меню"))
        ch = choose(options)
        if ch == "0":
            return "menu"
        if ch == "2":
            st["checked"] = True
            save(st)
            say("\nХорошо, продолжаем. Если связи нет, следующие шаги подскажут, что сделать.")
            return "ok"
        say()


# ---------------------------------------------------------------- шаг 2: предупреждение

def step_risk(st: dict) -> str:
    title("ШАГ 2. Важное предупреждение")
    say("Как это работает: программа входит в ваш аккаунт Max так же, как приложение")
    say("на ещё одном устройстве, и пересылает личные диалоги в вашу группу Telegram.\n")
    say("Что нужно знать до начала:")
    say("  1. Это НЕОФИЦИАЛЬНЫЙ способ. Max не выдавал такого разрешения, и правила Max")
    say("     могут его запрещать. Max может ограничить или заблокировать аккаунт.")
    say("     Авторы библиотеки, на которой всё построено, за это не отвечают.")
    say("  2. Для входа Max требует включить двухфакторную защиту (пароль при входе).")
    say("  3. Всё, что клиенты пишут вам в Max, будет видно всем участникам вашей группы Telegram.")
    say("  4. Данные для входа хранятся только на этом компьютере, в папке data. Не копируйте")
    say("     эту папку и не отправляйте её другим: в ней доступ к вашему аккаунту.")
    say("  5. Если что-то пойдёт не так, всё можно отключить: закройте программу и в приложении Max")
    say("     завершите сессию в списке устройств.\n")
    if st.get("risk_accepted"):
        say("Вы уже подтвердили это раньше.")
        ch = choose([("1", "Оставить как есть"), ("2", "Прочитать и подтвердить заново"), ("0", "В меню")])
        if ch == "0":
            return "menu"
        if ch == "1":
            return "ok"
    ans = ask("Если вы понимаете риски и согласны, введите слово «да» (или Enter, чтобы вернуться): ").lower()
    if ans == "да":
        st["risk_accepted"] = True
        save(st)
        return "ok"
    say("\nБез согласия дальше идти нельзя.")
    return "fail"


# ---------------------------------------------------------------- шаг 3: бот Telegram

def step_bot(st: dict) -> str:
    title("ШАГ 3. Telegram-бот")
    say("Бот это «почтальон»: он будет приносить сообщения клиентов в вашу группу.")
    say("Создаётся за минуту, бесплатно:\n")
    say("  1. В Telegram найдите @BotFather (у него синяя галочка) и откройте чат.")
    say("  2. Отправьте ему команду  /newbot")
    say("  3. Придумайте название (любое) и логин (латиницей, обязательно оканчивается на «bot»).")
    say("  4. BotFather пришлёт токен: длинную строку вида 123456789:AAE... Скопируйте её.")
    say("  Токен это пароль от бота. Не показывайте его другим.\n")
    if st.get("bot_token"):
        say(f"Сейчас подключён бот @{st.get('bot_username', '?')}.")
        ch = choose([("1", "Оставить этого бота"), ("2", "Ввести другой токен"), ("0", "В меню")])
        if ch == "0":
            return "menu"
        if ch == "1":
            return "ok"
    while True:
        token = ask("Вставьте токен бота (или 0, чтобы вернуться): ")
        if token in ("0", ""):
            return "fail"
        if not re.fullmatch(r"\d{5,}:[\w-]{30,}", token):
            say("  Это не похоже на токен. Он выглядит как 123456789:AAEhBP0... (цифры, двоеточие, длинная строка).")
            continue
        try:
            me = tg_api(token, "getMe")
        except TgFail as e:
            say("\n" + tg_message(e) + "\n")
            continue
        st.update(bot_token=token, bot_username=me.get("username", ""), bot_id=me.get("id"))
        save(st)
        say(f"\nГотово: бот @{me.get('username')} найден.")
        if me.get("can_join_groups") is False:
            say("Внимание: у бота запрещено добавление в группы. У @BotFather выполните /mybots, выберите бота,")
            say("«Bot Settings», «Allow Groups?» и включите. Потом вернитесь к этому шагу.")
            return "fail"
        return "ok"


# ---------------------------------------------------------------- шаг 4: группа Telegram

def _collect(token: str, seconds: int, found, want_stop) -> bool:
    """Читает свежие сообщения бота до seconds секунд. found(upd) складывает нужное; want_stop() = хватит."""
    offset = None
    end = time.time() + seconds
    while time.time() < end:
        params = {"timeout": 4, "limit": 100, "allowed_updates": ["message", "my_chat_member"]}
        if offset is not None:
            params["offset"] = offset
        updates = tg_api(token, "getUpdates", http_timeout=15, **params)
        for u in updates:
            offset = u["update_id"] + 1
            found(u)
        if want_stop():
            return True
        print(".", end="", flush=True)
    return want_stop()


def _verify_group(st: dict, chat_id: int) -> list[str]:
    """Возвращает список проблем с группой (пустой, если всё хорошо)."""
    token = st["bot_token"]
    problems = []
    try:
        chat = tg_api(token, "getChat", chat_id=chat_id)
        if chat.get("type") != "supergroup":
            problems.append("Группа ещё обычная. Включите в ней «Темы»: тогда она станет супергруппой. Потом напишите в группе любое сообщение и повторите поиск.")
        elif not chat.get("is_forum"):
            problems.append("В группе не включены «Темы»: откройте группу, «Управление группой», включите переключатель «Темы».")
        me = tg_api(token, "getChatMember", chat_id=chat_id, user_id=st["bot_id"])
        if me.get("status") != "administrator":
            problems.append("Бот не администратор: в списке участников группы откройте бота и выберите «Назначить администратором».")
        elif not me.get("can_manage_topics"):
            problems.append("У бота-администратора нет права «Управление темами»: включите его в правах бота.")
    except TgFail as e:
        problems.append(tg_message(e))
    return problems


def step_group(st: dict) -> str:
    title("ШАГ 4. Группа Telegram")
    if not st.get("bot_token"):
        say("Сначала нужно подключить бота (шаг 3).")
        return "fail"
    say("Сюда будут приходить сообщения клиентов: каждый клиент получит свою тему (отдельную ветку).\n")
    say("  1. В Telegram создайте новую группу (любое название), добавьте в неё себя.")
    say("  2. Откройте группу: «Управление группой» (значок карандаша или название вверху),")
    say("     найдите «Темы» и включите переключатель.")
    say(f"  3. Добавьте в группу бота @{st.get('bot_username')} (кнопка «Добавить участника»).")
    say("  4. Откройте бота в списке участников и сделайте его администратором.")
    say("     В правах обязательно включите «Управление темами». Остальное можно не трогать.")
    say("     Режим «Анонимный администратор» для вас включать не нужно.")
    say("  5. Напишите в группе любое сообщение, например «привет».\n")
    if st.get("group_id"):
        say(f"Сейчас выбрана группа «{st.get('group_title', '?')}».")
        ch = choose([("1", "Проверить её ещё раз"), ("2", "Найти другую группу"), ("0", "В меню")])
        if ch == "0":
            return "menu"
        if ch == "1":
            problems = _verify_group(st, int(st["group_id"]))
            if not problems:
                say("Группа в порядке.")
                return "ok"
            say("\nПроблемы:")
            for p in problems:
                say("  - " + p)
            return "fail"
    ask("Когда всё сделаете, нажмите Enter, и я поищу группу...")
    chats: dict[int, tuple[str, str]] = {}

    def found(u: dict) -> None:
        for key in ("message", "my_chat_member"):
            c = (u.get(key) or {}).get("chat") or {}
            if c.get("type") in ("group", "supergroup"):
                chats[int(c["id"])] = (c.get("title", "без названия"), c["type"])

    try:
        say("Ищу (до 60 секунд, остановить: Ctrl+C) ", )
        _collect(st["bot_token"], 60, found, lambda: bool(chats))
    except TgFail as e:
        say("\n\n" + tg_message(e))
        return "fail"
    except KeyboardInterrupt:
        say("\nПоиск остановлен.")
        return "fail"
    say()
    if not chats:
        say("\nБот пока не видит ни одной группы.")
        say("Проверьте, что бот добавлен в группу, и напишите в группе любое сообщение. Потом повторите шаг.")
        return "fail"
    # для одинаковых названий оставляем супергруппу (после включения тем номер группы меняется)
    by_title: dict[str, tuple[int, str]] = {}
    for cid, (ttl, typ) in chats.items():
        if ttl not in by_title or typ == "supergroup":
            by_title[ttl] = (cid, typ)
    items = list(by_title.items())
    if len(items) == 1:
        ttl, (cid, _) = items[0]
        say(f"Нашёл группу «{ttl}».")
        if choose([("1", "Да, это она"), ("2", "Нет, повторить поиск")]) == "2":
            return "fail"
    else:
        say("Нашёл несколько групп. Выберите нужную:")
        opts = [(str(i + 1), ttl) for i, (ttl, _) in enumerate(items)] + [("0", "Ни одна не подходит")]
        ch = choose(opts)
        if ch == "0":
            return "fail"
        ttl, (cid, _) = items[int(ch) - 1]
    problems = _verify_group(st, cid)
    if problems:
        say("\nГруппа найдена, но ещё не готова:")
        for p in problems:
            say("  - " + p)
        say("\nИсправьте это и выберите «Повторить шаг».")
        return "fail"
    st.update(group_id=cid, group_title=ttl)
    save(st)
    say(f"\nГотово: группа «{ttl}» подходит.")
    return "ok"


# ---------------------------------------------------------------- шаг 5: кто отвечает

def step_allowed(st: dict) -> str:
    title("ШАГ 5. Кто может отвечать клиентам")
    if not st.get("bot_token"):
        say("Сначала нужно подключить бота (шаг 3).")
        return "fail"
    say("Ответ клиенту в Max уйдёт только от людей из этого списка. Остальные участники группы")
    say("смогут читать переписку, но писать клиентам от вашего имени не смогут.\n")
    while True:
        ids = st.get("allowed_user_ids", [])
        names = st.get("allowed_names", {})
        say("Сейчас разрешено: " + (", ".join(f"{names.get(str(i), i)}" for i in ids) if ids else "никому"))
        ch = choose([
            ("1", "Добавить себя (напишу вам, что сделать)"),
            ("2", "Добавить другого сотрудника по его Telegram-id (число)"),
            ("3", "Очистить список"),
            ("0", "Готово" if ids else "Вернуться в меню"),
        ])
        if ch == "0":
            return "ok" if ids else "menu"
        if ch == "3":
            st["allowed_user_ids"], st["allowed_names"] = [], {}
            save(st)
            continue
        if ch == "2":
            raw = ask("Telegram-id сотрудника (число, или 0 — отмена): ")
            if raw.isdigit() and int(raw) > 0:
                st.setdefault("allowed_user_ids", [])
                if int(raw) not in st["allowed_user_ids"]:
                    st["allowed_user_ids"].append(int(raw))
                save(st)
            elif raw not in ("0", ""):
                say("  Нужно число. Свой id сотрудник может узнать, написав боту @userinfobot.")
            continue
        say(f"\nОткройте в Telegram личный чат с ботом @{st.get('bot_username')} и отправьте ему  /start")
        say("(не в группу, а лично боту). Жду до 90 секунд, остановить: Ctrl+C.")
        people: dict[int, str] = {}

        def found(u: dict) -> None:
            m = u.get("message") or {}
            if (m.get("chat") or {}).get("type") == "private" and not (m.get("from") or {}).get("is_bot"):
                f = m["from"]
                people[int(f["id"])] = f.get("first_name") or f.get("username") or str(f["id"])

        try:
            _collect(st["bot_token"], 90, found, lambda: bool(people))
        except TgFail as e:
            say("\n\n" + tg_message(e))
            continue
        except KeyboardInterrupt:
            say("\nОжидание остановлено.")
            continue
        say()
        if not people:
            say("Сообщение от вас не пришло. Убедитесь, что пишете именно боту лично, и повторите.")
            continue
        pid, pname = list(people.items())[-1]
        say(f"Вижу: {pname} (Telegram-id {pid}).")
        if choose([("1", "Да, это я, добавить"), ("2", "Нет, не добавлять")]) == "1":
            st.setdefault("allowed_user_ids", [])
            if pid not in st["allowed_user_ids"]:
                st["allowed_user_ids"].append(pid)
            st.setdefault("allowed_names", {})[str(pid)] = pname
            save(st)


# ---------------------------------------------------------------- шаг 6: вход в Max

class SmsProvider:
    async def get_code(self, phone: str) -> str:
        say(f"\nMax отправил SMS-код на {phone}. Обычно он приходит за 10-60 секунд.")
        code = await asyncio.to_thread(input, "Введите код из SMS (или 0, чтобы отменить): ")
        code = code.strip()
        if code in ("", "0"):
            raise LoginCancelled()
        return code


class PwProvider:
    async def get_password(self, hint: str | None = None) -> str:
        if hint:
            say(f"Подсказка к паролю: {hint}")
        pw = await asyncio.to_thread(
            getpass.getpass, "Пароль двухфакторной защиты Max (при вводе символы не видны; пусто = отмена): "
        )
        if not pw.strip():
            raise LoginCancelled()
        return pw.strip()


def normalize_phone(raw: str) -> str | None:
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 11 and digits[0] == "8":
        digits = "7" + digits[1:]
    elif len(digits) == 10 and digits[0] == "9":
        digits = "7" + digits  # российский номер без кода страны
    if not 10 <= len(digits) <= 15:
        return None
    return "+" + digits


async def _login(phone: str) -> str:
    import core

    core.patch_pymax()
    from pymax import Client, ExtraConfig

    client = Client(
        phone=phone,
        work_dir=str(DATA),
        session_name="max_session.db",
        extra_config=ExtraConfig(log_level="CRITICAL", password_max_attempts=3),
        sms_code_provider=SmsProvider(),
        password_provider=PwProvider(),
    )
    try:
        await client.connect()
        name = ""
        try:
            n = client.me.contact.names[0]
            name = n.name or " ".join(x for x in (n.first_name, n.last_name) if x)
        except Exception:  # noqa: BLE001
            pass
        return name
    finally:
        await client.close()


def _drop_session() -> None:
    for f in DATA.glob("max_session.db*"):
        try:
            f.unlink()
        except OSError:
            pass


def step_max(st: dict) -> str:
    title("ШАГ 6. Вход в Max")
    if _missing_packages():
        say("Не хватает нужных пакетов. Вернитесь к шагу 1 и установите их.")
        return "fail"
    say("Что должно быть готово ДО входа:")
    say("  - На этом номере уже есть аккаунт Max. Если нет, зарегистрируйтесь в приложении Max на телефоне.")
    say("    (Программа аккаунты не создаёт.)")
    say("  - В приложении Max включена двухфакторная защита (пароль при входе). Без неё Max вход не разрешит.")
    say("    Раздел ищите в настройках приложения, в безопасности или конфиденциальности.")
    say("  - Телефон с этим номером рядом: на него придёт SMS-код.")
    say("Пароль и код никуда не сохраняются: код нужен один раз, пароль нужен только при входе.\n")
    if st.get("phone") and session_exists():
        say(f"Вход уже выполнен для номера {st['phone']}.")
        ch = choose([
            ("1", "Проверить, что вход ещё действует"),
            ("2", "Войти под другим номером (текущий вход будет удалён с этого компьютера)"),
            ("0", "В меню"),
        ])
        if ch == "0":
            return "menu"
        if ch == "2":
            _drop_session()
            st.pop("phone", None)
            save(st)
        else:
            phone = st["phone"]
    if not st.get("phone"):
        while True:
            raw = ask("Ваш номер телефона в Max (например +7 900 123-45-67, или 0 — вернуться): ")
            if raw in ("0", ""):
                return "fail"
            phone = normalize_phone(raw)
            if not phone:
                say("  Это не похоже на номер. Введите с кодом страны, например +79001234567.")
                continue
            say(f"  Номер: {phone}")
            if choose([("1", "Верно"), ("2", "Ввести заново")]) == "1":
                break
    else:
        phone = st["phone"]
    say("\nВхожу в Max...")
    try:
        name = asyncio.run(_login(phone))
    except KeyboardInterrupt:
        say("\nВход остановлен вами.")
        return "fail"
    except Exception as e:  # noqa: BLE001
        say("\nНе получилось войти.\n  " + explain(e))
        return "fail"
    st["phone"] = phone
    save(st)
    say(f"\nГотово: вход в Max выполнен{(' как ' + name) if name else ''}.")
    say("Проверьте телефон: приложение Max должно по-прежнему быть в вашем аккаунте.")
    return "ok"


# ---------------------------------------------------------------- шаг 7: запуск

def _missing_steps(st: dict) -> list[str]:
    miss = []
    if not st.get("risk_accepted"):
        miss.append("шаг 2 (предупреждение)")
    if not st.get("bot_token"):
        miss.append("шаг 3 (бот)")
    if not st.get("group_id"):
        miss.append("шаг 4 (группа)")
    if not st.get("allowed_user_ids"):
        miss.append("шаг 5 (кто отвечает)")
    if not (st.get("phone") and session_exists()):
        miss.append("шаг 6 (вход в Max)")
    return miss


def step_run(st: dict) -> str:
    title("ШАГ 7. Запуск моста")
    miss = _missing_steps(st)
    if miss or _missing_packages():
        say("Пока нельзя запускать. Не выполнено: " + ", ".join(miss + (["шаг 1 (пакеты)"] if _missing_packages() else [])) + ".")
        return "fail"
    say("Запускаю. Как это работает:")
    say("  - Окно нужно держать открытым. Когда окно закрыто, мост не работает.")
    say("  - Клиент написал вам в Max: в группе появилась тема с его именем. Отвечайте прямо в теме.")
    say("  - Сообщение в теме, которое начинается с #, клиенту не отправляется (внутренняя заметка).")
    say("  - Остановить: Ctrl+C.")
    say(f"  - Подробный журнал: {DATA / 'bridge.log'}\n")
    import core

    core.setup_logging()
    try:
        asyncio.run(core.run_bridge(st, SmsProvider(), PwProvider()))
        say("\nСоединение с Max закрылось. Если это не вы, запустите мост снова.")
        return "fail"
    except KeyboardInterrupt:
        say("\nМост остановлен вами.")
        return "ok"
    except Exception as e:  # noqa: BLE001
        say("\nМост остановился.\n  " + explain(e))
        return "fail"


# ---------------------------------------------------------------- меню и навигация

STEPS = [
    ("Проверка компьютера", step_check, lambda st: st.get("checked")),
    ("Предупреждение о рисках", step_risk, lambda st: st.get("risk_accepted")),
    ("Telegram-бот", step_bot, lambda st: st.get("bot_token")),
    ("Группа Telegram", step_group, lambda st: st.get("group_id")),
    ("Кто отвечает клиентам", step_allowed, lambda st: st.get("allowed_user_ids")),
    ("Вход в Max", step_max, lambda st: st.get("phone") and session_exists()),
    ("Запуск моста", step_run, lambda st: False),
]


def show_menu(st: dict) -> None:
    title("МОСТ MAX -> TELEGRAM: мастер настройки")
    for i, (name, _, done) in enumerate(STEPS, 1):
        mark = "готово" if done(st) else "      "
        say(f"  {i}. [{mark}] {name}")
    say()
    say("  Enter - продолжить с первого невыполненного шага")
    say("  1-7   - перейти к нужному шагу")
    say("  8     - показать сохранённые настройки")
    say("  9     - сбросить всё (настройки и вход в Max)")
    say("  L     - показать последние строки журнала (чтобы показать их, если что-то не работает)")
    say("  0     - выход")


def show_settings(st: dict) -> None:
    title("Сохранённые настройки (секреты скрыты)")
    tok = st.get("bot_token")
    say(f"  Бот: @{st.get('bot_username', '-')}" + (f"  (токен {tok[:4]}...{tok[-4:]})" if tok else ""))
    say(f"  Группа: {st.get('group_title', '-')}")
    say(f"  Кому разрешено отвечать: {len(st.get('allowed_user_ids', []))} чел.")
    say(f"  Номер Max: {st.get('phone', '-')}" + ("  (вход выполнен)" if session_exists() else ""))
    say(f"  Папка с данными: {DATA}")


def show_log() -> None:
    title("Последние строки журнала")
    f = DATA / "bridge.log"
    if not f.exists():
        say("Журнала пока нет: мост ещё не запускался.")
        return
    say(f"Файл: {f}")
    say("В журнале нет текстов сообщений и паролей. Эти строки можно показывать тому, кто помогает с настройкой.\n")
    for ln in f.read_text(encoding="utf-8", errors="replace").splitlines()[-30:]:
        say(ln[:200])


def reset_all() -> None:
    title("Сброс")
    say("Будут удалены: токен бота, выбранная группа, список разрешённых, вход в Max и связи тем.")
    say("В приложении Max останется сессия этого компьютера: её можно завершить в списке устройств.")
    if ask("Для подтверждения введите слово «да»: ").lower() != "да":
        say("Отменено.")
        return
    for f in DATA.glob("*"):
        if f.name in ("bridge.log",):
            continue
        try:
            f.unlink()
        except OSError:
            pass
    say("Готово: всё удалено.")


def run_flow(st: dict, idx: int) -> None:
    while 0 <= idx < len(STEPS):
        name, func, _ = STEPS[idx]
        try:
            result = func(st)
        except KeyboardInterrupt:
            say("\nПрервано.")
            result = "fail"
        if result == "menu":
            return
        say()
        if result == "ok":
            last = idx == len(STEPS) - 1
            opts = [("1", "Далее" if not last else "В меню"), ("2", "Назад"), ("3", "Повторить этот шаг"), ("0", "В меню")]
        else:
            opts = [("1", "Повторить этот шаг"), ("2", "Назад"), ("0", "В меню")]
        ch = choose(opts)
        if ch == "0":
            return
        if result == "ok":
            if ch == "1":
                idx += 1
            elif ch == "2":
                idx -= 1
        else:
            if ch == "2":
                idx -= 1
    return


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, OSError):
            pass
    st = load()
    if "--run" in sys.argv:
        run_flow(st, len(STEPS) - 1)
        return
    while True:
        show_menu(st)
        ans = ask("Ваш выбор: ")
        st = load()
        if ans == "0":
            say("До свидания.")
            return
        if ans == "":
            idx = next((i for i, (_, _, done) in enumerate(STEPS[:-1]) if not done(st)), len(STEPS) - 1)
            run_flow(st, idx)
        elif ans in {str(i) for i in range(1, len(STEPS) + 1)}:
            run_flow(st, int(ans) - 1)
        elif ans == "8":
            show_settings(st)
        elif ans == "9":
            reset_all()
        elif ans.lower() in ("l", "д"):
            show_log()
        else:
            say("Такого пункта нет.")
        st = load()


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, InputClosed):
        say("\nДо свидания.")
