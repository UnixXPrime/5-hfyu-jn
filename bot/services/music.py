"""Search local audio files first, then fall back to playable catalogue previews."""

import asyncio
import re
import unicodedata
from collections import OrderedDict, deque
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

import aiohttp

from bot.services.access import Problem

ITUNES_URL = "https://itunes.apple.com/search"
SUPPORTED_AUDIO = {".mp3", ".m4a"}
MAX_AUDIO_SIZE = 50_000_000
MAX_PREVIEW_SIZE = 10_000_000


@dataclass(frozen=True, slots=True)
class Track:
    artist: str
    title: str
    path: Path | None = None
    preview: str | None = None

    @property
    def is_local_file(self) -> bool:
        return self.path is not None


def normalize_name(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    return " ".join(re.findall(r"[\w]+", value, flags=re.UNICODE))


def track_details(path: Path) -> Track:
    stem = path.stem.strip()
    match = re.match(r"^(.+?)\s[-–—]\s(.+)$", stem)
    if match:
        artist, title = match.groups()
    else:
        artist, title = "", stem
    return Track(artist[:128], title[:128], path=path)


def provider_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or parsed.password is not None
            or not (host == "apple.com" or host.endswith(".apple.com")
                    or host == "mzstatic.com" or host.endswith(".mzstatic.com"))
        ):
            return None
    except ValueError:
        return None
    return value


