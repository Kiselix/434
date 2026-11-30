"""Telegram photo-album bot. Python 3.10+, standard library only."""
# Вставьте НОВЫЙ токен из @BotFather между кавычками и сохраните файл.
# Не публикуйте файл с заполненным токеном.
BOT_TOKEN = "9108857482:AAGFAl76Du7T6VcgYzLoCdIQN1aD9jm8wwE"

import json
import logging
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from access import Access, CommerceMixin, ADMIN_ID
from styling import StylingMixin, decorate

LOG = logging.getLogger(__name__)


class APIError(Exception):
    def __init__(self, code, retry_after=0):
        self.code, self.retry_after = code, retry_after
        super().__init__(f"Telegram error {code}")


class API:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method, **params):
        request = urllib.request.Request(
            self.base + method, json.dumps(params).encode(),
            {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=65 if method == "getUpdates" else 8) as response:
                data = json.load(response)
        except urllib.error.HTTPError as error:
            try:
                data = json.load(error)
            except (ValueError, OSError):
                raise APIError(error.code) from None
        if not data.get("ok"):
            raise APIError(data.get("error_code", 500),
                           data.get("parameters", {}).get("retry_after", 0))
        return data["result"]


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT)")
        self.db.commit()

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (str(key),)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO kv VALUES (?, ?)",
                        (str(key), json.dumps(value)))
        self.db.commit()


def fresh():
    return {"post_id": uuid.uuid4().hex, "rev": uuid.uuid4().hex[:12], "phase": "photos", "photos": [], "caption": ""}


def rich_message(draft):
    photos = sorted(draft["photos"], key=lambda p: p["message_id"])
    blocks = [{"type": "slideshow", "blocks": [
        {"type": "photo", "photo": {"type": "photo", "media": p["file_id"]}}
        for p in photos]}]
    if draft.get("post_title"):
        blocks.append({"type": "footer", "text": draft["post_title"]})
    if draft["caption"]:
        blocks.append({"type": "paragraph", "text": draft["caption"]})
    return {"blocks": decorate(blocks, draft)}


def can_post(member):
    return member.get("status") == "creator" or (
        member.get("status") == "administrator" and member.get("can_post_messages", False))


