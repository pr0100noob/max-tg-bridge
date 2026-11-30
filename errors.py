"""Перевод технических ошибок в понятные сообщения для человека.

Каждое сообщение отвечает на два вопроса: что случилось и что сделать.
Модуль не зависит от aiohttp и pymax: типы ошибок определяются по имени и полям.
"""
from __future__ import annotations

import asyncio


def _has(text: str, *parts: str) -> bool:
    low = text.lower()
    return any(p.lower() in low for p in parts)


def explain_max(code: str | None, message: str = "", title: str = "") -> str:
    """Ошибка, которую вернул сервер Max."""
    code = code or ""
    text = f"{message} {title}"
    if "no2fa" in code:
        return (
            "Max не пускает вход без двухфакторной защиты.\n"
            "  Что сделать: откройте приложение Max на телефоне, включите в настройках двухфакторную защиту "
            "(пароль при входе) и затем повторите вход."
        )
    if "password2fa.wrong" in code or _has(text, "password wrong", "Неверный пароль"):
        return "Неверный пароль двухфакторной защиты Max.\n  Что сделать: введите пароль внимательно ещё раз."
    if _has(code, "login.token", "token.invalid", "session.closed", "auth.token") or _has(text, "token"):
        return (
            "Сохранённый вход в Max больше недействителен (возможно, сессию закрыли в приложении).\n"
            "  Что сделать: пройдите шаг «Вход в Max» заново."
        )
    if _has(code, "phone", "sms", "code") and _has(text, "code", "код", "неверн"):
        return "Max не принял код из SMS.\n  Что сделать: введите последний присланный код. Старые коды не подходят."
    if "invalid media duration" in text.lower():
        return (
            "Max не принял вложение: неподходящая длительность голосового или видео.\n"
            "  Что сделать: отправьте вложение ещё раз или пришлите его файлом."
        )
    if "attachment.not.ready" in code:
        return "Max ещё обрабатывает вложение.\n  Что сделать: подождите несколько секунд и отправьте ещё раз."
    if _has(code, "too.many", "rate", "limit", "flood") or _has(text, "too many", "слишком много"):
        return "Max просит не торопиться: слишком много запросов.\n  Что сделать: подождите несколько минут и повторите."
    if _has(code, "proto.payload", "validation") or _has(text, "Ошибка валидации"):
        return (
            "Max не принял данные (ошибка проверки).\n"
            "  Что сделать: повторите действие. Если повторяется, пришлите администратору код: "
            f"{code or 'нет кода'}."
        )
    shown = (title or message or "без описания").strip()
    return (
        f"Max вернул ошибку: «{shown}».\n"
        f"  Что сделать: повторите действие. Если повторяется, передайте администратору код ошибки: {code or 'нет кода'}."
    )


def explain_telegram(code: int, desc: str) -> str:
    """Ошибка Bot API Telegram."""
    d = desc or ""
    if code == 401 or _has(d, "unauthorized"):
        return (
            "Telegram не принял токен бота (он неверный или бот удалён).\n"
            "  Что сделать: у @BotFather выберите /mybots, ваш бот, «API Token» и вставьте токен заново на шаге «Telegram-бот»."
        )
    if code == 409 or _has(d, "terminated by other getupdates", "conflict"):
        return (
            "Этот бот сейчас используется другой копией программы.\n"
            "  Что сделать: закройте другое окно с мостом (или другой компьютер с тем же ботом) и запустите снова."
        )
    if _has(d, "chat not found", "group chat was upgraded"):
        return (
            "Бот не видит группу (её номер мог измениться после включения тем).\n"
            "  Что сделать: пройдите шаг «Группа Telegram» заново."
        )
    if _has(d, "not a forum", "forum", "topic_not_modified", "method is available only for supergroups"):
        return (
            "В группе не включены темы.\n"
            "  Что сделать: откройте группу, «Управление группой», включите переключатель «Темы». Потом повторите шаг «Группа Telegram»."
        )
    if _has(d, "not enough rights", "chat_admin_required", "need administrator", "rights"):
        return (
            "У бота не хватает прав в группе.\n"
            "  Что сделать: сделайте бота администратором и включите ему право «Управление темами»."
        )
    if _has(d, "bot was kicked", "bot is not a member", "kicked", "forbidden"):
        return "Бот удалён из группы или ему запретили писать.\n  Что сделать: добавьте бота в группу администратором."
    if _has(d, "thread not found", "message thread not found"):
        return "Тема в Telegram была удалена. Программа создаст новую при следующем сообщении клиента."
    if _has(d, "file is too big", "слишком большой"):
        return (
            "Файл слишком большой для передачи (бот Telegram скачивает файлы до 20 МБ и отправляет до 50 МБ).\n"
            "  Что сделать: отправьте файл меньшего размера или ссылкой."
        )
    if _has(d, "too many requests") or code == 429:
        return "Telegram просит подождать. Программа повторит попытку сама."
    if code == 0 and _has(d, "нет связи"):
        return "Нет связи с Telegram.\n  Что сделать: проверьте интернет, VPN или прокси."
    if code == 0 and d:
        return f"Не удалось получить файл из Telegram: {d}."
    return (
        f"Telegram вернул ошибку: «{d or 'без описания'}» (код {code}).\n"
        "  Что сделать: повторите действие. Если повторяется, передайте администратору этот текст."
    )


def explain(exc: BaseException) -> str:
    """Главная функция: любая ошибка -> понятный текст."""
    name = type(exc).__name__
    if name == "ApiError":
        return explain_max(
            getattr(exc, "error", None),
            getattr(exc, "localized_message", None) or getattr(exc, "message", None) or "",
            getattr(exc, "title", None) or "",
        )
    if name == "TgError":
        return explain_telegram(int(getattr(exc, "code", 0)), str(getattr(exc, "desc", "")))
    if name == "PasswordAttemptsExceededError":
        return (
            "Слишком много неверных паролей двухфакторной защиты.\n"
            "  Что сделать: подождите и повторите. Если пароль забыт, восстановите его в приложении Max."
        )
    if name == "LoginCancelled":
        return "Вход отменён."
    if name == "RuntimeError" and "RegistrationConfig" in str(exc):
        return (
            "На этом номере нет аккаунта Max (Max предлагает регистрацию, а программа её не делает).\n"
            "  Что сделать: сначала зарегистрируйтесь в приложении Max на телефоне с этим номером, "
            "включите там двухфакторную защиту, потом повторите вход."
        )
    if name == "TooBig":
        return "Файл слишком большой для передачи (больше 50 МБ)."
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "Долго нет ответа от сервера.\n  Что сделать: проверьте интернет, VPN или прокси и повторите."
    if isinstance(exc, (ConnectionError, OSError, EOFError)) or name in (
        "ClientConnectorError", "ServerDisconnectedError", "ClientOSError", "ClientError", "URLError",
    ):
        return (
            "Нет связи с сервером (Max или Telegram).\n"
            "  Что сделать: проверьте интернет, VPN или прокси. Если связь есть, повторите через минуту."
        )
    if isinstance(exc, KeyboardInterrupt):
        return "Остановлено вами."
    if isinstance(exc, ValueError):
        return f"Неверное значение: {exc}."
    return (
        f"Непредвиденная ошибка ({name}).\n"
        "  Что сделать: повторите действие. Если повторяется, передайте администратору файл data/bridge.log."
    )
