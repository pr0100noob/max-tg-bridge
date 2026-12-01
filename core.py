"""Ядро моста Max -> Telegram (группа с темами) и обратно.

Запускается мастером (wizard.py), настройки берутся из data/settings.json.

Правила:
  * В Telegram уходят только личные диалоги Max, не группы и не каналы.
  * Ответ клиенту уходит только от пользователей из списка разрешённых.
  * Сообщение, начинающееся с «#», остаётся внутри Telegram (внутренняя пометка).
  * Текст сообщений и токены в журнал не пишутся.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from pathlib import Path

import aiohttp

import diagnose
from errors import explain

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
log = logging.getLogger("bridge")


def first_line(exc: BaseException) -> str:
    return explain(exc).splitlines()[0]

ANON_ADMIN_ID = 1087968824  # «анонимный администратор» группы
TG_LIMIT = 4000
TG_UP_LIMIT = 50 * 1024 * 1024  # бот может отправить в Telegram до 50 МБ
TG_DOWN_LIMIT = 20 * 1024 * 1024  # бот может скачать из Telegram до 20 МБ


class TooBig(Exception):
    pass


class Media:
    def __init__(self, kind: str, name: str, data: bytes, duration_ms: int | None = None) -> None:
        self.kind = kind  # photo | file | video | voice
        self.name = name
        self.data = data
        self.duration_ms = duration_ms


async def fetch_bytes(session: aiohttp.ClientSession, url: str, limit: int) -> tuple[bytes, str]:
    """Скачивает файл в память с ограничением размера. Адрес в журнал не пишется."""
    if not url.startswith("https://"):
        raise ValueError("небезопасный адрес вложения")
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=180)) as r:
        r.raise_for_status()
        if r.content_length and r.content_length > limit:
            raise TooBig()
        buf = bytearray()
        async for chunk in r.content.iter_chunked(65536):
            buf += chunk
            if len(buf) > limit:
                raise TooBig()
        return bytes(buf), r.headers.get("Content-Type", "")


def _ext_from_type(ctype: str, default: str) -> str:
    c = (ctype or "").split(";")[0].strip().lower()
    return {
        "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif",
        "audio/ogg": ".ogg", "audio/opus": ".ogg", "audio/mpeg": ".mp3", "audio/mp4": ".m4a",
        "audio/aac": ".aac", "video/mp4": ".mp4",
    }.get(c, default)


class TgError(Exception):
    def __init__(self, code: int, desc: str) -> None:
        super().__init__(f"{code}: {desc}")
        self.code = code
        self.desc = desc


class Store:
    def __init__(self, path: Path) -> None:
        self.db = sqlite3.connect(str(path))
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS topics(
                max_chat_id INTEGER PRIMARY KEY, thread_id INTEGER NOT NULL, title TEXT);
            CREATE TABLE IF NOT EXISTS forwarded(max_msg_id INTEGER PRIMARY KEY, ts INTEGER);
            CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS msgmap(
                tg_msg_id INTEGER PRIMARY KEY, max_chat_id INTEGER NOT NULL, max_msg_id INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS msgmap_max ON msgmap(max_chat_id, max_msg_id);
            """
        )
        self.db.commit()

    # связь «сообщение в Telegram <-> сообщение в Max», нужна для реакций
    def map_msg(self, tg_msg_id: int, max_chat_id: int, max_msg_id: int) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO msgmap(tg_msg_id, max_chat_id, max_msg_id) VALUES (?,?,?)",
            (tg_msg_id, max_chat_id, max_msg_id),
        )
        self.db.commit()

    def max_by_tg(self, tg_msg_id: int) -> tuple[int, int] | None:
        r = self.db.execute(
            "SELECT max_chat_id, max_msg_id FROM msgmap WHERE tg_msg_id=?", (tg_msg_id,)
        ).fetchone()
        return (r[0], r[1]) if r else None

    def tg_by_max(self, max_chat_id: int, max_msg_id: int) -> int | None:
        r = self.db.execute(
            "SELECT tg_msg_id FROM msgmap WHERE max_chat_id=? AND max_msg_id=? LIMIT 1",
            (max_chat_id, max_msg_id),
        ).fetchone()
        return r[0] if r else None

    def topic_by_chat(self, chat_id: int) -> int | None:
        r = self.db.execute("SELECT thread_id FROM topics WHERE max_chat_id=?", (chat_id,)).fetchone()
        return r[0] if r else None

    def chat_by_thread(self, thread_id: int) -> int | None:
        r = self.db.execute("SELECT max_chat_id FROM topics WHERE thread_id=?", (thread_id,)).fetchone()
        return r[0] if r else None

    def delete_topic(self, thread_id: int) -> None:
        self.db.execute("DELETE FROM topics WHERE thread_id=?", (thread_id,))
        self.db.commit()

    def set_topic(self, chat_id: int, thread_id: int, title: str) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO topics(max_chat_id, thread_id, title) VALUES (?,?,?)",
            (chat_id, thread_id, title),
        )
        self.db.commit()

    def was_forwarded(self, msg_id: int) -> bool:
        return self.db.execute("SELECT 1 FROM forwarded WHERE max_msg_id=?", (msg_id,)).fetchone() is not None

    def mark_forwarded(self, msg_id: int) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO forwarded(max_msg_id, ts) VALUES (?,?)", (msg_id, int(time.time()))
        )
        self.db.commit()

    def get_offset(self) -> int | None:
        r = self.db.execute("SELECT v FROM kv WHERE k='tg_offset'").fetchone()
        return int(r[0]) if r else None

    def set_offset(self, value: int) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('tg_offset', ?)", (str(value),))
        self.db.commit()


