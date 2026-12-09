FORMAT_CONTROLS = (*range(0x202A, 0x202F), *range(0x2066, 0x206A), 0x2028, 0x2029)
CONTROL_ESCAPES = (
    {code: f"\\x{code:02x}" for code in (*range(0x20), *range(0x7F, 0xA0))}
    | {code: f"\\u{code:04x}" for code in FORMAT_CONTROLS}
    | {ord("\n"): "\\n", ord("\r"): "\\r", ord("\t"): "\\t"}
)
KEPT = frozenset({ord("\n"), ord("\t")})
VISIBLE_ESCAPES = {code: escape for code, escape in CONTROL_ESCAPES.items() if code not in KEPT}


def one_line(text: str) -> str:
    return text.translate(CONTROL_ESCAPES)


def visible(text: str) -> str:
    return text.translate(VISIBLE_ESCAPES)


THREAD_SUBJECT_LIMIT = 60


def thread_subject(body: str) -> str | None:
    lines = body.strip().splitlines()
    return cut(lines[0], THREAD_SUBJECT_LIMIT) if lines else None


def quoted(text: str, limit: int) -> str:
    escaped = cut(text, limit).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{one_line(escaped)}"'


def shortened(text: str, limit: int) -> str:
    return cut(one_line(text), limit)


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"
