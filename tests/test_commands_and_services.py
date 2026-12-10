import unittest
import tempfile
from dataclasses import replace
from datetime import UTC, datetime
from time import time
from unittest.mock import AsyncMock, Mock, patch
from pathlib import Path

from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import BanChatMember, GetUpdates

from bot.commands import (
    ALIASES,
    MAX_ID,
    UsageError,
    parse_command,
    parse_duration,
    parse_target,
)
from bot.middlewares.telegram import TelegramRateLimit, TimedActionPast
from bot.models import ChatSettings
from bot.services.access import Problem
from bot.services.music import MusicSearch, normalize_name, parse_track, track_details
from bot.services.conversation import PHRASES, chat_reply
from bot.services.spam import SpamMonitor


class CommandTests(unittest.TestCase):
    def test_aliases_are_case_insensitive(self):
        for alias, canonical in ALIASES.items():
            with self.subTest(alias=alias):
                command = parse_command(f"!{alias.upper()} текст")
                self.assertEqual(command.name, canonical)
                self.assertEqual(command.args, "текст")
        self.assertEqual(parse_command("!СНЯТЬ\tВАРН 25 #7").name, "unwarn")
        self.assertEqual(parse_command("!огонёк").name, "streak")
        self.assertIsNone(parse_command("ordinary text !ban"))
        self.assertEqual(parse_command("!unknown").name, "")

    def test_russian_and_english_durations_and_bounds(self):
        for expression, expected in {
            "м 30": 1800,
            "д 7": 604800,
            "н 2": 1209600,
            "m 1": 60,
            "d 2": 172800,
            "w 1": 604800,
            "д 365": 31536000,
            "навсегда": None,
            "perm": None,
            "30м": 1800,
            "60с": 60,
            "2ч": 7200,
            "7д": 604800,
            "1н": 604800,
            "30 мин": 1800,
            "2ч 30м": 9000,
            "1h 30m": 5400,
        }.items():
            with self.subTest(expression=expression):
                self.assertEqual(parse_duration(f"{expression} 123"), (expected, "123"))
        for expression in ("м 0", "с 30", "д 366", "м -1", "н 99", "m 3.5", "w", "", "2ч 400д"):
            with self.subTest(expression=expression), self.assertRaises(UsageError):
                parse_duration(expression)
        with self.assertRaises(UsageError):
            parse_duration("perm", allow_permanent=False)

    def test_targets_and_warning_id(self):
        self.assertEqual(parse_target("", 42).user_id, 42)
        self.assertEqual(parse_target("123456789 причина", 42).user_id, 123456789)
        self.assertEqual(
            parse_target("id=91 причина с пробелами", None).reason,
            "причина с пробелами",
        )
        self.assertEqual(parse_target("-- 1 повтор", 42).reason, "1 повтор")
        self.assertEqual(parse_target("#7 причина", 42, allow_warn_id=True).warn_id, 7)
        self.assertEqual(
            parse_target("123 #7 причина", None, allow_warn_id=True).warn_id, 7
        )
        for target in ("", "0", "-4", str(MAX_ID + 1), "@unknown"):
            with self.subTest(target=target), self.assertRaises(UsageError):
                parse_target(target, None)

    def test_kyiv_calendar_day(self):
        utc_evening = datetime(2026, 7, 1, 21, 5, tzinfo=UTC)
        self.assertEqual(ChatSettings().day(utc_evening).isoformat(), "2026-07-02")
        self.assertEqual(
            ChatSettings(timezone="UTC").day(utc_evening).isoformat(), "2026-07-01"
        )


class SpamTests(unittest.TestCase):
    def test_threshold_window_and_chat_isolation(self):
        monitor = SpamMonitor()
        settings = replace(ChatSettings(), spam_limit=2, spam_window=10)
        self.assertIsNone(monitor.observe(1, 2, 100, b"a", settings).violation)
        self.assertIsNone(monitor.observe(1, 2, 104, b"b", settings).violation)
        self.assertIsNone(monitor.observe(2, 2, 105, b"c", settings).violation)
        self.assertEqual(monitor.observe(1, 2, 109, b"c", settings).violation, "flood")
        self.assertTrue(monitor.should_enforce(1, 2))
        self.assertFalse(monitor.should_enforce(1, 2))
        self.assertIsNone(monitor.observe(1, 2, 119, b"d", settings).violation)
        monitor.reset_chat(1)
        self.assertNotIn((1, 2), monitor.buckets)
        self.assertIn((2, 2), monitor.buckets)

    def test_duplicates_and_bounded_state(self):
        monitor = SpamMonitor(capacity=2)
        settings = ChatSettings()
        self.assertFalse(monitor.observe(1, 2, 101, b"repeat", settings).duplicate)
        self.assertTrue(monitor.observe(1, 2, 100, b"repeat", settings).duplicate)
        self.assertEqual(
            monitor.observe(1, 2, 102, b"repeat", settings).violation, "duplicate"
        )
        monitor.observe(1, 3, 100, b"a", settings)
        monitor.observe(1, 4, 100, b"a", settings)
        self.assertNotIn((1, 2), monitor.buckets)


class TelegramLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_retry_after_respected_for_requests_and_polling(self):
        for method in (BanChatMember(chat_id=-1, user_id=2), GetUpdates(timeout=30)):
            with self.subTest(method=type(method).__name__):
                clock = Mock(return_value=0.0)

                async def sleep(delay, clock=clock):
                    clock.return_value += delay

                request = AsyncMock(
                    side_effect=[TelegramRetryAfter(method, "slow", 2), True]
                )
                with (
                    patch("bot.middlewares.telegram.monotonic", clock),
                    patch("bot.middlewares.telegram.asyncio.sleep", side_effect=sleep),
                ):
                    self.assertTrue(await TelegramRateLimit()(request, None, method))
                self.assertGreaterEqual(clock.return_value, 2)
                self.assertEqual(request.await_count, 2)

    async def test_nearly_expired_ban_is_never_sent_as_permanent(self):
        request = AsyncMock()
        method = BanChatMember(chat_id=-1, user_id=2, until_date=int(time()) + 25)
        with self.assertRaises(TimedActionPast):
            await TelegramRateLimit()(request, None, method)
        request.assert_not_awaited()


class MusicTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_finds_exact_and_partial_matches(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "Other Artist - Different Song.mp3").write_bytes(b"audio-a")
            (root / "Artist Name - Song Title.m4a").write_bytes(b"audio-b")
            music = MusicSearch(root)

            exact = await music.search("Song Title", 1)
            self.assertEqual(exact.artist, "Artist Name")
            self.assertEqual(exact.title, "Song Title")
            self.assertEqual(exact.path.suffix, ".m4a")
            self.assertIsNone(await music.search("missing", 3))
            partial = await music.search("Artist Name", 2)
            self.assertEqual(partial.artist, "Artist Name")

    async def test_search_skips_unsupported_and_empty_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "cover.jpg").write_bytes(b"image")
            (root / "empty.mp3").write_bytes(b"")
            music = MusicSearch(root)
            with self.assertRaises(Problem):
                await music.search("empty", 1)
            self.assertIsNone(await music.search("cover", 2))

    async def test_catalogue_search_skips_unplayable_hits_and_downloads_audio(self):
        class FakeContent:
            async def iter_chunked(self, size):
                yield b"preview-"
                yield b"audio"

        class FakeResponse:
            status = 200

            def __init__(self, data=None):
                self.data = data or {}
                self.content = FakeContent()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            def raise_for_status(self):
                return None

            async def json(self, content_type=None):
                return self.data

        class FakeSession:
            def __init__(self):
                self.search_params = None

            def get(self, url, params=None, **kwargs):
                if url.endswith("/search"):
                    self.search_params = params
                    return FakeResponse({"results": [
                        {"trackName": "No preview", "artistName": "Artist"},
                        {
                            "trackName": "Playable Song",
                            "artistName": "Artist",
                            "previewUrl": "https://audio-ssl.itunes.apple.com/sample.m4a",
                        },
                    ]})
                return FakeResponse()

        with tempfile.TemporaryDirectory() as folder:
            session = FakeSession()
            music = MusicSearch(Path(folder), session)
            track = await music.search("Playable Song", 91)
            self.assertIsNotNone(track)
            self.assertEqual(track.title, "Playable Song")
            self.assertEqual(session.search_params["limit"], 50)
            self.assertEqual(await music.download_preview(track), b"preview-audio")

    def test_normalization_and_artist_title_parsing(self):
        self.assertEqual(normalize_name("Ёлка — Песня!"), "елка песня")
        track = track_details(Path("Artist - Song.m4a"))
        self.assertEqual((track.artist, track.title), ("Artist", "Song"))
        em_dash = track_details(Path("Artist — Another Song.mp3"))
        self.assertEqual((em_dash.artist, em_dash.title), ("Artist", "Another Song"))

    def test_catalogue_parser_skips_entries_without_playable_preview(self):
        self.assertIsNone(parse_track({"trackName": "No preview", "artistName": "Artist"}))
        track = parse_track({
            "trackName": "Playable Song",
            "artistName": "Artist",
            "previewUrl": "https://audio-ssl.itunes.apple.com/sample.m4a",
        })
        self.assertIsNotNone(track)
        self.assertEqual((track.artist, track.title), ("Artist", "Playable Song"))
        self.assertIsNone(parse_track({
            "trackName": "Unsafe URL",
            "artistName": "Artist",
            "previewUrl": "https://not-apple.example/audio.m4a",
        }))


class ConversationTests(unittest.TestCase):
    def test_common_situations_have_contextual_responses(self):
        for message, category in (
            ("Привет!", "greeting"),
            ("Как дела?", "how"),
            ("Спасибо", "thanks"),
            ("Мне грустно", "mood"),
            ("Скучно", "bored"),
            ("Помоги с физикой", "study"),
            ("Посоветуй музыку", "music"),
            ("Пока", "farewell"),
        ):
            with self.subTest(message=message):
                response = chat_reply(message)
                self.assertIn(response, PHRASES[category])