class Tg:
    def __init__(self, token: str, session: aiohttp.ClientSession) -> None:
        self._url = f"https://api.telegram.org/bot{token}/"
        self._file_url = f"https://api.telegram.org/file/bot{token}/"
        self._s = session

    async def upload(self, method: str, field: str, filename: str, data: bytes, **params):
        for attempt in range(3):
            form = aiohttp.FormData()
            for k, v in params.items():
                if v is not None:
                    form.add_field(k, str(v))
            form.add_field(field, data, filename=filename)
            try:
                async with self._s.post(
                    self._url + method, data=form, timeout=aiohttp.ClientTimeout(total=300)
                ) as r:
                    res = await r.json()
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                log.warning("Telegram: сеть при загрузке файла (%s), повтор", type(e).__name__)
                await asyncio.sleep(2 * (attempt + 1))
                continue
            if res.get("ok"):
                return res["result"]
            if res.get("error_code") == 429:
                await asyncio.sleep(res.get("parameters", {}).get("retry_after", 3) + 1)
                continue
            raise TgError(res.get("error_code", 0), res.get("description", ""))
        raise TgError(0, "нет связи с Telegram")

    async def download(self, file_id: str, limit: int) -> bytes:
        info = await self.call("getFile", file_id=file_id)
        try:
            data, _ = await fetch_bytes(self._s, self._file_url + info["file_path"], limit)
        except TooBig:
            raise TgError(0, "файл слишком большой") from None
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            # в тексте ошибки aiohttp может быть адрес с токеном, поэтому его не передаём дальше
            raise TgError(0, f"не удалось скачать файл ({type(e).__name__})") from None
        return data

    async def call(self, method: str, **params):
        for attempt in range(5):
            try:
                async with self._s.post(
                    self._url + method, json=params, timeout=aiohttp.ClientTimeout(total=70)
                ) as r:
                    data = await r.json()
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                # в сообщение ошибки может попасть адрес с токеном, поэтому пишем только тип
                log.warning("Telegram: сеть (%s), повтор", type(e).__name__)
                await asyncio.sleep(2 * (attempt + 1))
                continue
            if data.get("ok"):
                return data["result"]
            if data.get("error_code") == 429:
                await asyncio.sleep(data.get("parameters", {}).get("retry_after", 3) + 1)
                continue
            raise TgError(data.get("error_code", 0), data.get("description", ""))
        raise TgError(0, "нет связи с Telegram")


class MaxSender:
    """Отправка в Max через PyMax."""

    def __init__(self, client) -> None:
        self.client = client

    async def react(self, chat_id: int, msg_id: int, emoji: str) -> None:
        await self.client.add_reaction(chat_id=chat_id, message_id=msg_id, reaction=emoji)

    async def unreact(self, chat_id: int, msg_id: int) -> None:
        await self.client.remove_reaction(chat_id=chat_id, message_id=msg_id)

    async def find_dialogs_by_name(self, name: str) -> list[int]:
        """Id личных диалогов Max, где имя собеседника совпадает с name (без учёта регистра)."""
        client = self.client
        me_id = client.me.contact.id if getattr(client, "me", None) else None
        chats = list(client.chats or [])
        try:
            known = {c.id for c in chats}
            for c in await client.fetch_chats():
                if c.id not in known:
                    chats.append(c)
        except Exception:  # noqa: BLE001  список из входа уже есть, остальное «по возможности»
            pass
        partners: dict[int, int] = {}
        for c in chats:
            if str(getattr(c.type, "value", c.type)) != "DIALOG":
                continue
            others = [u for u in (c.participants or {}) if u != me_id]
            if len(others) == 1:
                partners[c.id] = others[0]
            elif me_id is not None:
                partners[c.id] = c.id ^ me_id  # id личного чата = id одного ^ id другого
        if not partners:
            return []
        users = await client.get_users(sorted(set(partners.values())))
        names = {u.id: name_of_user(u) for u in users if u}
        want = name.casefold().strip()
        return [cid for cid, uid in partners.items() if (names.get(uid) or "").casefold().strip() == want]

    async def send(self, chat_id: int, text: str | None, media: Media | None = None) -> int | None:
        attachments = None
        if media is not None:
            from pymax import File, Photo, Video, Voice  # импорт здесь: режим --tg-only не требует библиотеки

            if media.kind == "photo":
                att = Photo(raw=media.data, name=media.name)
            elif media.kind == "video":
                att = Video(raw=media.data, name=media.name)
            elif media.kind == "voice":
                att = Voice(raw=media.data, name=media.name, duration=media.duration_ms)
            else:
                att = File(raw=media.data, name=media.name)
            attachments = [att]
        sent = await self.client.send_message(chat_id=chat_id, text=text or None, attachments=attachments)
        return getattr(sent, "id", None)


