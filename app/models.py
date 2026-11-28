"""Pydantic request schemas for kiosk declarations and copy releases."""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .templates import (
    TemplateError,
    extract_placeholders,
    normalize_language,
    validate_page_key,
    validate_param_name,
)

MODEL_KEY_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
MAX_TEXT_LENGTH = 4000
MAX_PAGES = 100


def _normalize_language_list(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        lang = normalize_language(value)
        if lang not in result:
            result.append(lang)
    return result


class ModelDeclaration(BaseModel):
    """A kiosk model's guaranteed capabilities.

    ``page_params`` declares, per page, the named parameters the model can
    supply.  A page omitted from ``page_params`` supplies no parameters.
    """

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "key": "kiosk-2024",
                "name": "2024 款自助机",
                "required_languages": ["zh", "en", "ja"],
                "page_params": {
                    "welcome": ["visitor_name", "member_id"],
                    "tickets": ["visit_date", "ticket_type", "group_size"],
                    "visit": ["exhibit_name", "floor"],
                    "shop": [],
                },
            }
        },
    )

    key: str = Field(min_length=1, max_length=64, description="机型标识（小写）")
    name: str = Field(min_length=1, max_length=120, description="机型显示名")
    required_languages: list[str] = Field(
        min_length=1,
        description="该机型必须支持的语种（作为目标语种时会逐一校验）",
    )
    page_params: dict[str, list[str]] = Field(
        default_factory=dict,
        description="每页保证能提供的命名参数",
    )

    @field_validator("key")
    @classmethod
    def _validate_key(cls, value: str) -> str:
        key = value.strip().lower()
        if not MODEL_KEY_RE.fullmatch(key):
            raise ValueError(
                f"model key {value!r} must match {MODEL_KEY_RE.pattern}"
            )
        return key

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError("model name must not be blank")
        return name

    @field_validator("required_languages")
    @classmethod
    def _validate_languages(cls, values: list[str]) -> list[str]:
        return _normalize_language_list(values)

    @field_validator("page_params")
    @classmethod
    def _validate_page_params(
        cls, values: dict[str, list[str]]
    ) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        for page, params in values.items():
            validate_page_key(page)
            unique: list[str] = []
            for param in params:
                validate_param_name(param)
                if param not in unique:
                    unique.append(param)
            result[page] = unique
        return result


class CopySubmission(BaseModel):
    """A complete copy release submitted by a librarian.

    * ``pages`` is the ordered workflow for the release.
    * ``fallback_order`` maps a target language to the candidate languages
      tried after the target itself.
    * ``copy`` maps page -> language -> text template.  Every declared page
      must have at least one language.
    """

    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        json_schema_extra={
            "example": {
                "pages": ["welcome", "tickets", "visit", "shop"],
                "fallback_order": {
                    "zh": ["en"],
                    "en": ["zh"],
                    "fr": ["en", "zh"],
                    "ja": ["en", "zh"],
                },
                "copy": {
                    "welcome": {
                        "zh": "欢迎，{visitor_name}！",
                        "en": "Welcome, {visitor_name}!",
                        "ja": "ようこそ、{visitor_name} 様！",
                    },
                    "tickets": {
                        "zh": "您预约的 {ticket_type} 票，参观日期 {visit_date}。",
                        "en": "Your {ticket_type} ticket for {visit_date}.",
                        "ja": "{visit_date} の {ticket_type} チケットです。",
                    },
                    "visit": {
                        "zh": "今日展览：{exhibit_name}。",
                        "en": "Today's exhibition: {exhibit_name}.",
                        "ja": "本日の展覧会：{exhibit_name}。",
                    },
                    "shop": {
                        "zh": "文创商店在前厅东侧。",
                        "en": "The museum shop is east of the main hall.",
                        "ja": "ミュージアムショップはメインホールの東側です。",
                    },
                },
                "note": "补充日文 visit/shop 文案",
            }
        },
    )

    pages: list[str] = Field(
        min_length=1,
        max_length=MAX_PAGES,
        description="办事流程的有序页面列表",
    )
    fallback_order: dict[str, list[str]] = Field(
        default_factory=dict,
        description="目标语种 -> 候补语种顺序（目标语种本身总会被最先尝试）",
    )
    copy_text: dict[str, dict[str, str]] = Field(
        alias="copy",
        description="页面 -> 语种 -> 文案；须覆盖全部页面，每页至少一个语种",
    )
    note: str | None = Field(default=None, max_length=500)

    @field_validator("pages")
    @classmethod
    def _validate_pages(cls, values: list[str]) -> list[str]:
        result: list[str] = []
        seen: set[str] = set()
        for page in values:
            validate_page_key(page)
            if page in seen:
                raise ValueError(f"duplicate page {page!r}")
            seen.add(page)
            result.append(page)
        return result

    @field_validator("fallback_order")
    @classmethod
    def _validate_fallback_order(
        cls, values: dict[str, list[str]]
    ) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        for target, candidates in values.items():
            lang = normalize_language(target, field="fallback target")
            if lang in result:
                raise ValueError(f"duplicate fallback target {lang!r}")
            result[lang] = _normalize_language_list(candidates)
        return result

    @field_validator("copy_text")
    @classmethod
    def _validate_copy(
        cls, values: dict[str, dict[str, str]]
    ) -> dict[str, dict[str, str]]:
        if not values:
            raise ValueError("copy must not be empty")
        result: dict[str, dict[str, str]] = {}
        for page, by_language in values.items():
            validate_page_key(page)
            if not by_language:
                raise ValueError(f"page {page!r} has no copy")
            normalized: dict[str, str] = {}
            for raw_lang, text in by_language.items():
                lang = normalize_language(raw_lang)
                if lang in normalized:
                    raise ValueError(
                        f"page {page!r} declares language {lang!r} twice"
                    )
                if not isinstance(text, str) or not text.strip():
                    raise ValueError(
                        f"copy for page {page!r}, language {lang!r} is blank"
                    )
                if len(text) > MAX_TEXT_LENGTH:
                    raise ValueError(
                        f"copy for page {page!r}, language {lang!r} exceeds "
                        f"{MAX_TEXT_LENGTH} characters"
                    )
                try:
                    extract_placeholders(text)
                except TemplateError as exc:
                    raise ValueError(
                        f"page {page!r}, language {lang!r}: {exc}"
                    ) from exc
                normalized[lang] = text
            result[page] = normalized
        return result

    @field_validator("note")
    @classmethod
    def _validate_note(cls, value: str | None) -> str | None:
        if value is None:
            return None
        note = value.strip()
        return note or None

    @model_validator(mode="after")
    def _pages_match_copy(self) -> "CopySubmission":
        declared = set(self.pages)
        copied = set(self.copy_text)
        if extra := sorted(copied - declared):
            raise ValueError(f"copy contains undeclared pages: {extra}")
        if missing := [page for page in self.pages if page not in copied]:
            raise ValueError(f"pages without any copy: {missing}")
        return self
