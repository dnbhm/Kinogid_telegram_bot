import asyncio
import hashlib
import tempfile
import unittest
from datetime import timedelta
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.types import FSInputFile

from kinogid import ai_editors, intensive, live_event
from kinogid.db import Database
from kinogid.worker import deliver_job
import test_live_event
from test_live_event import ADMIN, person

BEFORE = ai_editors.SEND_AT - timedelta(minutes=15)


class AiContentTests(unittest.TestCase):
    def test_original_photo_full_text_and_bold_sections(self):
        class Parser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.parts, self.bold, self.stack = [], [], []

            def handle_starttag(self, tag, attrs):
                assert tag == "b" and not attrs
                self.stack.append(tag)

            def handle_endtag(self, tag):
                assert self.stack.pop() == tag

            def handle_data(self, data):
                self.parts.append(data)
                if self.stack:
                    self.bold.append(data)

        parser = Parser()
        parser.feed(ai_editors.TEXT)
        plain = "".join(parser.parts)
        self.assertEqual(parser.stack, [])
        self.assertEqual(len(plain.split("\n\n")), 7)
        self.assertEqual(parser.bold[:4], [
            "ЗАМЕНИТ ЛИ ИИ МОНТАЖЁРОВ???", "// фотография не заменила художников:",
            "// звуковое кино не заменило музыкантов", "// монтаж на компьютере не заменил монтажёров:",
        ])
        self.assertEqual(parser.bold[4], "с нейросетями то же самое: они забирают рутину, субтитры, чистку звука, вырезку с фона, а историю и вкус оставляют вам")
        self.assertTrue(plain.endswith("но в центре обучения всегда остаётся киноязык🎞️"))
        self.assertEqual(len(plain.encode("utf-16-le")) // 2, 1022)
        self.assertLessEqual(len(plain.encode("utf-16-le")) // 2, 1024)
        self.assertEqual(hashlib.sha256(ai_editors.PHOTO.read_bytes()).hexdigest(),
                         "4b16960ac0cd9a9b19e91e7cfd98a5a39d344aa394a3d3c7c0b60fb5bb9cc5bf")


class AiDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "bot.sqlite3"
        self.db = Database(self.path, frozenset({ADMIN}))
        self.photo = SimpleNamespace(photo=[SimpleNamespace(file_id="original-ai-photo")])
        self.bot = SimpleNamespace(send_photo=AsyncMock(return_value=self.photo), send_message=AsyncMock(),
                                   copy_message=AsyncMock())
        self.sleep = patch("kinogid.worker.asyncio.sleep", new=AsyncMock())
        self.sleep.start()

    async def asyncTearDown(self):
        self.sleep.stop()
        self.db.close()
        self.temp.cleanup()

    def start_job(self):
        job_id = ai_editors.register_automatic(self.db, now=BEFORE)
        with patch("kinogid.db.utcnow", return_value=ai_editors.SEND_AT):
            return job_id, self.db.next_job()

    async def test_pending_without_confirmation_all_stages_and_correct_time(self):
        for user_id in (100, 101, 102, 103, 104, ADMIN):
            self.db.touch(person(user_id), start=True)
        self.db.set_role(101, "editor")
        self.db.join(102)
        self.db.set_notifications(103, False)
        self.db.set_blocked(104, True)
        job_id = ai_editors.register_automatic(self.db, now=BEFORE)
        self.assertEqual(self.db.job(job_id)["state"], "pending")
        self.assertEqual(self.db.job(job_id)["send_at"], "2026-11-28T10:00:00+00:00")
        self.db.touch(person(105))
        with patch("kinogid.db.utcnow", return_value=ai_editors.SEND_AT - timedelta(seconds=1)):
            self.assertIsNone(self.db.next_job())
        with patch("kinogid.db.utcnow", return_value=ai_editors.SEND_AT):
            job = self.db.next_job()
        await deliver_job(self.bot, self.db, job)
        self.assertEqual([call.kwargs["chat_id"] for call in self.bot.send_photo.await_args_list],
                         [100, 101, 102, 105])
        self.assertEqual(self.db.job_counts(job_id)["sent"], 4)

    async def test_one_original_photo_with_full_html_caption_without_buttons(self):
        self.db.touch(person(100))
        job_id, job = self.start_job()
        await deliver_job(self.bot, self.db, job)
        photo = self.bot.send_photo.await_args.kwargs["photo"]
        self.assertIsInstance(photo, FSInputFile)
        self.assertEqual(photo.path, ai_editors.PHOTO)
        self.bot.send_photo.assert_awaited_once()
        options = self.bot.send_photo.await_args.kwargs
        self.assertEqual(options["caption"], ai_editors.TEXT)
        self.assertEqual(options["parse_mode"], "HTML")
        self.assertIsNone(options["reply_markup"])
        self.assertFalse(options["show_caption_above_media"])
        self.bot.send_message.assert_not_awaited()
        self.bot.copy_message.assert_not_awaited()
        self.assertEqual(self.db.user(100)["posts_received"], 1)
        self.assertEqual(self.db.job(job_id)["state"], "done")
        self.assertEqual(ai_editors.register_automatic(self.db, now=ai_editors.SEND_AT), job_id)
        await deliver_job(self.bot, self.db, job)
        self.bot.send_photo.assert_awaited_once()

    async def test_restart_only_sends_to_remaining_users_without_repeating_the_post(self):
        self.db.touch(person(100))
        self.db.touch(person(101))
        job_id, job = self.start_job()
        self.bot.send_photo.side_effect = [self.photo, asyncio.CancelledError()]
        with self.assertRaises(asyncio.CancelledError):
            await deliver_job(self.bot, self.db, job)
        self.assertEqual(self.db.delivery_part(job_id, 100), 1)
        self.db.close()
        self.db = Database(self.path, frozenset({ADMIN}))
        self.assertEqual(ai_editors.register_automatic(self.db, now=ai_editors.SEND_AT), job_id)
        with patch("kinogid.db.utcnow", return_value=ai_editors.SEND_AT):
            job = self.db.next_job()
        self.bot.send_photo = AsyncMock(return_value=self.photo)
        await deliver_job(self.bot, self.db, job)
        self.bot.send_photo.assert_awaited_once()
        self.assertEqual(self.bot.send_photo.await_args.kwargs["chat_id"], 101)
        self.assertEqual(self.db.job_counts(job_id)["sent"], 2)

    async def test_explicit_cancellation_is_not_overridden_by_restart(self):
        job_id = ai_editors.register_automatic(self.db, now=BEFORE)
        self.db.cancel_job(job_id)
        ai_editors.register_automatic(self.db, now=BEFORE)
        self.assertEqual(self.db.job(job_id)["state"], "cancelled")

    async def test_existing_1230_queue_is_moved_to_1300_without_a_second_job(self):
        old_at = ai_editors.SEND_AT.replace(hour=12, minute=30)
        job_id = self.db.ensure_automatic_campaign(
            ai_editors.CAMPAIGN_KEY, old_at, content_kind="ai_editors", now=old_at - timedelta(minutes=1))
        self.db.close()
        self.db = Database(self.path, frozenset({ADMIN}))
        self.assertEqual(ai_editors.register_automatic(self.db, now=BEFORE), job_id)
        self.assertEqual(self.db.job(job_id)["send_at"], "2026-11-28T10:00:00+00:00")
        self.assertEqual(len(self.db.recent_jobs()), 1)
        with patch("kinogid.db.utcnow", return_value=ai_editors.SEND_AT - timedelta(seconds=1)):
            self.assertIsNone(self.db.next_job())
        with patch("kinogid.db.utcnow", return_value=ai_editors.SEND_AT):
            self.assertEqual(self.db.next_job()["id"], job_id)

    async def test_move_preserves_delivered_users_and_includes_new_users(self):
        old_at = ai_editors.SEND_AT.replace(hour=12, minute=30)
        self.db.touch(person(100))
        self.db.touch(person(101))
        job_id = self.db.ensure_automatic_campaign(
            ai_editors.CAMPAIGN_KEY, old_at, content_kind="ai_editors", now=old_at - timedelta(minutes=1))
        with patch("kinogid.db.utcnow", return_value=old_at):
            job = self.db.next_job()
        self.bot.send_photo.side_effect = [self.photo, asyncio.CancelledError()]
        with self.assertRaises(asyncio.CancelledError):
            await deliver_job(self.bot, self.db, job)
        self.db.close()
        self.db = Database(self.path, frozenset({ADMIN}))
        ai_editors.register_automatic(self.db, now=BEFORE)
        self.db.touch(person(102))
        with patch("kinogid.db.utcnow", return_value=ai_editors.SEND_AT):
            job = self.db.next_job()
        self.bot.send_photo = AsyncMock(return_value=self.photo)
        await deliver_job(self.bot, self.db, job)
        self.assertEqual([call.kwargs["chat_id"] for call in self.bot.send_photo.await_args_list], [101, 102])
        self.assertEqual(self.db.job_counts(job_id)["sent"], 3)
        self.assertEqual(self.db.user(100)["posts_received"], 1)
        ai_editors.register_automatic(self.db, now=BEFORE)
        self.assertEqual(self.db.job(job_id)["state"], "done")


class AiStartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_at_november_28_queues_only_the_new_post_without_admin_actions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bot.sqlite3"
            with patch("test_live_event.BEFORE", BEFORE):
                await test_live_event.LiveStartupTests.run_main(self, path)
                await test_live_event.LiveStartupTests.run_main(self, path)
            db = Database(path, frozenset({ADMIN}))
            try:
                self.assertEqual(db.campaign_job(ai_editors.CAMPAIGN_KEY)["state"], "pending")
                self.assertEqual(db.campaign_job(ai_editors.CAMPAIGN_KEY)["send_at"], "2026-11-28T10:00:00+00:00")
                self.assertEqual(db.connection.execute(
                    "SELECT COUNT(*) FROM jobs WHERE campaign_key=?", (ai_editors.CAMPAIGN_KEY,)
                ).fetchone()[0], 1)
                self.assertIsNone(db.campaign_job(intensive.CAMPAIGN_KEY))
                self.assertIsNone(db.campaign_job(live_event.CAMPAIGN_KEY))
            finally:
                db.close()
