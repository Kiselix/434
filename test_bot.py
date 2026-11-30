import unittest
from unittest.mock import patch
from bot import Bot, Store, APIError, rich_message


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.denied = False
        self.timeout = False

    def call(self, method, **params):
        self.calls.append((method, params))
        if method == "getChat":
            return {"id": -100123, "type": "channel", "title": "Тест"}
        if method == "getChatMember":
            return {"status": "member"} if self.denied else {"status": "creator"}
        if method == "sendRichMessage" and params["chat_id"] < 0 and self.timeout:
            raise OSError("timeout")
        if method == "sendMessage":
            return {"message_id": len(self.calls)}
        return {}


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.store = Store(":memory:")
        self.bot = Bot(self.api, self.store, 999)
        self.mid = 0

    def message(self, text=None, photo=None, uid=1):
        self.mid += 1
        m = {"message_id": self.mid, "chat": {"id": uid, "type": "private"}, "from": {"id": uid}}
        if text is not None:
            m["text"] = text
        if photo:
            m["photo"] = [{"file_id": photo}]
        self.bot.handle({"message": m})

    def click(self, action, rev=None):
        self.bot.handle({"callback_query": {"id": "cb", "from": {"id": 1},
                         "message": {"chat": {"type": "private", "id": 1}},
                         "data": f"{action}:{rev or self.store.get(1)['rev']}"}})

    def prepare(self):
        self.message("/start")
        self.message(photo="a")
        self.message(photo="b")
        self.click("done")
        self.click("skip_title")
        self.message("Общая подпись")

    def test_full_flow_and_duplicate_click(self):
        self.prepare()
        self.assertFalse(any(m == "getChat" for m, _ in self.api.calls))
        album = [p for m, p in self.api.calls if m == "sendRichMessage"][0]
        self.assertEqual(album["chat_id"], 1)
        blocks = album["rich_message"]["blocks"]
        self.assertEqual(blocks[0]["type"], "slideshow")
        self.assertEqual([b["photo"]["media"] for b in blocks[0]["blocks"]], ["a", "b"])
        self.assertEqual(blocks[1], {"type": "paragraph", "text": "Общая подпись"})
        self.click("channel")
        self.message("@mychannel")
        self.assertEqual(self.store.get(1)["phase"], "confirm")
        self.assertEqual(len([1 for m, p in self.api.calls if m == "sendRichMessage"]), 1)
        self.click("publish")
        self.click("publish")
        self.assertEqual(len([1 for m, p in self.api.calls if m == "sendRichMessage" and p["chat_id"] < 0]), 1)

    def test_permissions(self):
        self.prepare()
        self.click("channel")
        self.api.denied = True
        self.message("@mychannel")
        self.assertEqual(self.store.get(1)["phase"], "channel")
        self.assertFalse(any(m == "sendRichMessage" and p["chat_id"] < 0 for m, p in self.api.calls))

    def test_uncertain_send_survives_new_bot_instance(self):
        self.prepare()
        self.click("channel")
        self.message("@mychannel")
        self.api.timeout = True
        self.click("publish")
        self.bot = Bot(self.api, self.store, 999)
        self.click("publish")
        self.assertEqual(self.store.get(1)["phase"], "sending")
        self.assertEqual(len([1 for m, p in self.api.calls if m == "sendRichMessage" and p["chat_id"] < 0]), 1)

    def test_limits_and_user_isolation(self):
        self.message("/start")
        self.message(photo="a")
        self.click("done")
        self.assertEqual(self.store.get(1)["phase"], "photos")
        for i in range(11):
            self.message(photo=str(i))
        self.assertEqual(len(self.store.get(1)["photos"]), 10)
        self.message("/start", uid=2)
        self.assertEqual(self.store.get(2)["photos"], [])
        self.click("done")
        self.click("skip_title")
        self.message("a" * 1025)
        self.assertEqual(self.store.get(1)["phase"], "caption")
        self.message("a" * 1024)
        self.assertEqual(self.store.get(1)["phase"], "preview")

    def test_stale_buttons(self):
        self.message("/start")
        self.message(photo="a")
        old = self.store.get(1)["rev"]
        self.message("/new")
        self.click("channel", old)
        self.assertEqual(self.store.get(1)["phase"], "photos")

    def test_order(self):
        d = {"photos": [{"message_id": 9, "file_id": "last"},
                        {"message_id": 2, "file_id": "first"}], "caption": "Текст"}
        self.assertEqual([p["photo"]["media"] for p in rich_message(d)["blocks"][0]["blocks"]], ["first", "last"])

    def test_one_counter_and_completion_after_pause(self):
        with patch("bot.time.monotonic", return_value=100) as clock:
            self.message("/start")
            self.message(photo="a")
            status_id = self.store.get(1)["upload_status_id"]
            clock.return_value = 101
            self.message(photo="b")
            self.assertIn("2/10", self.api.calls[-1][1]["text"])
            clock.return_value = 104
            self.bot.flush_uploads()
            self.assertIn("Все фото загружены", self.api.calls[-1][1]["text"])
            self.assertNotIn(1, self.bot.uploads)
            clock.return_value = 105
            self.message(photo="c")
            self.assertIn("3/10", self.api.calls[-1][1]["text"])
            statuses = [(m, p) for m, p in self.api.calls if "Фото принято" in p.get("text", "")
                        or "Все фото загружены" in p.get("text", "")]
            self.assertEqual(sum(m == "sendMessage" for m, p in statuses), 1)
            self.assertTrue(all(p["message_id"] == status_id for m, p in statuses if m == "editMessageText"))

    def test_old_pending_counter_cannot_change_new_draft(self):
        with patch("bot.time.monotonic", return_value=100) as clock:
            self.message("/start")
            self.message(photo="a")
            self.message("/new")
            before = len(self.api.calls)
            clock.return_value = 110
            self.bot.flush_uploads()
            self.assertEqual(len(self.api.calls), before)


if __name__ == "__main__":
    unittest.main()
