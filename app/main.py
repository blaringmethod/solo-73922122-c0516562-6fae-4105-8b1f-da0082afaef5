"""FastAPI application exposing the self-service copy service."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.responses import JSONResponse

from . import __version__
from .models import (
    ConfirmPageRequest,
    CopySubmission,
    ModelDeclaration,
    ResumeSessionRequest,
    StartSessionRequest,
)
from .resume import InvalidResumeCode, normalize_resume_code
from .store import Conflict, NotFound, Store, Unserviceable
from .templates import normalize_language

DEFAULT_DB_PATH = os.environ.get("COPY_DB_PATH", "data/copy.db")


def create_app(db_path: str | Path | None = None) -> FastAPI:
    resolved_path = str(db_path or DEFAULT_DB_PATH)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.store = Store(resolved_path)
        try:
            yield
        finally:
            app.state.store.close()

    app = FastAPI(
        title="展馆自助办事文案 API（含续办换机）",
        version=__version__,
        description=(
            "馆员提交多语种整套办事流程文案；每种机型申报每页保证能提供的"
            "命名参数和须支持的语种。对机型的目标语种，从目标语种起沿候补"
            "顺序找到首个各页齐全、且所有占位符在该机型对应页都能填上的"
            "语种，整套流程使用该语种。\n\n"
            "启用机型和发布新文案都会整批校验：不满足时拒绝写入并说明"
            "不能服务的机型与语种，旧发布版继续生效。\n\n"
            "**续办换机**：`POST /api/sessions` 开办时按原规则取整套文案并"
            "发续办码；终端按顺序确认读完的页（同一页重发只记一次）。访客"
            "凭码可在另一台终端接手一次，接手仍用开办时的版号与实际语种，"
            "判定依据是当时的确认进度与接手机型的申报（须已启用、能填齐"
            "未确认页占位符）。失败不影响原机，两台同时扫码只有一台能接手。"
        ),
        lifespan=lifespan,
    )
    app.state.db_path = resolved_path

    @app.exception_handler(NotFound)
    async def _not_found(_request: Request, exc: NotFound) -> JSONResponse:
        return JSONResponse(
            status_code=404,
            content={"detail": str(exc), "code": "not_found"},
        )

    @app.exception_handler(Unserviceable)
    async def _unserviceable(
        _request: Request, exc: Unserviceable
    ) -> JSONResponse:
        # ``code`` first, details after: the machine-readable error code must
        # not be shadowed by a same-named field inside the details payload.
        return JSONResponse(
            status_code=409,
            content={
                **exc.details,
                "detail": str(exc),
                "code": exc.code,
            },
        )

    @app.exception_handler(Conflict)
    async def _conflict(_request: Request, exc: Conflict) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={**exc.details, "detail": str(exc), "code": exc.code},
        )

    @app.exception_handler(InvalidResumeCode)
    async def _invalid_code(
        _request: Request, exc: InvalidResumeCode
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={"detail": str(exc), "code": "validation_error"},
        )

    router = APIRouter(prefix="/api", tags=["文案服务"])

    def store(request: Request) -> Store:
        return request.app.state.store

    # ------------------------------------------------------------------ meta
    @router.get("/health", summary="健康检查")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    # ---------------------------------------------------------------- models
    @router.get("/models", summary="列出全部机型")
    def list_models(request: Request) -> list[dict[str, Any]]:
        return [model.as_dict() for model in store(request).list_models()]

    @router.get("/models/{key}", summary="查看机型申报")
    def get_model(key: str, request: Request) -> dict[str, Any]:
        return store(request).get_model(key).as_dict()

    @router.put("/models/{key}", summary="申报或修改机型（按 body.key 定位）")
    def upsert_model(
        key: str, declaration: ModelDeclaration, request: Request
    ) -> JSONResponse:
        if declaration.key != key.strip().lower():
            return JSONResponse(
                status_code=422,
                content={
                    "detail": f"路径机型 {key!r} 与 body.key {declaration.key!r} 不一致",
                    "code": "validation_error",
                },
            )
        record, created = store(request).upsert_model(declaration)
        return JSONResponse(
            status_code=201 if created else 200,
            content=record.as_dict(),
        )

    @router.post("/models/{key}/enable", summary="启用机型")
    def enable_model(key: str, request: Request) -> dict[str, Any]:
        record, details = store(request).enable_model(key)
        return {"model": record.as_dict(), **details}

    @router.post("/models/{key}/disable", summary="停用机型")
    def disable_model(key: str, request: Request) -> dict[str, Any]:
        return store(request).disable_model(key).as_dict()

    @router.delete("/models/{key}", status_code=204, summary="删除未启用的机型")
    def delete_model(key: str, request: Request) -> None:
        store(request).delete_model(key)

    # -------------------------------------------------------------- releases
    @router.get("/releases", summary="列出发布版（含草稿）")
    def list_releases(request: Request) -> list[dict[str, Any]]:
        return [
            release.as_dict(include_copy=False)
            for release in store(request).list_releases()
        ]

    @router.get("/releases/active", summary="查看当前生效的发布版")
    def active_release(request: Request) -> dict[str, Any]:
        release = store(request).active_release()
        if release is None:
            raise NotFound("当前没有生效的发布版")
        return release.as_dict()

    @router.get("/releases/{release_id}", summary="查看发布版详情")
    def get_release(release_id: int, request: Request) -> dict[str, Any]:
        return store(request).get_release(release_id).as_dict()

    @router.post("/releases", status_code=201, summary="提交一套文案草稿")
    def create_release(
        submission: CopySubmission, request: Request
    ) -> dict[str, Any]:
        release, preview = store(request).create_release(submission)
        return {"release": release.as_dict(), "preview": preview}

    @router.put("/releases/{release_id}", summary="修改草稿")
    def update_release(
        release_id: int, submission: CopySubmission, request: Request
    ) -> dict[str, Any]:
        release, preview = store(request).update_release(release_id, submission)
        return {"release": release.as_dict(), "preview": preview}

    @router.post("/releases/preview", summary="不落库，试算某套文案能服务哪些语种")
    def preview_submission(
        submission: CopySubmission, request: Request
    ) -> dict[str, Any]:
        return store(request).preview_submission(submission)

    @router.post("/releases/{release_id}/publish", summary="发布草稿")
    def publish_release(release_id: int, request: Request) -> dict[str, Any]:
        release = store(request).publish_release(release_id)
        return {"release": release.as_dict(include_copy=False), "active": True}

    @router.post(
        "/releases/{release_id}/rollback",
        summary="退回到某个已发布版本",
    )
    def rollback_release(release_id: int, request: Request) -> dict[str, Any]:
        release = store(request).rollback_to(release_id)
        return {
            "release": release.as_dict(include_copy=False),
            "active": True,
            "reverted": True,
        }

    # ---------------------------------------------------------------- kiosk
    @router.get(
        "/kiosk/{key}/copy",
        summary="终端按机型与目标语种取整套文案",
        description=(
            "不续办的单纯取文案，保持原有规则：按机型与目标语种解析出实际"
            "语种，整套流程只用这一种语种。续办会话请改用 POST /api/sessions。"
        ),
    )
    def kiosk_copy(
        key: str,
        request: Request,
        language: str = Query(
            ...,
            description="终端目标语种，例如 zh、en、ja、zh-Hant",
            examples=["zh"],
        ),
    ) -> dict[str, Any]:
        try:
            target = normalize_language(language, field="language")
        except ValueError as exc:
            return JSONResponse(
                status_code=422,
                content={"detail": str(exc), "code": "validation_error"},
            )
        return store(request).kiosk_copy(key, target)

    # ------------------------------------------------------------- sessions
    @router.post(
        "/sessions",
        status_code=201,
        tags=["续办"],
        summary="开办办事会话：取整套文案并发续办码",
        description=(
            "按原规则（机型已启用、语种在申报范围内、整套只用一种语种）"
            "返回全部页面文案，同时返回 8 位续办码。会话锁定本次生效版号与"
            "实际语种，换机续办时仍用这两者。"
        ),
    )
    def start_session(
        body: StartSessionRequest, request: Request
    ) -> dict[str, Any]:
        return store(request).start_session(
            terminal_id=body.terminal_id,
            model_key=body.model,
            target_language=body.language,
        )

    @router.get(
        "/sessions/{code}",
        tags=["续办"],
        summary="查看会话进度与剩余页面",
        description=(
            "凭续办码查看：版号、实际语种、已确认页、下一页与剩余页。"
            "重启后仍可查询。"
        ),
    )
    def get_session(code: str, request: Request) -> dict[str, Any]:
        return store(request).get_session(_normalize_code_or_422(code))

    @router.post(
        "/sessions/{code}/confirm",
        tags=["续办"],
        summary="按顺序确认读完一页（同一页重发只记一次）",
        description=(
            "只有会话当前终端能确认；须按发布版页序，重复确认同一页幂等。"
            "换机成功后退回原机的迟到确认会被拒绝（stale_terminal）。"
        ),
    )
    def confirm_page(
        code: str, body: ConfirmPageRequest, request: Request
    ) -> dict[str, Any]:
        return store(request).confirm_page(
            code=_normalize_code_or_422(code),
            terminal_id=body.terminal_id,
            page=body.page,
        )

    @router.post(
        "/sessions/{code}/resume",
        tags=["续办"],
        summary="换机接手：用续办码在新终端继续办理",
        description=(
            "每个续办码只允许换机一次。接手时按当时的确认进度和接手机型的"
            "申报判定：机型须已启用，且能填齐未确认页的占位符；缺参时返回"
            "409 并列出页与参数。失败时原机照常办事、续办码仍可用。"
            "成功后本终端成为会话当前终端；同一终端重扫可取回剩余页。"
        ),
    )
    def resume_session(
        code: str, body: ResumeSessionRequest, request: Request
    ) -> dict[str, Any]:
        normalized = _normalize_code_or_422(code)
        if body.code is not None and body.code != normalized:
            raise Conflict(
                f"请求体续办码 {body.code!r} 与路径续办码 {normalized!r} 不一致",
                {"resume_code": normalized},
                code="code_mismatch",
            )
        return store(request).resume_session(
            code=normalized,
            terminal_id=body.terminal_id,
            model_key=body.model,
        )

    app.include_router(router)
    return app


def _normalize_code_or_422(value: str) -> str:
    """Return the canonical resume code or raise a validation error."""
    return normalize_resume_code(value)


app = create_app()
