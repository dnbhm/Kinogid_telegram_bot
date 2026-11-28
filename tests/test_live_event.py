import asyncio
import hashlib
import json
import tempfile
import unittest
from datetime import timedelta
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendPhoto
from aiogram.types import FSInputFile

from kinogid import __main__ as app, intensive, live_event
from kinogid.config import Config
from kinogid.db import Database
from kinogid.worker import deliver_job

ADMIN = 759470806
BEFORE = live_event.SEND_AT - timedelta(hours=12)

EXPECTED_TEXT = """вы готовы погрузиться в КИНО?? 🎬

уже сегодня вас ждёт эфир, где мы поговорим:

//про портфолио, личный бренд и постоянных клиентов

//как фильм видит человек, который работает с материалом по ту сторону экрана🎥

//разберем, почему кино не устаревает, а тренды живут неделю

//чем монтажёр с почерком отличается от монтажёра «по ТЗ» и из чего складывается цена🎞️

//про киномастерскую и путь от стажёра до главного режиссёра

в итоге вы получите четкое понимание, как отличаться от монтажеров «по ТЗ», поймёте, как проявить свой стиль, привлекать постоянных клиентов

встречаемся сегодня в 18:00 по МСК🍿"""


def person(user_id):
    return SimpleNamespace(id=user_id, is_bot=False, username=None, first_name="Участник",
                           last_name=None, language_code="ru")


