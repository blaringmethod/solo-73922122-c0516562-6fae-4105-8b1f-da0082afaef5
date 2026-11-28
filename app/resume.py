"""Resume codes and takeover checks for multi-terminal kiosk sessions."""

from __future__ import annotations

import re
import secrets
from typing import Any, Mapping, Sequence

from .templates import extract_placeholders

# Unambiguous alphabet: no 0/O/1/I, so a visitor can read the code aloud.
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 8
CODE_RE = re.compile(rf"[{CODE_ALPHABET}]{{{CODE_LENGTH}}}\Z")
_SEPARATORS_RE = re.compile(r"[\s-]+")


class InvalidResumeCode(ValueError):
    """A resume code does not have the expected shape."""


def normalize_resume_code(value: str) -> str:
    """Return the canonical upper-case resume code.

    Visitors may type the code with spaces or hyphens (``ABCD-EFGH``); those
    separators do not change which session is meant.
    """
    if not isinstance(value, str):
        raise InvalidResumeCode("续办码必须是字符串")
    compact = _SEPARATORS_RE.sub("", value).upper()
    if not CODE_RE.fullmatch(compact):
        raise InvalidResumeCode(
            f"续办码 {value!r} 格式无效；应为 {CODE_LENGTH} 位字母数字，"
            f"可用字符为 {CODE_ALPHABET}"
        )
    return compact


def generate_resume_code() -> str:
    """Create one unguessable resume code."""
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def unconfirmed_parameter_gaps(
    *,
    pages: Sequence[str],
    copy: Mapping[str, Mapping[str, str]],
    language: str,
    page_params: Mapping[str, Sequence[str]],
    confirmed_pages: Sequence[str],
) -> list[dict[str, Any]]:
    """List unconfirmed pages whose copy the takeover model cannot fill.

    The check is deliberately limited to pages the visitor has not confirmed
    yet: copy that was already displayed on the original machine does not need
    to be serviceable on the new one.  Each entry names the page and the
    parameters missing from the takeover model's declaration.
    """
    confirmed = set(confirmed_pages)
    gaps: list[dict[str, Any]] = []
    for index, page in enumerate(pages, start=1):
        if page in confirmed:
            continue
        text = copy.get(page, {}).get(language)
        if text is None:
            gaps.append(
                {
                    "page": page,
                    "index": index,
                    "missing_parameters": [],
                    "problem": f"缺少 {language} 文案",
                }
            )
            continue
        placeholders = extract_placeholders(text)
        available = set(page_params.get(page, ()))
        missing = [name for name in placeholders if name not in available]
        if missing:
            gaps.append(
                {
                    "page": page,
                    "index": index,
                    "missing_parameters": missing,
                }
            )
    return gaps
