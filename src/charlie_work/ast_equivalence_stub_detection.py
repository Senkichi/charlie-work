from __future__ import annotations


def _mask_string_literals(s: str) -> str:
    out = list(s)
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "'" or ch == '"':
            quote = ch
            i += 1
            while i < n:
                c = s[i]
                if c == "\\":
                    out[i] = " "
                    if i + 1 < n:
                        out[i + 1] = " "
                        i += 2
                    else:
                        i += 1
                    continue
                if c == quote:
                    i += 1
                    break
                out[i] = " "
                i += 1
            continue
        i += 1
    return "".join(out)


def _has_top_level_comma(s: str) -> bool:
    masked = _mask_string_literals(s)
    depth = 0
    for ch in masked:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif ch == "," and depth == 0:
            return True
    return False


def _is_trivial_stub_dump(dump: str) -> bool:
    masked = _mask_string_literals(dump)
    marker = "body=["
    idx = masked.find(marker)
    if idx < 0:
        return False
    start = idx + len(marker)
    depth = 1
    i = start
    while i < len(masked) and depth > 0:
        ch = masked[i]
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        i += 1
    if depth != 0:
        return False
    body = dump[start : i - 1]
    if _has_top_level_comma(body):
        return False
    if body == "Pass()":
        return True
    if body == "Expr(value=Constant(value=Ellipsis))":
        return True
    return (body.startswith("Expr(value=Constant(value='") and body.endswith("'))")) or (
        body.startswith('Expr(value=Constant(value="') and body.endswith('"))')
    )
