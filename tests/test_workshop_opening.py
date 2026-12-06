import asyncio
import hashlib
import tempfile
import unittest
from datetime import timedelta
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError
from aiogram.types import FSInputFile

from kinogid import ai_editors, intensive, live_event, workshop_opening
from kinogid.db import Database
from kinogid.worker import deliver_job
import test_live_event

ADMIN = test_live_event.ADMIN
person = test_live_event.person
BEFORE = workshop_opening.SEND_AT - timedelta(hours=1)


class WorkshopContentTests(unittest.TestCase):
    def test_exact_original_photo_is_packaged(self):
        self.assertEqual(hashlib.sha256(workshop_opening.PHOTO.read_bytes()).hexdigest(),
                         "b09341ed4ff28170295294b8c92387ff8911bb8fccc93cfef144a6a6f1ac2c83")

    def test_full_html_post_quotes_emphasis_dates_and_links(self):
        class Parser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.stack, self.parts, self.links, self.bold, self.italic, self.quotes = [], [], [], [], [], []

            def handle_starttag(self, tag, attrs):
                assert tag in {"b", "i", "blockquote", "a"}
                if tag == "a":
                    self.links.append(dict(attrs)["href"])
                else:
                    assert not attrs
                if tag == "blockquote":
                    assert "blockquote" not in self.stack
                    self.quotes.append("")
                self.stack.append(tag)

            def handle_endtag(self, tag):
                assert self.stack.pop() == tag

            def handle_data(self, data):
                self.parts.append(data)
                if "b" in self.stack:
                    self.bold.append(data)
                if "i" in self.stack:
                    self.italic.append(data)
                if "blockquote" in self.stack:
                    self.quotes[-1] += data

        parser = Parser()
        parser.feed(workshop_opening.TEXT)
        plain = "".join(parser.parts)
        self.assertEqual(parser.stack, [])
        self.assertGreater(len(plain.encode("utf-16-le")) // 2, 1024)
        self.assertLessEqual(len(plain.encode("utf-16-le")) // 2, 4096)
        self.assertEqual(parser.links, ["https://t.me/c/3628021221/469", "https://goo.su/6Sga6A"])
        self.assertEqual(len(parser.quotes), 2)
        self.assertTrue(parser.quotes[0].startswith("почему именно кино?\nя пришла в монтаж из киношколы"))
        self.assertEqual(parser.quotes[1].count("//"), 6)
        self.assertIn("ОТКРЫВАЮ ДВЕРИ\nВ КИНОМАСТЕРСКУЮ🎬", parser.bold)
        self.assertIn("ЗДЕСЬ", parser.bold)
        self.assertIn("ЗДЕСЬ", parser.italic)
        self.assertIn("поэтому новая Vision Мастерская – это уже киномастерская (!!!). место, где ты не «проходишь уроки», а снимаешь собственный фильм", parser.italic)
        self.assertIn("🎞️ эфиры от: юриста & искусствоведа", plain)
        self.assertIn("старт предобучения – 7 декабря", plain)
        self.assertIn("а 14 декабря – начинаем полноценное наше обучение", plain)
        self.assertIn("из 5 разножанровых сцен (и не менее 7 роликов для портфолио)", plain)
        self.assertTrue(plain.endswith("пишите – @anasteisiaaaaa"))
        self.assertNotIn("**", plain)
        self.assertNotIn("&#", plain)


class WorkshopDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "bot.sqlite3"
        self.db = Database(self.path, frozenset({ADMIN}))

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def test_ready_without_confirmation_and_due_at_moscow_1230(self):
        job_id = workshop_opening.register_automatic(self.db, now=BEFORE)
        self.assertEqual(workshop_opening.SEND_AT.isoformat(), "2026-12-07T12:30:00+03:00")
        self.assertEqual(self.db.job(job_id)["send_at"], "2026-12-07T09:30:00+00:00")
        self.assertEqual(self.db.job(job_id)["state"], "pending")
        with patch("kinogid.db.utcnow", return_value=workshop_opening.SEND_AT - timedelta(seconds=1)):
            self.assertIsNone(self.db.next_job())
        with patch("kinogid.db.utcnow", return_value=workshop_opening.SEND_AT):
            self.assertEqual(self.db.next_job()["id"], job_id)

    def test_all_stages_and_users_arriving_before_send_are_included(self):
        for user_id in (100, 101, 102, 103, 104, ADMIN):
            self.db.touch(person(user_id), start=True)
        self.db.set_role(101, "editor")
        self.db.join(102)
        self.db.set_interest(102, True)
        self.db.set_notifications(103, False)
        self.db.set_blocked(104, True)
        job_id = workshop_opening.register_automatic(self.db, now=BEFORE)
        self.assertEqual(self.db.job_counts(job_id)["pending"], 0)
        self.db.touch(person(105))
        with patch("kinogid.db.utcnow", return_value=workshop_opening.SEND_AT):
            self.db.next_job()
        ids = [row[0] for row in self.db.connection.execute("SELECT user_id FROM deliveries ORDER BY user_id")]
        self.assertEqual(ids, [100, 101, 102, 105])

    def test_restarts_do_not_duplicate_queue_or_override_cancellation(self):
        job_id = workshop_opening.register_automatic(self.db, now=BEFORE)
        self.db.close()
        self.db = Database(self.path, frozenset({ADMIN}))
        self.assertEqual(workshop_opening.register_automatic(self.db, now=BEFORE), job_id)
        self.db.cancel_job(job_id)
        workshop_opening.register_automatic(self.db, now=BEFORE)
        self.assertEqual(self.db.job(job_id)["state"], "cancelled")
        self.assertEqual(len(self.db.recent_jobs()), 1)

    def test_first_start_after_deadline_does_not_send_an_unscheduled_late_post(self):
        self.assertIsNone(workshop_opening.register_automatic(self.db, now=workshop_opening.SEND_AT))
        self.assertEqual(len(self.db.recent_jobs()), 0)

    def test_wrong_photo_is_rejected_before_registration(self):
        wrong = Path(self.temp.name) / "screenshot.png"
        wrong.write_bytes(b"not the original photo")
        with patch.object(workshop_opening, "PHOTO", wrong), self.assertRaises(ValueError):
            workshop_opening.register_automatic(self.db, now=BEFORE)
        self.assertEqual(len(self.db.recent_jobs()), 0)


class WorkshopWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "bot.sqlite3"
        self.db = Database(self.path, frozenset({ADMIN}))
        for user_id in (100, 101):
            self.db.touch(person(user_id), start=True)
        self.job_id = workshop_opening.register_automatic(self.db, now=BEFORE)
        with patch("kinogid.db.utcnow", return_value=workshop_opening.SEND_AT):
            self.job = self.db.next_job()
        self.photo = SimpleNamespace(photo=[SimpleNamespace(file_id="original-workshop-photo")])
        self.bot = SimpleNamespace(send_photo=AsyncMock(return_value=self.photo), send_message=AsyncMock(),
                                   copy_message=AsyncMock())
        self.sleep = patch("kinogid.worker.asyncio.sleep", new=AsyncMock())
        self.sleep.start()

    async def asyncTearDown(self):
        self.sleep.stop()
        self.db.close()
        self.temp.cleanup()

    async def test_each_user_gets_photo_then_full_text_with_links_and_no_extra_previews(self):
        order = MagicMock()
        order.attach_mock(self.bot.send_photo, "photo")
        order.attach_mock(self.bot.send_message, "text")
        await deliver_job(self.bot, self.db, self.job)
        self.assertEqual([call[0] for call in order.mock_calls], ["photo", "text", "photo", "text"])
        photos = self.bot.send_photo.await_args_list
        self.assertIsInstance(photos[0].kwargs["photo"], FSInputFile)
        self.assertEqual(photos[0].kwargs["photo"].path, workshop_opening.PHOTO)
        self.assertNotIn("caption", photos[0].kwargs)
        self.assertEqual(photos[1].kwargs["photo"], "original-workshop-photo")
        for call in self.bot.send_message.await_args_list:
            self.assertEqual(call.kwargs["text"], workshop_opening.TEXT)
            self.assertEqual(call.kwargs["parse_mode"], "HTML")
            self.assertIsNone(call.kwargs["reply_markup"])
            self.assertTrue(call.kwargs["link_preview_options"].is_disabled)
        self.bot.copy_message.assert_not_awaited()
        self.assertEqual(self.db.job_counts(self.job_id)["sent"], 2)
        self.assertEqual(self.db.user(100)["posts_received"], 1)
        self.assertEqual(self.db.job(self.job_id)["state"], "done")
        workshop_opening.register_automatic(self.db, now=workshop_opening.SEND_AT)
        await deliver_job(self.bot, self.db, self.job)
        self.assertEqual(self.bot.send_photo.await_count, 2)

    async def test_restart_after_photo_resumes_from_text_without_repeating_the_photo(self):
        self.bot.send_message.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await deliver_job(self.bot, self.db, self.job)
        self.assertEqual(self.db.delivery_part(self.job_id, 100), 1)
        self.db.close()
        self.db = Database(self.path, frozenset({ADMIN}))
        self.assertEqual(workshop_opening.register_automatic(self.db, now=workshop_opening.SEND_AT), self.job_id)
        with patch("kinogid.db.utcnow", return_value=workshop_opening.SEND_AT):
            job = self.db.next_job()
        self.bot.send_photo.reset_mock()
        self.bot.send_message = AsyncMock()
        await deliver_job(self.bot, self.db, job)
        self.assertEqual([call.kwargs["chat_id"] for call in self.bot.send_photo.await_args_list], [101])
        self.assertEqual([call.kwargs["chat_id"] for call in self.bot.send_message.await_args_list], [100, 101])
        self.assertEqual(self.db.job_counts(self.job_id)["sent"], 2)

    async def test_unsubscribe_between_photo_and_text_stops_further_messages(self):
        async def send_photo(**kwargs):
            self.db.set_notifications(kwargs["chat_id"], False)
            return self.photo
        self.bot.send_photo.side_effect = send_photo
        await deliver_job(self.bot, self.db, self.job)
        self.bot.send_message.assert_not_awaited()
        self.assertEqual(self.db.job_counts(self.job_id)["skipped"], 2)

    async def test_network_retry_of_text_does_not_repeat_the_photo(self):
        self.bot.send_message.side_effect = [
            TelegramNetworkError(method=MagicMock(), message="offline"), None, None]
        await deliver_job(self.bot, self.db, self.job)
        self.assertEqual(self.bot.send_photo.await_count, 2)
        self.assertEqual(self.bot.send_message.await_count, 3)
        self.assertEqual(self.db.job_counts(self.job_id)["sent"], 2)

    async def test_blocked_recipient_does_not_stop_remaining_sends(self):
        self.bot.send_photo.side_effect = [
            TelegramForbiddenError(method=MagicMock(), message="blocked"), self.photo]
        await deliver_job(self.bot, self.db, self.job)
        self.assertEqual(self.db.job_counts(self.job_id)["skipped"], 1)
        self.assertEqual(self.db.job_counts(self.job_id)["sent"], 1)


class WorkshopStartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_queues_the_new_post_without_admin_actions_and_preserves_history(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bot.sqlite3"
            # Существующая завершённая рассылка и сценарий урока остаются в базе.
            db = Database(path, frozenset({ADMIN}))
            db.touch(person(100))
            db.schedule_lesson_poll(100)
            old_id = ai_editors.register_automatic(db, now=ai_editors.SEND_AT - timedelta(hours=1))
            with patch("kinogid.db.utcnow", return_value=ai_editors.SEND_AT):
                db.next_job()
            db.advance_delivery(old_id, 100, 1)
            db.finish_job(old_id)
            db.close()
            with patch("test_live_event.BEFORE", BEFORE):
                await test_live_event.LiveStartupTests.run_main(self, path)
                await test_live_event.LiveStartupTests.run_main(self, path)
            db = Database(path, frozenset({ADMIN}))
            try:
                job = db.campaign_job(workshop_opening.CAMPAIGN_KEY)
                self.assertEqual(job["state"], "pending")
                self.assertEqual(job["send_at"], "2026-12-07T09:30:00+00:00")
                self.assertEqual(db.connection.execute(
                    "SELECT COUNT(*) FROM jobs WHERE campaign_key=?", (workshop_opening.CAMPAIGN_KEY,)
                ).fetchone()[0], 1)
                self.assertEqual(db.job(old_id)["state"], "done")
                self.assertEqual(db.user(100)["posts_received"], 1)
                self.assertEqual(db.connection.execute("SELECT COUNT(*) FROM lesson_followups").fetchone()[0], 1)
                self.assertIsNone(db.campaign_job(intensive.CAMPAIGN_KEY))
                self.assertIsNone(db.campaign_job(live_event.CAMPAIGN_KEY))
            finally:
                db.close()