class LiveContentTests(unittest.TestCase):
    def test_full_text_and_native_telegram_formatting_match_the_approved_post(self):
        class Parser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.parts = []
                self.stack = []
                self.bold = []
                self.quotes = []

            def handle_starttag(self, tag, attrs):
                if tag not in {"b", "blockquote"} or attrs:
                    raise AssertionError("Unexpected formatting")
                self.stack.append(tag)

            def handle_endtag(self, tag):
                assert self.stack.pop() == tag

            def handle_data(self, data):
                self.parts.append(data)
                if "b" in self.stack:
                    self.bold.append(data)
                if "blockquote" in self.stack:
                    self.quotes.append(data)

        parser = Parser()
        parser.feed(live_event.TEXT)
        self.assertEqual(parser.stack, [])
        self.assertEqual("".join(parser.parts), EXPECTED_TEXT)
        self.assertLessEqual(len(EXPECTED_TEXT.encode("utf-16-le")) // 2, 1024)
        self.assertEqual(parser.bold, [
            "КИНО", "уже сегодня вас ждёт эфир, где мы поговорим:",
            "в итоге вы получите четкое понимание", "как проявить свой стиль",
            "встречаемся сегодня в 18:00 по МСК🍿",
        ])
        self.assertEqual("".join(parser.quotes).count("//"), 5)
        method = SendPhoto(chat_id=100, photo="telegram-file-id", caption=live_event.TEXT,
                           parse_mode="HTML", reply_markup=live_event.keyboard(),
                           show_caption_above_media=False)
        payload = json.loads(method.model_dump_json(exclude_unset=True))
        self.assertEqual(payload["caption"], live_event.TEXT)
        self.assertEqual(payload["reply_markup"]["inline_keyboard"][0][0]["text"], "Хочу на эфир🍿")
        self.assertEqual(payload["reply_markup"]["inline_keyboard"][0][0]["url"],
                         "https://t.me/+xb3ZBglvse5kMGEy")

    def test_photo_is_the_exact_original_from_the_customer(self):
        self.assertEqual(hashlib.sha256(live_event.PHOTO.read_bytes()).hexdigest(),
                         "55ace4d3ac20975ec68d6af96acd2890d90826d5d37e86cc24efd32b2bd75588")

    def test_schedule_is_fixed_to_november_23_at_1230_moscow(self):
        self.assertEqual(live_event.SEND_AT.isoformat(), "2026-11-23T12:30:00+03:00")


class LiveDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "bot.sqlite3"
        self.db = Database(self.path, frozenset({ADMIN}))

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def test_ready_at_startup_without_confirmation_but_not_sent_before_1230(self):
        job_id = live_event.register_automatic(self.db, now=BEFORE)
        job = self.db.job(job_id)
        self.assertEqual(job["state"], "pending")
        self.assertEqual(job["send_at"], "2026-11-23T09:30:00+00:00")
        self.assertEqual(job["content_kind"], "live_event")
        with patch("kinogid.db.utcnow", return_value=live_event.SEND_AT - timedelta(seconds=1)):
            self.assertIsNone(self.db.next_job())
        with patch("kinogid.db.utcnow", return_value=live_event.SEND_AT):
            self.assertEqual(self.db.next_job()["id"], job_id)

    def test_all_stages_and_new_users_are_included_and_optouts_admins_excluded(self):
        for user_id in (100, 101, 102, 103, 104, ADMIN):
            self.db.touch(person(user_id), start=True)
        self.db.set_role(101, "editor")
        self.db.join(102)
        self.db.set_interest(102, True)
        self.db.set_notifications(103, False)
        self.db.set_blocked(104, True)
        job_id = live_event.register_automatic(self.db, now=BEFORE)
        self.assertEqual(self.db.job_counts(job_id)["pending"], 0)
        self.db.touch(person(105))
        with patch("kinogid.db.utcnow", return_value=live_event.SEND_AT):
            self.db.next_job()
        recipients = [row[0] for row in self.db.connection.execute(
            "SELECT user_id FROM deliveries ORDER BY user_id")]
        self.assertEqual(recipients, [100, 101, 102, 105])

    def test_restarts_keep_one_queue_and_explicit_cancellation(self):
        job_id = live_event.register_automatic(self.db, now=BEFORE)
        self.db.close()
        self.db = Database(self.path, frozenset({ADMIN}))
        self.assertEqual(live_event.register_automatic(self.db, now=BEFORE), job_id)
        self.db.cancel_job(job_id)
        self.assertEqual(live_event.register_automatic(self.db, now=BEFORE), job_id)
        self.assertEqual(self.db.job(job_id)["state"], "cancelled")
        self.assertEqual(len(self.db.recent_jobs()), 1)

    def test_first_install_after_deadline_does_not_create_an_immediate_broadcast(self):
        self.assertIsNone(live_event.register_automatic(self.db, now=live_event.SEND_AT))
        self.assertEqual(len(self.db.recent_jobs()), 0)

    def test_wrong_photo_cannot_be_queued(self):
        wrong_photo = Path(self.temp.name) / "wrong.png"
        wrong_photo.write_bytes(b"wrong photo")
        with patch.object(live_event, "PHOTO", wrong_photo), self.assertRaises(ValueError):
            live_event.register_automatic(self.db, now=BEFORE)
        self.assertEqual(len(self.db.recent_jobs()), 0)


class LiveWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "bot.sqlite3"
        self.db = Database(self.path, frozenset({ADMIN}))
        for user_id in (100, 101):
            self.db.touch(person(user_id), start=True)
        self.job_id = live_event.register_automatic(self.db, now=BEFORE)
        with patch("kinogid.db.utcnow", return_value=live_event.SEND_AT):
            self.job = self.db.next_job()
        self.photo = SimpleNamespace(photo=[SimpleNamespace(file_id="original-live-photo")])
        self.bot = SimpleNamespace(send_photo=AsyncMock(return_value=self.photo),
                                   send_message=AsyncMock(), copy_message=AsyncMock())
        self.method = SendPhoto(chat_id=100, photo="photo")
        self.sleep = patch("kinogid.worker.asyncio.sleep", new=AsyncMock())
        self.sleep.start()

    async def asyncTearDown(self):
        self.sleep.stop()
        self.db.close()
        self.temp.cleanup()

    async def test_each_user_gets_one_photo_with_full_caption_and_correct_button(self):
        await deliver_job(self.bot, self.db, self.job)
        calls = self.bot.send_photo.await_args_list
        self.assertEqual([call.kwargs["chat_id"] for call in calls], [100, 101])
        self.assertIsInstance(calls[0].kwargs["photo"], FSInputFile)
        self.assertEqual(calls[0].kwargs["photo"].path, live_event.PHOTO)
        self.assertEqual(calls[1].kwargs["photo"], "original-live-photo")
        for call in calls:
            options = call.kwargs
            self.assertEqual(options["caption"], live_event.TEXT)
            self.assertEqual(options["parse_mode"], "HTML")
            self.assertFalse(options["show_caption_above_media"])
            button = options["reply_markup"].inline_keyboard[0][0]
            self.assertEqual(button.text, "Хочу на эфир🍿")
            self.assertEqual(button.url, "https://t.me/+xb3ZBglvse5kMGEy")
        self.bot.send_message.assert_not_awaited()
        self.bot.copy_message.assert_not_awaited()
        self.assertEqual(self.db.job_counts(self.job_id)["sent"], 2)
        self.assertEqual(self.db.user(100)["posts_received"], 1)
        self.assertEqual(self.db.job(self.job_id)["state"], "done")
        live_event.register_automatic(self.db, now=live_event.SEND_AT)
        await deliver_job(self.bot, self.db, self.job)
        self.assertEqual(self.bot.send_photo.await_count, 2)

    async def test_restart_resumes_only_remaining_users_with_cached_photo(self):
        self.bot.send_photo.side_effect = [self.photo, asyncio.CancelledError()]
        with self.assertRaises(asyncio.CancelledError):
            await deliver_job(self.bot, self.db, self.job)
        self.assertEqual(self.db.job_counts(self.job_id)["sent"], 1)
        self.db.close()
        self.db = Database(self.path, frozenset({ADMIN}))
        self.assertEqual(live_event.register_automatic(self.db, now=live_event.SEND_AT), self.job_id)
        with patch("kinogid.db.utcnow", return_value=live_event.SEND_AT):
            job = self.db.next_job()
        self.bot.send_photo = AsyncMock(return_value=self.photo)
        await deliver_job(self.bot, self.db, job)
        self.bot.send_photo.assert_awaited_once()
        self.assertEqual(self.bot.send_photo.await_args.kwargs["chat_id"], 101)
        self.assertEqual(self.bot.send_photo.await_args.kwargs["photo"], "original-live-photo")
        self.assertEqual(self.db.job_counts(self.job_id)["sent"], 2)
        self.assertEqual(self.db.user(100)["posts_received"], 1)

    async def test_optout_after_audience_snapshot_is_respected(self):
        self.db.set_notifications(100, False)
        await deliver_job(self.bot, self.db, self.job)
        self.bot.send_photo.assert_awaited_once()
        self.assertEqual(self.bot.send_photo.await_args.kwargs["chat_id"], 101)
        self.assertEqual(self.db.job_counts(self.job_id)["skipped"], 1)

    async def test_blocked_recipient_does_not_stop_remaining_sends(self):
        self.bot.send_photo.side_effect = [
            TelegramForbiddenError(method=self.method, message="blocked"), self.photo]
        await deliver_job(self.bot, self.db, self.job)
        self.assertEqual(self.db.user(100)["blocked"], 1)
        self.assertEqual(self.db.job_counts(self.job_id)["skipped"], 1)
        self.assertEqual(self.db.job_counts(self.job_id)["sent"], 1)

    async def test_network_retry_keeps_caption_button_and_recipient(self):
        self.bot.send_photo.side_effect = [
            TelegramNetworkError(method=self.method, message="offline"), self.photo, self.photo]
        await deliver_job(self.bot, self.db, self.job)
        self.assertEqual(self.bot.send_photo.await_count, 3)
        self.assertEqual(self.db.job_counts(self.job_id)["sent"], 2)

    async def test_telegram_rate_limit_retries_without_losing_post(self):
        self.bot.send_photo.side_effect = [
            TelegramRetryAfter(method=self.method, message="retry", retry_after=1), self.photo, self.photo]
        await deliver_job(self.bot, self.db, self.job)
        self.assertEqual(self.bot.send_photo.await_count, 3)
        self.assertEqual(self.db.job_counts(self.job_id)["sent"], 2)


class LiveStartupTests(unittest.IsolatedAsyncioTestCase):
    async def run_main(self, path):
        config = Config("123456789:offline-test-token", frozenset({ADMIN}), path, ZoneInfo("Europe/Moscow"))
        bot = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="offline")),
                              delete_webhook=AsyncMock(), session=SimpleNamespace(close=AsyncMock()),
                              send_photo=AsyncMock(), send_message=AsyncMock())
        dispatcher = MagicMock()
        dispatcher.start_polling = AsyncMock()
        dispatcher.resolve_used_update_types.return_value = ["message"]
        with patch.object(app.Config, "from_env", return_value=config), \
             patch.object(app, "Bot", return_value=bot), \
             patch.object(app, "Dispatcher", return_value=dispatcher), \
             patch.object(app, "setup_profile", new=AsyncMock()), \
             patch("kinogid.db.utcnow", return_value=BEFORE):
            await app.main()
        bot.send_photo.assert_not_awaited()
        bot.send_message.assert_not_awaited()

    async def test_startup_without_admin_actions_registers_only_the_upcoming_post(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bot.sqlite3"
            await self.run_main(path)
            await self.run_main(path)
            db = Database(path, frozenset({ADMIN}))
            try:
                job = db.campaign_job(live_event.CAMPAIGN_KEY)
                self.assertEqual(job["state"], "pending")
                self.assertEqual(job["send_at"], "2026-11-23T09:30:00+00:00")
                self.assertEqual(db.connection.execute(
                    "SELECT COUNT(*) FROM jobs WHERE campaign_key=?", (live_event.CAMPAIGN_KEY,)
                ).fetchone()[0], 1)
                self.assertIsNone(db.campaign_job(intensive.CAMPAIGN_KEY))
            finally:
                db.close()

    async def test_finished_intensive_users_and_lesson_schedule_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bot.sqlite3"
            db = Database(path, frozenset({ADMIN}))
            db.touch(person(100))
            db.schedule_lesson_poll(100)
            old_id = intensive.register_automatic(db, now=intensive.SEND_AT - timedelta(days=1))
            with patch("kinogid.db.utcnow", return_value=intensive.SEND_AT):
                old_job = db.next_job()
            await deliver_job(SimpleNamespace(send_photo=AsyncMock(return_value=SimpleNamespace(photo=[])),
                                              send_message=AsyncMock()), db, old_job)
            db.close()
            await self.run_main(path)
            db = Database(path, frozenset({ADMIN}))
            try:
                self.assertEqual(db.job(old_id)["state"], "done")
                self.assertEqual(db.user(100)["posts_received"], 1)
                self.assertEqual(db.campaign_job(live_event.CAMPAIGN_KEY)["state"], "pending")
                self.assertEqual(db.connection.execute("SELECT COUNT(*) FROM lesson_followups").fetchone()[0], 1)
            finally:
                db.close()