class Bot(CommerceMixin, StylingMixin):
    def __init__(self, api, store, bot_id, allowed=None):
        self.api, self.store, self.bot_id = api, store, bot_id
        self.allowed = allowed or set()
        self.uploads = {}
        self.access = Access(store)

    def say(self, uid, text, draft=None, buttons=()):
        params = {"chat_id": uid, "text": text}
        if buttons:
            params["reply_markup"] = {"inline_keyboard": [
                [{"text": label, "callback_data": f"{action}:{draft['rev']}"}]
                for label, action in buttons]}
        return self.api.call("sendMessage", **params)

    def save(self, uid, d):
        self.store.put(uid, d)

    def upload_status(self, uid, d, complete=False):
        count = len(d["photos"])
        text = (f"Все фото загружены ✅ ({count}/10). Нажмите «Фото готовы»."
                if complete else f"Фото принято: {count}/10. "
                "Когда загрузятся все фото, нажмите кнопку.")
        markup = {"inline_keyboard": [[{"text": "Фото готовы",
                   "callback_data": f"done:{d['rev']}"}]]}
        if d.get("upload_status_text") == text:
            return
        if d.get("upload_status_id"):
            self.api.call("editMessageText", chat_id=uid,
                          message_id=d["upload_status_id"], text=text, reply_markup=markup)
        else:
            sent = self.api.call("sendMessage", chat_id=uid, text=text, reply_markup=markup)
            d["upload_status_id"] = sent["message_id"]
        d["upload_status_text"] = text
        self.save(uid, d)

    def flush_uploads(self):
        now = time.monotonic()
        for uid, pending in list(self.uploads.items()):
            d = self.store.get(uid)
            if not d or d["rev"] != pending["rev"] or d["phase"] != "photos":
                self.uploads.pop(uid, None)
                continue
            if now < pending["next_edit"]:
                continue
            complete = now - pending["last_photo"] >= 2 or len(d["photos"]) == 10
            try:
                self.upload_status(uid, d, complete)
            except APIError as error:
                pending["next_edit"] = now + max(error.retry_after, 3)
                continue
            except (OSError, ValueError):
                pending["next_edit"] = now + 3
                continue
            pending["next_edit"] = time.monotonic() + 1
            if complete:
                self.uploads.pop(uid, None)

    def preview(self, uid, d):
        if not self.access.allowed(uid, d):
            return self.plans(uid)
        if len(d["photos"]) < 2:
            return self.say(uid, "Пришлите минимум 2 фото.")
        try:
            self.api.call("sendRichMessage", chat_id=uid, rich_message=rich_message(d))
        except APIError as error:
            return self.say(uid, f"Telegram отклонил карусель (код {error.code}). "
                            "Черновик сохранён. Повторить — /preview. "
                            "Если ошибка повторяется, сообщите код ошибки разработчику.")
        self.access.consume_trial(uid, d)
        d["phase"] = "preview"
        self.save(uid, d)
        self.say(uid, "Это ваша карусель. Можно переслать это сообщение целиком в канал. "
                 "Или опубликуйте через бота кнопкой ниже.", d,
                 [("Опубликовать в канал", "channel"), ("Изменить description", "edit"),
                  ("Изменить title", "edit_title"),
                  ("🎨 Оформление", "style"), ("Новый пост", "new")])

    def target(self, uid, d, target):
        try:
            chat = self.api.call("getChat", chat_id=target)
            if chat.get("type") != "channel":
                return self.say(uid, "Нужен именно канал.")
            for person in (self.bot_id, uid):
                member = self.api.call("getChatMember", chat_id=chat["id"], user_id=person)
                if not can_post(member):
                    return self.say(uid, "Вы и бот должны иметь право публиковать в этом канале. "
                                    "Проверьте права и пришлите канал ещё раз.")
        except APIError:
            return self.say(uid, "Не удалось проверить канал. Добавьте бота администратором "
                            "с правом публикации, затем пришлите @имя или перешлите пост.")
        d.update(phase="confirm", target=chat["id"], title=chat.get("title", str(chat["id"])))
        d["rev"] = uuid.uuid4().hex[:12]
        self.save(uid, d)
        self.say(uid, f"Опубликовать {len(d['photos'])} фото в «{d['title']}»?", d,
                 [("Да, опубликовать", "publish"), ("Другой канал", "channel"),
                  ("Отмена", "cancel")])

    def publish(self, uid, d):
        if not self.access.allowed(uid, d):
            return self.plans(uid)
        # Recheck both permissions immediately before sending.
        for person in (self.bot_id, uid):
            if not can_post(self.api.call("getChatMember", chat_id=d["target"], user_id=person)):
                return self.say(uid, "Не хватает прав публикации у вас или бота.")
        # Persist before the external side effect. Never automatically retry uncertain sends.
        d["phase"] = "sending"
        self.save(uid, d)
        try:
            self.api.call("sendRichMessage", chat_id=d["target"], rich_message=rich_message(d))
        except APIError as error:
            if error.code < 500:
                d["phase"] = "confirm"
                self.save(uid, d)
                return self.say(uid, "Telegram отклонил отправку. Проверьте права. "
                                "Если отправляли часто, подождите и повторите.", d,
                                [("Повторить публикацию", "publish")])
            return self.uncertain(uid)
        except (OSError, ValueError):
            return self.uncertain(uid)
        d["phase"] = "published"
        self.save(uid, d)
        self.say(uid, f"Пост опубликован в «{d['title']}».", d,
                 [("Опубликовать в другой канал", "channel"), ("Новый пост", "new")])

    def uncertain(self, uid):
        self.say(uid, "Нет подтверждения отправки. Проверьте канал: пост мог появиться. "
                 "Автоповтор отключён, чтобы не создать дубль. Для новой сборки — /new.")

    def handle(self, update):
        if self.commerce(update):
            return
        cb = update.get("callback_query")
        msg = cb.get("message", {}) if cb else update.get("message", {})
        sender = cb.get("from", {}) if cb else msg.get("from", {})
        uid = sender.get("id")
        if not uid or msg.get("chat", {}).get("type") != "private":
            return
        if self.allowed and uid not in self.allowed and uid != ADMIN_ID:
            if cb:
                self.api.call("answerCallbackQuery", callback_query_id=cb["id"])
            return self.say(uid, "Этот бот доступен только владельцу.")
        self.access.touch(uid)
        d = self.store.get(uid) or fresh()
        if "post_id" not in d:
            d["post_id"] = uuid.uuid4().hex
        self.save(uid, d)
        if cb:
            self.api.call("answerCallbackQuery", callback_query_id=cb["id"])
            if self.commerce_callback(uid, cb.get("data", "")):
                return
            if not self.access.allowed(uid, d):
                return self.plans(uid)
            action, _, rev = cb.get("data", "").partition(":")
            if rev != d["rev"]:
                return self.say(uid, "Эта кнопка устарела. Используйте последнее меню или /preview.")
            if self.styling_callback(uid, d, action):
                return
            if action == "new":
                return self.start(uid)
            if d["phase"] == "sending":
                return self.uncertain(uid)
            if action == "done" and d["phase"] == "photos":
                if len(d["photos"]) < 2:
                    return self.say(uid, "Нужно от 2 до 10 фото.")
                self.upload_status(uid, d, complete=True)
                self.uploads.pop(uid, None)
                d["phase"] = "title"
                self.save(uid, d)
                return self.say(uid, "Введите title — приглушённую строку под фото (до 200 символов).", d,
                                [("Без title", "skip_title")])
            if action == "edit_title" and d["phase"] == "preview":
                d["phase"] = "title"
                self.save(uid, d)
                return self.say(uid, "Введите новый title.", d, [("Без title", "skip_title")])
            if action == "skip_title" and d["phase"] == "title":
                d["post_title"] = ""
                return self.ask_description(uid, d)
            if action == "skip" and d["phase"] == "caption":
                d["caption"] = ""
                self.save(uid, d)
                return self.preview(uid, d)
            if action == "edit" and d["phase"] == "preview":
                d.update(phase="caption", rev=uuid.uuid4().hex[:12])
                self.save(uid, d)
                return self.say(uid, "Пришлите новый текст.", d, [("Без текста", "skip")])
            if action == "channel" and d["phase"] in ("preview", "published", "confirm"):
                d.update(phase="channel", rev=uuid.uuid4().hex[:12])
                self.save(uid, d)
                return self.say(uid, "Теперь добавьте бота в канал администратором с правом "
                                "публикации. Пришлите @имя канала, ID вида -100… или "
                                "перешлите любой пост из него.", d, [("Отмена", "cancel")])
            if action == "cancel" and d["phase"] in ("channel", "confirm"):
                d["rev"] = uuid.uuid4().hex[:12]
                return self.preview(uid, d)
            if action == "publish" and d["phase"] == "confirm":
                return self.publish(uid, d)
            return self.say(uid, "Используйте последнее меню или /preview.")
        text = msg.get("text", "")
        command = text.split()[0].split("@")[0] if text.split() else ""
        if self.commerce_command(uid, text):
            return
        if command in ("/start", "/new"):
            return self.start(uid)
        if command == "/id":
            return self.say(uid, f"Ваш Telegram ID: {uid}")
        if command == "/help":
            return self.say(uid, "/new — новый пост\n/preview — превью\n/id — ваш ID\n"
                            "Отправьте 2–10 фото как фотографии, затем нажмите «Фото готовы».")
        if not self.access.allowed(uid, d):
            return self.plans(uid)
        if self.styling_text(uid, d, text):
            return
        if d["phase"] == "sending":
            return self.uncertain(uid)
        if command == "/preview":
            d["rev"] = uuid.uuid4().hex[:12]
            return self.preview(uid, d)
        if d["phase"] == "channel":
            origin = msg.get("forward_origin", {})
            target = origin.get("chat", {}).get("id") if origin.get("type") == "channel" else None
            if not target and re.fullmatch(r"@[A-Za-z0-9_]{5,32}|-100\d+", text):
                target = int(text) if text.startswith("-100") else text
            if target:
                return self.target(uid, d, target)
            return self.say(uid, "Пришлите @имя канала, числовой ID или перешлите пост из канала.")
        if msg.get("photo") and d["phase"] == "photos":
            if any(p["message_id"] == msg["message_id"] for p in d["photos"]):
                return
            if len(d["photos"]) >= 10:
                return self.say(uid, "В одном посте максимум 10 фото.")
            d["photos"].append({"file_id": msg["photo"][-1]["file_id"],
                                "message_id": msg["message_id"]})
            self.save(uid, d)
            now = time.monotonic()
            pending = self.uploads.get(uid, {})
            self.uploads[uid] = {"rev": d["rev"], "last_photo": now,
                                 "next_edit": pending.get("next_edit", now)}
            self.flush_uploads()
            return
        if text and d["phase"] == "title":
            if len(text) > 200:
                return self.say(uid, "Title должен быть до 200 символов.")
            d["post_title"] = text
            return self.ask_description(uid, d)
        if text and d["phase"] == "caption":
            if len(text.encode("utf-16-le")) // 2 > 1024:
                return self.say(uid, "Текст слишком длинный. Сократите до 1024 символов "
                                "(некоторые эмодзи занимают два).")
            d["caption"] = text
            self.save(uid, d)
            return self.preview(uid, d)
        self.say(uid, "Для новой сборки нажмите /new. Фото нужно отправлять как фотографии, "
                 "а не файлы. Текст добавляется после кнопки «Фото готовы».")

    def ask_description(self, uid, d):
        d["phase"] = "caption"
        self.save(uid, d)
        self.say(uid, "Введите description — основной текст до 1024 символов. "
                 "Пробелы и пустые строки сохраняются.", d, [("Без description", "skip")])

    def start(self, uid):
        if not self.access.allowed(uid):
            return self.plans(uid)
        self.uploads.pop(uid, None)
        self.save(uid, fresh())
        self.say(uid, "Соберу пост из ваших фото. Пришлите от 2 до 10 фотографий "
                 "в нужном порядке — вместе или по одной. Затем добавим текст и посмотрим "
                 "превью. Канал понадобится только для публикации. Первый пост бесплатно, "
                 "далее 100 ⭐ / 30 дней или 1000 ⭐ / 365 дней. Тарифы: /plans. "
                 "Админ-панель: /admin." if uid == ADMIN_ID else
                 "Пришлите 2–10 фото. Первый пост бесплатно. Далее 100 ⭐ / 30 дней или "
                 "1000 ⭐ / 365 дней, без автосписаний. /plans — тарифы, /paysupport — помощь.")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    token = (BOT_TOKEN.strip() or os.environ.get("BOT_TOKEN", "").strip())
    if not token:
        raise SystemExit('Откройте bot.py, вставьте токен между кавычками в BOT_TOKEN = "" '
                         'в начале файла, сохраните и запустите снова.')
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
        raise SystemExit("Неверный формат токена в BOT_TOKEN. Вставьте только сам токен "
                         "из BotFather без пояснений и переносов строк.")
    api = API(token)
    me = api.call("getMe")
    if api.call("getWebhookInfo").get("url"):
        raise SystemExit("У бота включён webhook. Отключите его перед запуском polling.")
    db_path = os.environ.get("BOT_DB", str(Path(__file__).with_name("drafts.sqlite3")))
    store = Store(db_path)
    allowed = {int(x.strip()) for x in os.environ.get("ALLOWED_USER_IDS", "").split(",") if x.strip()}
    bot = Bot(api, store, me["id"], allowed)
    LOG.info("Бот @%s запущен", me["username"])
    while True:
        try:
            updates = api.call("getUpdates", offset=store.get("offset", 0),
                               timeout=1 if bot.uploads else 40,
                               allowed_updates=["message", "callback_query", "pre_checkout_query"])
            for update in sorted(updates, key=lambda u: "pre_checkout_query" not in u):
                try:
                    bot.handle(update)
                except APIError as error:
                    LOG.warning("Ошибка Telegram %s при обработке; действие можно повторить", error.code)
                    if error.retry_after:
                        time.sleep(min(error.retry_after, 60))
                except (OSError, ValueError):
                    LOG.warning("Нет ответа Telegram; используйте /preview для восстановления меню")
            if updates:
                store.put("offset", max(u["update_id"] for u in updates) + 1)
            bot.flush_uploads()
        except APIError as error:
            if error.code in (401, 409):
                raise SystemExit("Проверьте токен и убедитесь, что запущен только один экземпляр.") from None
            LOG.warning("Telegram недоступен (%s)", error.code)
            time.sleep(min(max(error.retry_after, 3), 60))
        except (OSError, ValueError):
            LOG.warning("Сеть недоступна. Повтор подключения через 3 секунды.")
            time.sleep(3)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nБот остановлен.")
    except (APIError, OSError, ValueError):
        raise SystemExit("Не удалось запустить бота. Проверьте токен, сеть и настройки.") from None