class Bridge:
    def __init__(self, cfg: dict, tg: Tg, store: Store, max_sender) -> None:
        self.group = int(cfg["group_id"])
        self.allowed = {int(x) for x in cfg["allowed_user_ids"]}
        self.tg = tg
        self.http = tg._s  # общая сессия для скачивания вложений
        self.store = store
        self.max = max_sender
        self._locks: dict[int, asyncio.Lock] = {}
        self._last_anon_warn = 0.0

    # ---- Max -> Telegram ----
    async def forward_incoming(
        self,
        chat_id: int,
        msg_id: int,
        name: str,
        text: str,
        media: list[Media] | None = None,
        notes: list[str] | None = None,
    ) -> None:
        media = media or []
        notes = notes or []
        lock = self._locks.setdefault(chat_id, asyncio.Lock())
        async with lock:
            if self.store.was_forwarded(msg_id):
                return
            thread = self.store.topic_by_chat(chat_id)
            if thread is None:
                thread = await self._create_topic(chat_id, name)

            async def run(op):
                nonlocal thread
                try:
                    res = await op(thread)
                except TgError as e:
                    if "thread not found" in e.desc.lower():
                        thread = await self._create_topic(chat_id, name)
                        res = await op(thread)
                    else:
                        raise
                if isinstance(res, dict) and res.get("message_id"):
                    self.store.map_msg(int(res["message_id"]), chat_id, msg_id)  # для реакций
                return res

            caption_used = False
            for i, md in enumerate(media):
                cap = None
                if i == 0 and text and len(text) <= 1000 and md.kind != "sticker":
                    cap = text
                    caption_used = True
                await run(lambda th, md=md, cap=cap: self._send_media(th, md, cap))

            rest = []
            if text and not caption_used:
                rest.append(text)
            rest.extend(notes)
            if rest:
                for chunk in _chunks("\n".join(rest)):
                    await run(
                        lambda th, chunk=chunk: self.tg.call(
                            "sendMessage", chat_id=self.group, message_thread_id=th, text=chunk
                        )
                    )
            self.store.mark_forwarded(msg_id)
            log.info(
                "Сообщение клиента из Max передано в Telegram (вложений: %s%s)",
                len(media), f", {','.join(md.kind for md in media)}" if media else "",
            )

    async def _send_media(self, thread: int, md: Media, caption: str | None):
        method, field = {
            "photo": ("sendPhoto", "photo"),
            "video": ("sendVideo", "video"),
            "voice": ("sendVoice", "voice"),
            "sticker": ("sendSticker", "sticker"),
            "animation": ("sendAnimation", "animation"),
        }.get(md.kind, ("sendDocument", "document"))
        try:
            return await self.tg.upload(
                method, field, md.name, md.data,
                chat_id=self.group, message_thread_id=thread, caption=caption,
            )
        except TgError as e:
            # если Telegram не принял как фото/видео/голосовое/стикер, отправляем обычным файлом
            if method != "sendDocument" and "thread not found" not in e.desc.lower():
                return await self.tg.upload(
                    "sendDocument", "document", md.name, md.data,
                    chat_id=self.group, message_thread_id=thread, caption=caption,
                )
            raise

    async def forward_reaction(self, chat_id: int, msg_id: int, emojis: list[str]) -> None:
        """Реакция клиента в Max -> короткое сообщение в теме (ответом на то сообщение, если оно известно)."""
        thread = self.store.topic_by_chat(chat_id)
        if thread is None:
            return
        params = {
            "chat_id": self.group,
            "message_thread_id": thread,
            "text": "Клиент отреагировал: " + " ".join(emojis),
        }
        tg_id = self.store.tg_by_max(chat_id, msg_id)
        try:
            if tg_id:
                await self.tg.call("sendMessage", reply_to_message_id=tg_id, **params)
            else:
                await self.tg.call("sendMessage", **params)
        except TgError:
            if tg_id:  # возможно, исходное сообщение удалено; отправляем без привязки
                await self.tg.call("sendMessage", **params)
            else:
                raise
        log.info("Реакция клиента из Max передана в Telegram")

    async def _handle_tg_reaction(self, r: dict) -> None:
        """Реакция разрешённого пользователя в Telegram -> реакция в Max."""
        if r.get("chat", {}).get("id") != self.group:
            return
        user = r.get("user") or {}
        if user.get("is_bot") or user.get("id") not in self.allowed:
            return
        mapped = self.store.max_by_tg(int(r["message_id"]))
        if mapped is None:
            return
        chat_id, max_msg = mapped
        new = [x.get("emoji") for x in r.get("new_reaction", []) if x.get("type") == "emoji"]
        old = [x.get("emoji") for x in r.get("old_reaction", []) if x.get("type") == "emoji"]
        added = [e for e in new if e not in old]
        try:
            if added:
                await self.max.react(chat_id, max_msg, added[-1])
            elif not new:
                await self.max.unreact(chat_id, max_msg)
            else:
                return  # убрана одна из нескольких реакций, ничего не делаем
        except Exception as e:  # noqa: BLE001
            log.error("Реакция не передана в Max: %s", first_line(e))
            thread = self.store.topic_by_chat(chat_id)
            if thread:
                try:
                    await self.tg.call(
                        "sendMessage", chat_id=self.group, message_thread_id=thread,
                        reply_to_message_id=int(r["message_id"]),
                        text="Реакция не передана в Max. " + explain(e),
                    )
                except TgError:
                    pass
            return
        log.info("Ваша реакция передана клиенту в Max")

    async def _create_topic(self, chat_id: int, name: str) -> int:
        title = (name or f"Max {chat_id}")[:120]
        r = await self.tg.call("createForumTopic", chat_id=self.group, name=title)
        thread = int(r["message_thread_id"])
        self.store.set_topic(chat_id, thread, title)
        await self.tg.call(
            "sendMessage",
            chat_id=self.group,
            message_thread_id=thread,
            text=(
                f"Новый диалог из Max: {title}\n"
                "Ваш ответ в этой теме уходит клиенту в Max. "
                "Сообщение, начинающееся с #, клиенту не отправляется."
            ),
        )
        log.info("Новый диалог из Max: в группе создана тема (номер %s)", thread)
        return thread

    # ---- Telegram -> Max ----
    async def handle_update(self, upd: dict) -> None:
        if upd.get("message_reaction"):
            await self._handle_tg_reaction(upd["message_reaction"])
            return
        m = upd.get("message")
        if not m:
            return
        if m.get("chat", {}).get("id") != self.group:
            log.debug("Telegram: сообщение не из вашей группы (чат %s), пропущено", m.get("chat", {}).get("id"))
            return
        thread = m.get("message_thread_id")
        log.debug("Telegram: сообщение в группе (тема %s, автор %s)", thread, (m.get("from") or {}).get("id"))
        if not thread:
            log.debug("  пропущено: сообщение в «Общей» теме, не в теме клиента")
            return  # «Общая» тема, не диалог клиента
        max_chat = self.store.chat_by_thread(thread)  # None: тема мосту незнакома, попробуем восстановить связь ниже
        frm = m.get("from") or {}
        if m.get("sender_chat") or frm.get("id") == ANON_ADMIN_ID:
            await self._warn_anon(thread)
            return
        if frm.get("is_bot") or frm.get("id") not in self.allowed:
            log.info("Сообщение в теме проигнорировано: автор не в списке разрешённых (Telegram-id %s). Добавить: меню мастера, шаг «Кто отвечает».", frm.get("id"))
            return
        text = m.get("text")
        media_info = None
        if text is None:
            media_info = self._tg_media(m)
            if media_info is None:
                if any(k in m for k in ("sticker", "contact", "location", "poll", "dice")):
                    await self._reply(thread, m, "Этот тип сообщений в Max не пересылается.")
                return
            text = m.get("caption") or ""
            if not text and m.get("sticker"):
                text = m["sticker"].get("emoji") or ""  # к картинке стикера добавляем его смайлик
        if not text and media_info is None:
            return
        if text.strip().lower() == "#отвязать":
            if max_chat is not None:
                self.store.delete_topic(thread)
                log.info("Связь темы с клиентом Max удалена по вашей команде (тема %s)", thread)
                await self._reply(thread, m, "Связь этой темы с клиентом в Max удалена. Сообщения отсюда больше не уходят клиенту. "
                                             "Новое сообщение клиента создаст новую тему.")
            return
        if text.startswith("#"):
            return
        if max_chat is None:
            max_chat = await self._restore_link(thread, m)
            if max_chat is None:
                return
        media = None
        try:
            if media_info is not None:
                kind, file_id, fname, size, dur = media_info
                if size and size > TG_DOWN_LIMIT:
                    await self._reply(thread, m, "Файл больше 20 МБ, Telegram не отдаёт такие файлы боту. Не отправлено.")
                    return
                data = await self.tg.download(file_id, TG_DOWN_LIMIT)
                media = Media(kind, fname, data, dur)
            sent_id = await self.max.send(max_chat, text, media)
            if sent_id:
                self.store.map_msg(int(m["message_id"]), max_chat, int(sent_id))  # для реакций
        except Exception as e:  # noqa: BLE001
            log.error("Не отправлено клиенту в Max: %s", first_line(e))
            await self._reply(thread, m, "НЕ отправлено в Max. " + explain(e))
            return
        log.info(
            "Ваш ответ отправлен клиенту в Max (вложение: %s)",
            media.kind if media else "нет",
        )
        try:
            await self.tg.call(
                "setMessageReaction",
                chat_id=self.group,
                message_id=m["message_id"],
                reaction=[{"type": "emoji", "emoji": "👍"}],
            )
        except TgError:
            pass

    @staticmethod
    def _tg_media(m: dict):
        """Возвращает (вид, file_id, имя, размер, длительность_мс) или None."""
        if m.get("photo"):
            p = m["photo"][-1]
            return ("photo", p["file_id"], "photo.jpg", p.get("file_size") or 0, None)
        if m.get("document"):
            d = m["document"]
            return ("file", d["file_id"], d.get("file_name") or "file", d.get("file_size") or 0, None)
        if m.get("video"):
            v = m["video"]
            return ("video", v["file_id"], v.get("file_name") or "video.mp4", v.get("file_size") or 0, None)
        if m.get("voice"):
            v = m["voice"]
            # у очень коротких голосовых Telegram даёт длительность 0, а Max такое отклоняет
            return ("voice", v["file_id"], "voice.ogg", v.get("file_size") or 0, max(int(v.get("duration") or 0), 1) * 1000)
        if m.get("audio"):
            a = m["audio"]
            return ("file", a["file_id"], a.get("file_name") or "audio.mp3", a.get("file_size") or 0, None)
        if m.get("animation"):
            a = m["animation"]
            return ("file", a["file_id"], a.get("file_name") or "animation.mp4", a.get("file_size") or 0, None)
        if m.get("video_note"):
            v = m["video_note"]
            return ("video", v["file_id"], "video_note.mp4", v.get("file_size") or 0, None)
        if m.get("sticker"):
            s = m["sticker"]
            # обычный стикер (WEBP) уходит картинкой; анимированный и видеостикер заменяем их превью
            if not s.get("is_animated") and not s.get("is_video"):
                return ("photo", s["file_id"], "sticker.webp", s.get("file_size") or 0, None)
            th = s.get("thumbnail")
            if th:
                return ("photo", th["file_id"], "sticker_preview.webp", th.get("file_size") or 0, None)
        return None

    async def _restore_link(self, thread: int, m: dict) -> int | None:
        """Тема мосту незнакома (например, создана другой копией программы): ищем клиента в Max по названию темы.

        Привязываем только если в Max нашёлся РОВНО ОДИН личный диалог с таким именем. Иначе ничего не отправляем.
        """
        created = (m.get("reply_to_message") or {}).get("forum_topic_created") or {}
        name = (created.get("name") or "").strip()
        log.debug("Тема %s мосту незнакома, название от Telegram: %r", thread, name or None)
        if not name:
            log.info("Тема незнакома мосту, и Telegram не прислал её название: связь восстановить нельзя.")
            await self._reply(thread, m, "Эта тема мне незнакома, и Telegram не сообщил её название, поэтому я не знаю, "
                                         "какому клиенту отвечать. Отправьте сообщение ещё раз, не нажимая «Ответить» на другое сообщение.")
            return None
        try:
            found = await self.max.find_dialogs_by_name(name)
        except Exception as e:  # noqa: BLE001
            log.error("Не удалось сверить название темы с диалогами Max: %s", first_line(e))
            await self._reply(thread, m, "Не удалось найти клиента в Max по названию темы. " + explain(e))
            return None
        if len(found) != 1:
            log.info("Тема %s: найдено клиентов в Max с таким именем: %s, связь не восстановлена.", thread, len(found))
            if not found:
                text = f"Не нашёл в Max клиента с именем «{name}», поэтому не отправил сообщение. Возможно, он сменил имя."
            else:
                text = (f"В Max несколько клиентов с именем «{name}», я не знаю, кому из них отвечать, "
                        "поэтому сообщение не отправлено. Дождитесь нового сообщения нужного клиента: мост создаст для него отдельную тему.")
            await self._reply(thread, m, text)
            return None
        chat_id = found[0]
        other = self.store.topic_by_chat(chat_id)
        if other is not None and other != thread:
            log.info("Тема %s: у этого клиента уже есть другая тема (%s), связь не восстановлена.", thread, other)
            await self._reply(thread, m, f"У клиента «{name}» уже есть другая тема в группе, отвечайте в ней. "
                                         "Здесь сообщение не отправлено.")
            return None
        self.store.set_topic(chat_id, thread, name)
        log.info("Тема %s привязана к клиенту Max по названию.", thread)
        await self._reply(thread, m, f"Эта тема была мне незнакома. Нашёл в Max единственного клиента «{name}» и привязал тему к нему, "
                                     "ваше сообщение отправляю. Если это не тот клиент, напишите в теме #отвязать.")
        return chat_id

    async def _reply(self, thread: int, m: dict, text: str) -> None:
        try:
            await self.tg.call(
                "sendMessage",
                chat_id=self.group,
                message_thread_id=thread,
                reply_to_message_id=m["message_id"],
                text=text,
            )
        except TgError as e:
            log.warning("Не удалось ответить в теме: %s", e.code)

    async def _warn_anon(self, thread: int) -> None:
        if time.time() - self._last_anon_warn < 600:
            return
        self._last_anon_warn = time.time()
        try:
            await self.tg.call(
                "sendMessage",
                chat_id=self.group,
                message_thread_id=thread,
                text="Сообщение от анонимного администратора не отправлено. "
                "Отключите анонимность в настройках администратора группы.",
            )
        except TgError:
            pass


