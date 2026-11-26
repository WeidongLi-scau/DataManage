MAX_DB_INT64 = 9_223_372_036_854_775_807
MAX_DB_INT64_DIGITS = 19


def parse_ascii_int(value, *, max_value=MAX_DB_INT64):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= max_value else None
    text = (value if isinstance(value, str) else str(value)).strip()
    if not text or len(text) > MAX_DB_INT64_DIGITS:
        return None
    if not (text.isascii() and text.isdigit()):
        return None
    parsed = int(text)
    if parsed > max_value:
        return None
    return parsed
