from django.utils.dateparse import parse_date

MAX_DB_INT16 = 32_767
MAX_DB_INT32 = 2_147_483_647
MAX_DB_INT64 = 9_223_372_036_854_775_807
MAX_DB_INT64_DIGITS = 19
COLLECTION_CURATOR_NOTE_MAX_LENGTH = 1000


def parse_ascii_int(value, *, min_value=0, max_value=MAX_DB_INT64):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if min_value <= value <= max_value else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > MAX_DB_INT64_DIGITS:
        return None
    if not (text.isascii() and text.isdigit()):
        return None
    parsed = int(text)
    if not (min_value <= parsed <= max_value):
        return None
    return parsed


def strip_nul(value: str | None) -> str:
    return (value or "").replace("\x00", "")


def parse_safe_date(raw_value):
    if not isinstance(raw_value, str):
        return None
    text = raw_value.strip()
    if not text:
        return None
    try:
        return parse_date(text)
    except ValueError:
        return None