def _chunks(text: str):
    text = text or "(пустое сообщение)"
    for i in range(0, len(text), TG_LIMIT):
        yield text[i : i + TG_LIMIT]


async def tg_loop(bridge: Bridge) -> None:
    offset = bridge.store.get_offset()
    conflicts = 0
    while True:
        params = {"timeout": 25, "allowed_updates": ["message", "message_reaction"]}
        if offset is not None:
            params["offset"] = offset
        try:
            updates = await bridge.tg.call("getUpdates", **params)
            conflicts = 0
        except TgError as e:
            if e.code == 401:
                raise  # токен неверный: ждать бессмысленно, сообщаем человеку
            if e.code == 409:
                conflicts += 1
                if conflicts >= 3:
                    raise  # бот занят другой копией программы
            log.error("Telegram: %s", first_line(e))
            await asyncio.sleep(5)
            continue
        except Exception as e:  # noqa: BLE001
            # любая другая неожиданность (например, ответ-заглушка вместо Telegram при обрыве сети): не падаем, ждём
            log.error("Telegram: %s", first_line(e))
            await asyncio.sleep(5)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            bridge.store.set_offset(offset)  # сначала запоминаем: лучше потерять, чем отправить клиенту дубль
            try:
                await bridge.handle_update(u)
            except Exception as e:  # noqa: BLE001
                log.error("Не удалось обработать сообщение из Telegram: %s", first_line(e))