class MusicSearch:
    """Find full MP3/M4A files locally or fetch an available catalogue preview."""

    def __init__(self, music_dir: Path, session: aiohttp.ClientSession | None = None,
                 country: str = "US"):
        self.music_dir = music_dir
        self.music_dir.mkdir(parents=True, exist_ok=True)
        self.session = session
        self.country = country
        self.user_calls: OrderedDict[int, float] = OrderedDict()
        self.api_calls: deque[float] = deque()
        self.cache: OrderedDict[str, tuple[float, Track | None]] = OrderedDict()
        self.blocked_until = 0.0

    async def search(self, query: str, user_id: int) -> Track | None:
        now = monotonic()
        if now - self.user_calls.get(user_id, -1000.0) < 2:
            raise Problem(
                "Не так быстро — подожди пару секунд.",
                "Slow down and try again in a couple of seconds.",
            )
        self.user_calls[user_id] = now
        self.user_calls.move_to_end(user_id)
        if len(self.user_calls) > 2048:
            self.user_calls.popitem(last=False)

        wanted = normalize_name(query)
        if not wanted:
            raise Problem("Напиши название песни или исполнителя.", "Enter a song or artist name.")

        local = await asyncio.to_thread(self._find_local, wanted)
        if local is not None:
            return local
        return await self._search_catalogue(query, user_id)

    def _find_local(self, wanted: str) -> Track | None:
        files = self._list_audio_files()
        if not files:
            return None

        query_tokens = wanted.split()
        scored: list[tuple[int, str, Path]] = []
        for path in files:
            candidate = normalize_name(path.stem)
            if not candidate:
                continue
            candidate_tokens = candidate.split()
            if candidate == wanted:
                score = 1000
            elif candidate.startswith(wanted):
                score = 900
            elif wanted in candidate:
                score = 850
            elif all(token in candidate_tokens for token in query_tokens):
                score = 800 + len(query_tokens)
            elif all(token in candidate for token in query_tokens):
                score = 700 + len(query_tokens)
            else:
                continue
            scored.append((score, candidate, path))

        if not scored:
            return None
        scored.sort(key=lambda item: (-item[0], item[1]))
        selected = scored[0][2]
        try:
            size = selected.stat().st_size
        except OSError as exc:
            raise Problem("Не удалось прочитать музыкальный файл.", "Could not read the music file.") from exc
        if size <= 0:
            raise Problem("Этот аудиофайл пустой.", "This audio file is empty.")
        if size > MAX_AUDIO_SIZE:
            raise Problem(
                "Файл больше лимита Telegram для отправки ботом (50 МБ).",
                "The file exceeds the 50 MB Telegram bot upload limit.",
            )
        return track_details(selected)

    async def _search_catalogue(self, query: str, user_id: int) -> Track | None:
        if self.session is None:
            return None

        now = monotonic()
        key = " ".join(query.casefold().split())
        cached = self.cache.get(key)
        if cached is not None and cached[0] > now:
            self.cache.move_to_end(key)
            return cached[1]

        while self.api_calls and self.api_calls[0] <= now - 60:
            self.api_calls.popleft()
        if now < self.blocked_until or len(self.api_calls) >= 18:
            raise Problem("Поиск музыки временно занят. Попробуй чуть позже.",
                          "Music search is busy. Try again later.")
        self.api_calls.append(now)

        try:
            async with self.session.get(
                ITUNES_URL,
                params={
                    "term": query,
                    "country": self.country,
                    "media": "music",
                    "entity": "song",
                    # Apple's first results sometimes have no preview. Check a wider page.
                    "limit": 50,
                },
            ) as response:
                if response.status == 429:
                    self.blocked_until = monotonic() + 60
                    raise Problem("Каталог музыки просит подождать. Попробуй позже.",
                                  "The music catalogue is rate-limited. Try again later.")
                response.raise_for_status()
                data = await response.json(content_type=None)
            if not isinstance(data, dict):
                raise TypeError("Invalid music catalogue response")
            results = data.get("results", [])
            if not isinstance(results, list):
                raise TypeError("Invalid music search results")
        except Problem:
            raise
        except (aiohttp.ClientError, TimeoutError, KeyError, TypeError, ValueError) as exc:
            raise Problem("Каталог музыки временно недоступен.",
                          "The music catalogue is temporarily unavailable.") from exc

        # Scan all returned tracks; don't stop at the first result if it has no preview.
        track = next(
            (found for item in results if (found := parse_track(item)) is not None),
            None,
        )
        self.cache[key] = (monotonic() + 600, track)
        self.cache.move_to_end(key)
        if len(self.cache) > 128:
            self.cache.popitem(last=False)
        return track

    async def download_preview(self, track: Track) -> bytes:
        if self.session is None or not provider_url(track.preview):
            raise Problem("Для этой песни нет доступного аудиофрагмента.",
                          "This track has no available audio preview.")
        try:
            async with self.session.get(track.preview, allow_redirects=False) as response:
                response.raise_for_status()
                if response.status != 200:
                    raise Problem("Недоступный аудиофрагмент.", "Audio preview unavailable.")
                buffer = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    buffer.extend(chunk)
                    if len(buffer) > MAX_PREVIEW_SIZE:
                        raise Problem("Аудиофрагмент слишком большой.", "Audio preview too large.")
                data = bytes(buffer)
            if not data or len(data) > MAX_PREVIEW_SIZE:
                raise Problem("Аудиофрагмент пустой или слишком большой.",
                              "The audio preview is empty or too large.")
            return data
        except Problem:
            raise
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise Problem("Не удалось загрузить аудиофрагмент. Попробуй ещё раз.",
                          "Could not download the audio preview. Try again.") from exc

    def _list_audio_files(self) -> list[Path]:
        try:
            return sorted(
                (path for path in self.music_dir.rglob("*")
                 if path.is_file() and not path.is_symlink()
                 and path.resolve().is_relative_to(self.music_dir.resolve())
                 and path.suffix.casefold() in SUPPORTED_AUDIO),
                key=lambda path: path.name.casefold(),
            )
        except OSError as exc:
            raise Problem("Не удалось открыть папку с музыкой.",
                          "Could not open the music library folder.") from exc


def parse_track(item: object) -> Track | None:
    if not isinstance(item, dict):
        return None
    preview = provider_url(item.get("previewUrl"))
    title, artist = item.get("trackName"), item.get("artistName")
    if (
        not preview
        or not isinstance(title, str)
        or not isinstance(artist, str)
        or not title.strip()
        or not artist.strip()
    ):
        return None
    return Track(artist[:128], title[:128], preview=preview)
