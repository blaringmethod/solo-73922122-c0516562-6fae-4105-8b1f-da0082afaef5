"""Validation helpers for page keys, language tags and copy templates."""

from __future__ import annotations

import re
from string import Formatter

PAGE_KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
PARAM_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
LANG_TAG_RE = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*\Z")


class TemplateError(ValueError):
    """Raised when a copy template cannot be parsed or is ambiguous."""


def normalize_language(value: str, *, field: str = "language") -> str:
    """Return a normalized (lower-case) language tag or raise ValueError."""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    lang = value.strip().lower()
    if not LANG_TAG_RE.fullmatch(lang):
        raise ValueError(f"{field} {value!r} is not a valid language tag")
    return lang


def validate_page_key(value: str, *, field: str = "page") -> str:
    if not isinstance(value, str) or not PAGE_KEY_RE.fullmatch(value):
        raise ValueError(
            f"{field} {value!r} must match {PAGE_KEY_RE.pattern}"
        )
    return value


def validate_param_name(value: str, *, field: str = "parameter") -> str:
    if not isinstance(value, str) or not PARAM_NAME_RE.fullmatch(value):
        raise ValueError(
            f"{field} {value!r} must match {PARAM_NAME_RE.pattern}"
        )
    return value


def extract_placeholders(text: str) -> list[str]:
    """Return the named placeholders in *text*, in first-seen order.

    Only simple ``{name}`` placeholders are supported. Positional fields,
    attribute/index access, conversions and format specs are rejected so a
    typo cannot silently produce copy that the kiosk cannot fill.
    Braces can be escaped as ``{{`` and ``}}``.
    """
    if not isinstance(text, str):
        raise TemplateError("copy text must be a string")
    names: list[str] = []
    try:
        for _literal, field_name, format_spec, conversion in Formatter().parse(text):
            if field_name is None:
                continue
            if conversion is not None:
                raise TemplateError(
                    f"placeholder {{{field_name}!{conversion}}} uses a conversion; "
                    "only simple {name} placeholders are allowed"
                )
            if format_spec:
                raise TemplateError(
                    f"placeholder {{{field_name}:{format_spec}}} uses a format spec; "
                    "only simple {name} placeholders are allowed"
                )
            if not PARAM_NAME_RE.fullmatch(field_name):
                raise TemplateError(
                    f"placeholder {{{field_name}}} is not a simple named parameter"
                )
            if field_name not in names:
                names.append(field_name)
    except ValueError as exc:  # Formatter.parse raises ValueError for stray braces
        if isinstance(exc, TemplateError):
            raise
        raise TemplateError(f"malformed copy template: {exc}") from exc
    return names
