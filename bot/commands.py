import re
from dataclasses import dataclass

from bot.models import MAX_DURATION

ALIASES = {
    "мут": "mute",
    "анмут": "unmute",
    "бан": "ban",
    "разбан": "unban",
    "варн": "warn",
    "снять варн": "unwarn",
    "кик": "kick",
    "варны": "warns",
    "очистить": "purge",
    "помощь": "help",
    "антиспам": "antispam",
    "музыка": "music",
    "бот": "chat",
    "поговорить": "chat",
    "поболтать": "chat",
    "болтать": "chat",
    "общение": "chat",
    "разговор": "chat",
    "chat": "chat",
    "огонек": "streak",
    "огоньки": "streaks",
    "ссылки": "links",
    "приветствие": "welcome",
    "история": "history",
    "наказания": "punishments",
    "статистика": "stats",
    "настройки": "settings",
}
ALIASES.update({name: name for name in tuple(ALIASES.values())})
UNIT_SECONDS = {
    "с": 1,
    "сек": 1,
    "секунда": 1,
    "секунд": 1,
    "секунды": 1,
    "s": 1,
    "sec": 1,
    "second": 1,
    "seconds": 1,
    "м": 60,
    "мин": 60,
    "минута": 60,
    "минут": 60,
    "минуты": 60,
    "m": 60,
    "min": 60,
    "minute": 60,
    "minutes": 60,
    "ч": 3600,
    "час": 3600,
    "часа": 3600,
    "часов": 3600,
    "h": 3600,
    "hr": 3600,
    "hour": 3600,
    "hours": 3600,
    "д": 86400,
    "дн": 86400,
    "день": 86400,
    "дня": 86400,
    "дней": 86400,
    "d": 86400,
    "day": 86400,
    "days": 86400,
    "н": 604800,
    "нед": 604800,
    "неделя": 604800,
    "недели": 604800,
    "недель": 604800,
    "w": 604800,
    "week": 604800,
    "weeks": 604800,
}
PERMANENT = {"навсегда", "навечно", "постоянно", "perm", "permanent", "forever"}
SWITCHES = {"вкл": True, "on": True, "выкл": False, "off": False}
MAX_ID = 2**52 - 1


class UsageError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Command:
    name: str
    args: str


@dataclass(frozen=True, slots=True)
class Target:
    user_id: int
    reason: str
    warn_id: int | None = None


def normalized(text: str) -> str:
    return text.casefold().replace("ё", "е")


def take_word(text: str) -> tuple[str, str]:
    parts = text.split(maxsplit=1)
    if not parts:
        return "", ""
    return parts[0], parts[1] if len(parts) == 2 else ""


def parse_command(text: str | None) -> Command | None:
    if not text or not text.startswith("!"):
        return None
    word, args = take_word(text[1:])
    name = normalized(word)
    if name == "снять":
        second, args = take_word(args)
        name = f"{name} {normalized(second)}"
    return Command(ALIASES.get(name, ""), args)


def bounded_int(text: str, minimum: int, maximum: int) -> int:
    if not re.fullmatch(r"[0-9]{1,16}", text):
        raise UsageError
    value = int(text)
    if not minimum <= value <= maximum:
        raise UsageError
    return value


def parse_duration(
    text: str, *, allow_permanent: bool = True
) -> tuple[int | None, str]:
    """Read common human duration formats and return (seconds, remaining args).

    Accepted examples: `м 30`, `30м`, `30 мин`, `2ч 30м`, `7д`, `1w`,
    and `навсегда` or `forever`. The remaining text is left for target ID and reason parsing.
    """
    parts = text.split()
    if not parts:
        raise UsageError
    first = normalized(parts[0])
    if allow_permanent and first in PERMANENT:
        return None, " ".join(parts[1:])

    total = 0
    consumed = 0
    # Each duration component can be written either amount+unit or unit+amount.
    while consumed < len(parts):
        token = normalized(parts[consumed])
        compact = re.fullmatch(r"([0-9]{1,8})([а-я]+|[a-z]+)", token)
        reverse_compact = re.fullmatch(r"([а-я]+|[a-z]+)([0-9]{1,8})", token)
        amount_text = unit = None
        used = 1
        if compact:
            amount_text, unit = compact.groups()
        elif reverse_compact:
            unit, amount_text = reverse_compact.groups()
        elif token in UNIT_SECONDS:
            if consumed + 1 >= len(parts) or not re.fullmatch(r"[0-9]{1,8}", parts[consumed + 1]):
                if consumed == 0:
                    raise UsageError
                break
            unit = token
            amount_text = parts[consumed + 1]
            used = 2
        elif re.fullmatch(r"[0-9]{1,8}", token) and consumed + 1 < len(parts):
            next_token = normalized(parts[consumed + 1])
            if next_token in UNIT_SECONDS:
                amount_text, unit = token, next_token
                used = 2
            else:
                if consumed == 0:
                    raise UsageError
                break
        else:
            if consumed == 0:
                raise UsageError
            break

        seconds_per_unit = UNIT_SECONDS.get(unit)
        if seconds_per_unit is None:
            if consumed == 0:
                raise UsageError
            break
        amount = bounded_int(amount_text, 1, MAX_DURATION // seconds_per_unit)
        total += amount * seconds_per_unit
        if total > MAX_DURATION:
            raise UsageError
        consumed += used

    # Telegram treats very short restriction dates as permanent; keep a one-minute minimum.
    if consumed == 0 or total < 60:
        raise UsageError
    return total, " ".join(parts[consumed:])


def parse_target(
    text: str,
    reply_id: int | None,
    *,
    default_id: int | None = None,
    allow_warn_id: bool = False,
    allow_reason: bool = True,
) -> Target:
    raw, rest = take_word(text)
    user_id = reply_id or default_id
    if re.fullmatch(r"[+-]?[0-9]+", raw) or raw.casefold().startswith("id="):
        user_id = bounded_int(
            raw[3:] if raw.casefold().startswith("id=") else raw, 1, MAX_ID
        )
        text = rest
    if user_id is None:
        raise UsageError

    warn_id = None
    raw, rest = take_word(text)
    if allow_warn_id and raw.startswith("#"):
        warn_id = bounded_int(raw[1:], 1, MAX_ID)
        text = rest
    if allow_reason:
        raw, rest = take_word(text)
        if raw == "--":
            text = rest
    if text and not allow_reason:
        raise UsageError
    return Target(user_id, text[:240], warn_id)


def parse_switch(text: str) -> bool:
    try:
        return SWITCHES[normalized(text)]
    except KeyError:
        raise UsageError from None