def name_of_user(u) -> str | None:
    """Имя пользователя Max так, как оно попадает в название темы."""
    if u and u.names:
        n = u.names[0]
        return n.name or " ".join(x for x in (n.first_name, n.last_name) if x) or None
    return None


async def display_name(client, uid: int) -> str | None:
    try:
        return name_of_user(await client.get_user(uid))
    except Exception:  # noqa: BLE001
        pass
    return None


async def collect_media(c, message, http: aiohttp.ClientSession) -> tuple[list[Media], list[str]]:
    """Скачивает вложения сообщения Max. Возвращает (файлы, пометки о том, что не переслано)."""
    media: list[Media] = []
    notes: list[str] = []
    for a in message.attaches or []:
        t = str(getattr(getattr(a, "type", None), "value", getattr(a, "type", ""))).upper()
        extra = ",".join(sorted((getattr(a, "model_extra", None) or {}).keys()))
        log.debug("Вложение Max: тип=%s, класс=%s%s", t, type(a).__name__, f", доп.поля={extra}" if extra else "")
        if t in ("CONTROL", "INLINE_KEYBOARD"):
            continue
        try:
            if t == "PHOTO":
                data, ctype = await fetch_bytes(http, a.base_url, TG_UP_LIMIT)
                ext = _ext_from_type(ctype, ".jpg")
                media.append(Media("animation" if ext == ".gif" else "photo", f"photo_{a.photo_id}{ext}", data))
            elif t == "FILE":
                if a.size and a.size > TG_UP_LIMIT:
                    raise TooBig()
                req = await c.get_file_by_id(message.chat_id, message.id, a.file_id)
                if not req or not req.url:
                    raise RuntimeError("нет ссылки")
                data, _ = await fetch_bytes(http, req.url, TG_UP_LIMIT)
                media.append(Media("file", a.name or f"file_{a.file_id}", data))
            elif t == "VIDEO":
                req = await c.get_video_by_id(message.chat_id, message.id, a.video_id)
                if not req or not req.url:
                    raise RuntimeError("нет ссылки")
                data, _ = await fetch_bytes(http, req.url, TG_UP_LIMIT)
                media.append(Media("video", f"video_{a.video_id}.mp4", data))
            elif t == "AUDIO":
                if not a.url:
                    raise RuntimeError("нет ссылки")
                data, ctype = await fetch_bytes(http, a.url, TG_UP_LIMIT)
                media.append(Media("voice", f"voice_{a.audio_id or 0}{_ext_from_type(ctype, '.ogg')}", data))
            elif t == "STICKER":
                if not a.url:
                    raise RuntimeError("нет ссылки")
                data, ctype = await fetch_bytes(http, a.url, TG_UP_LIMIT)
                media.append(Media("sticker", f"sticker_{a.sticker_id}{_ext_from_type(ctype, '.webp')}", data))
            else:
                notes.append(f"[вложение типа {t} не пересылается]")
        except TooBig:
            notes.append(f"[вложение ({t}) больше 50 МБ, не переслано]")
        except Exception as e:  # noqa: BLE001
            log.error("Не удалось скачать вложение клиента (%s): %s", t, first_line(e))
            notes.append(f"[вложение ({t}): не удалось скачать]")
    return media, notes


