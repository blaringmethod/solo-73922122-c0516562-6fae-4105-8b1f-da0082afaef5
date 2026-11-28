"""Language-candidate resolution for a kiosk model against a copy release."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence

from .templates import TemplateError, extract_placeholders


@dataclass(frozen=True)
class CandidateResult:
    """Why one candidate language can (or cannot) serve the whole workflow."""

    language: str
    problems: tuple[str, ...] = ()

    @property
    def suitable(self) -> bool:
        return not self.problems

    def as_dict(self) -> dict:
        return {
            "language": self.language,
            "suitable": self.suitable,
            "problems": list(self.problems),
        }


@dataclass(frozen=True)
class Resolution:
    """The outcome of trying a target language and its fallback chain."""

    target_language: str
    resolved_language: str | None
    candidates: tuple[CandidateResult, ...]

    @property
    def fallback_used(self) -> bool:
        return (
            self.resolved_language is not None
            and self.resolved_language != self.target_language
        )

    def as_dict(self) -> dict:
        return {
            "requested_language": self.target_language,
            "language": self.resolved_language,
            "fallback_used": self.fallback_used,
            "candidates": [candidate.as_dict() for candidate in self.candidates],
        }


def candidate_chain(
    target_language: str,
    fallback_order: Mapping[str, Sequence[str]],
) -> tuple[str, ...]:
    """Target language first, then its declared fallbacks, de-duplicated."""
    chain: list[str] = []
    for language in (target_language, *fallback_order.get(target_language, ())):
        if language not in chain:
            chain.append(language)
    return tuple(chain)


def _page_problems(
    pages: Sequence[str],
    copy: Mapping[str, Mapping[str, str]],
    page_params: Mapping[str, Sequence[str]],
    language: str,
) -> list[str]:
    problems: list[str] = []
    for index, page in enumerate(pages, start=1):
        page_copy = copy.get(page, {})
        if language not in page_copy:
            problems.append(f"第 {index} 页「{page}」缺少 {language} 文案")
            continue
        text = page_copy[language]
        try:
            placeholders = extract_placeholders(text)
        except TemplateError as exc:
            problems.append(f"第 {index} 页「{page}」的 {language} 文案模板无效：{exc}")
            continue
        available = set(page_params.get(page, ()))
        missing = [name for name in placeholders if name not in available]
        if missing:
            problems.append(
                f"第 {index} 页「{page}」的 {language} 文案需要机型未申报的参数："
                + "、".join(missing)
            )
    return problems


def resolve_language(
    *,
    pages: Sequence[str],
    copy: Mapping[str, Mapping[str, str]],
    fallback_order: Mapping[str, Sequence[str]],
    page_params: Mapping[str, Sequence[str]],
    target_language: str,
) -> Resolution:
    """Pick the first candidate whose copy is complete and fillable.

    A candidate is suitable only when *every* page has copy in that language
    and every placeholder it uses is declared by the model for that page.
    """
    results: list[CandidateResult] = []
    for language in candidate_chain(target_language, fallback_order):
        problems = tuple(
            _page_problems(pages, copy, page_params, language)
        )
        results.append(CandidateResult(language=language, problems=problems))
        if not problems:
            return Resolution(
                target_language=target_language,
                resolved_language=language,
                candidates=tuple(results),
            )
    return Resolution(
        target_language=target_language,
        resolved_language=None,
        candidates=tuple(results),
    )


def unresolved_languages(
    *,
    languages: Iterable[str],
    pages: Sequence[str],
    copy: Mapping[str, Mapping[str, str]],
    fallback_order: Mapping[str, Sequence[str]],
    page_params: Mapping[str, Sequence[str]],
) -> tuple[Resolution, ...]:
    """Return resolutions only for languages that cannot be served."""
    failures: list[Resolution] = []
    for language in languages:
        resolution = resolve_language(
            pages=pages,
            copy=copy,
            fallback_order=fallback_order,
            page_params=page_params,
            target_language=language,
        )
        if resolution.resolved_language is None:
            failures.append(resolution)
    return tuple(failures)
