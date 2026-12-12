"""Fill {{ name }} placeholders in template text."""

from __future__ import annotations

import re

from simplan.study import StudyError

PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def fmt(v) -> str:
    if isinstance(v, float):
        return f"{v:.12g}"
    return str(v)


def placeholders(text: str) -> set:
    return set(PLACEHOLDER.findall(text))


def render(text: str, values: dict, where: str) -> str:
    missing = sorted(placeholders(text) - set(values))
    if missing:
        raise StudyError(f"{where} uses {{{{ {missing[0]} }}}} but there is no parameter "
                         f"named '{missing[0]}' (parameters: {', '.join(sorted(values))})")
    return PLACEHOLDER.sub(lambda m: fmt(values[m.group(1)]), text)