_PYMAX_PATCHED = False


def patch_pymax() -> None:
    """Делает «необязательными» поля стикера, которых Max иногда не присылает.

    Без этого библиотека не может разобрать ответ сервера при входе, если последнее сообщение
    в каком-то чате это стикер без поля time (ошибка «validation errors for LoginResponse»),
    и мост не подключается вообще. Вызывать до создания клиента Max. Повторный вызов ничего не делает.
    """
    global _PYMAX_PATCHED
    if _PYMAX_PATCHED:
        return
    _PYMAX_PATCHED = True
    try:
        import importlib
        import pkgutil
        from typing import Optional

        import pymax
        from pydantic import BaseModel
        from pymax.types.domain.attachments.sticker import StickerAttachment

        for name in ("time", "sticker_type", "audio", "width", "height"):
            field = StickerAttachment.model_fields.get(name)
            if field is not None and field.is_required():
                field.default = None
                field.annotation = Optional[field.annotation]
        for mod in pkgutil.walk_packages(pymax.__path__, "pymax."):
            try:
                importlib.import_module(mod.name)
            except Exception:  # noqa: BLE001
                pass
        models: list = []
        seen: set = set()

        def walk(cls) -> None:
            for sub in cls.__subclasses__():
                if sub not in seen:
                    seen.add(sub)
                    models.append(sub)
                    walk(sub)

        walk(BaseModel)
        models = [m for m in models if m.__module__.startswith("pymax")]
        StickerAttachment.model_rebuild(force=True)
        for _ in range(5):  # модели вложены друг в друга (стикер, сообщение, чат, ответ входа): пересобираем с запасом
            for m in models:
                try:
                    m.model_rebuild(force=True)
                except Exception:  # noqa: BLE001
                    pass
    except Exception as e:  # noqa: BLE001
        log.warning("Не удалось применить поправку для стикеров библиотеки Max: %s", first_line(e))


def _is_fatal_max_error(e: BaseException) -> bool:
    """Ошибки, при которых повторять бессмысленно: нужен человек (пароль, вход, регистрация)."""
    name = type(e).__name__
    if name in ("PasswordAttemptsExceededError", "LoginCancelled"):
        return True
    if name == "ApiError" and "no2fa" in (getattr(e, "error", None) or ""):
        return True
    return name == "RuntimeError" and "RegistrationConfig" in str(e)


async def run_max(cfg: dict, bridge: Bridge, phone: str, sms_provider=None, password_provider=None) -> None:
    """Держит соединение с Max: после ЛЮБОГО обрыва (нет интернета, сервер закрыл связь) подключается снова.

    Пауза между попытками растёт: 5, 10, 20 ... до 2 минут. Останавливается только там, где нужен человек.
    """
    started = time.time()  # окно «старше 5 минут» считаем от запуска программы, а не от каждого переподключения
    delay = 5.0
    while True:
        t0 = time.time()
        try:
            await run_max_once(cfg, bridge, phone, sms_provider, password_provider, started)
            log.warning("Соединение с Max закрылось. Подключаюсь снова через %d с.", int(delay))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            if _is_fatal_max_error(e):
                raise
            log.warning("Нет связи с Max: %s Подключаюсь снова через %d с.", first_line(e), int(delay))
        await asyncio.sleep(delay)
        delay = 5.0 if time.time() - t0 > 120 else min(delay * 2, 120.0)  # было долго стабильно: пауза снова короткая


async def run_max_once(cfg: dict, bridge: Bridge, phone: str, sms_provider, password_provider, started: float) -> None:
    patch_pymax()
    from pymax import Client, ExtraConfig, Message

    skip_older = float(cfg.get("ignore_older_than_start_seconds", 300))
    client = Client(
        phone=phone,
        work_dir=str(DATA),
        session_name="max_session.db",
        extra_config=ExtraConfig(log_level="CRITICAL", password_max_attempts=3),
        sms_code_provider=sms_provider,
        password_provider=password_provider,
    )
    bridge.max = MaxSender(client)
    chat_types: dict[int, str] = {}
    reaction_seen: dict[tuple[int, int], str] = {}

    async def is_dialog(c, chat_id: int) -> bool:
        ctype = chat_types.get(chat_id)
        if ctype is None:
            chat = await c.get_chat(chat_id)
            ctype = str(getattr(chat.type, "value", chat.type))
            chat_types[chat_id] = ctype
        return ctype == "DIALOG"

    @client.on_reaction_update()
    async def on_reaction(event, c: Client) -> None:
        try:
            if event.chat_id is None or not await is_dialog(c, event.chat_id):
                return
            mine = event.your_reaction
            others = []
            for cnt in event.counters or []:
                if cnt.count - (1 if cnt.reaction == mine else 0) > 0:
                    others.append(cnt.reaction)
            key = (event.chat_id, event.message_id)
            sig = ",".join(sorted(others))
            if reaction_seen.get(key, "") == sig:
                return
            reaction_seen[key] = sig
            if others:
                await bridge.forward_reaction(event.chat_id, event.message_id, others)
        except Exception as e:  # noqa: BLE001
            log.error("Не удалось передать реакцию клиента: %s", first_line(e))

    @client.on_start()
    async def on_start(c: Client) -> None:
        log.info("Подключено к Max. Мост работает: сообщения клиентов появятся в группе Telegram.")
        log.info("Проверка: отправьте сообщение на ваш номер Max с ДРУГОГО аккаунта. "
                 "Ваши собственные сообщения и групповые чаты не пересылаются.")

    raw_seen: dict[int, int] = {}

    @client.on_raw()
    async def on_raw(frame, c: Client) -> None:
        # только в файл: видно, присылает ли Max вообще что-нибудь, и какого вида (повторы прореживаем)
        op = getattr(frame, "opcode", -1)
        raw_seen[op] = raw_seen.get(op, 0) + 1
        if raw_seen[op] <= 3 or raw_seen[op] % 100 == 0:
            log.debug("Max: пришло событие (код %s, раз %s)", op, raw_seen[op])

    @client.on_message()
    async def on_message(message: Message, c: Client) -> None:
        try:
            log.debug("Max: сообщение (чат %s, длина текста %s, вложений %s)",
                      message.chat_id, len(message.text or ""), len(message.attaches or []))
            if message.chat_id is None or message.post_id is not None:
                log.debug("  пропущено: комментарий канала или нет чата")
                return
            me = c.me.contact.id if c.me else None
            if message.sender is None or message.sender == me:
                log.debug("  пропущено: сообщение от вас самих (Max сообщает и о ваших отправках)")
                return
            t = float(message.time)
            t = t / 1000 if t > 1e12 else t
            if t < started - skip_older:
                log.debug("  пропущено: сообщение старше 5 минут до запуска моста")
                return
            if not await is_dialog(c, message.chat_id):
                log.info("Сообщение из группового чата или канала Max не пересылается (мост работает только с личными диалогами).")
                return
            text = message.text or ""
            media, notes = await collect_media(c, message, bridge.http)
            if not text and not media and not notes:
                log.debug("  пропущено: пустое сообщение (служебное событие)")
                return
            name = await display_name(c, message.sender) or f"Max {message.sender}"
            await bridge.forward_incoming(message.chat_id, int(message.id), name, text, media, notes)
        except Exception as e:  # noqa: BLE001
            log.error("Не удалось передать сообщение клиента в Telegram: %s", first_line(e))

    try:
        await client.start()
    finally:
        try:
            await client.close()
        except Exception:  # noqa: BLE001
            pass



def setup_logging() -> None:
    """Журнал: в окно только понятные строки, подробности в data/bridge.log."""
    DATA.mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S")
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    console.setLevel(logging.INFO)
    file = logging.FileHandler(DATA / "bridge.log", encoding="utf-8")
    file.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    file.setLevel(logging.DEBUG)
    log.handlers.clear()
    log.addHandler(console)
    log.addHandler(file)
    log.setLevel(logging.DEBUG)
    log.propagate = False
    logging.getLogger("aiohttp").setLevel(logging.WARNING)


async def run_bridge(settings: dict, sms_provider=None, password_provider=None) -> None:
    """Запускает мост: слушает Telegram и Max одновременно. Выходит только по ошибке или Ctrl+C."""
    cfg = {
        "group_id": settings["group_id"],
        "allowed_user_ids": settings["allowed_user_ids"],
        "ignore_older_than_start_seconds": 300,
    }
    DATA.mkdir(exist_ok=True)
    store = Store(DATA / "bridge.db")
    # Проверка сертификатов включена; список доверенных = система плюс certifi, если он установлен (см. diagnose.py)
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=diagnose.tls_context())) as session:
        tg = Tg(settings["bot_token"], session)
        bridge = Bridge(cfg, tg, store, None)
        tasks = [
            asyncio.create_task(tg_loop(bridge)),
            asyncio.create_task(run_max(cfg, bridge, settings["phone"], sms_provider, password_provider)),
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
            for t in done:
                t.result()  # если одна из частей упала, пробрасываем ошибку наверх
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
