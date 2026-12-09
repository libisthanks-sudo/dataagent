"""统一的应用异常与错误码。

HTTP 层统一把 ``AppError`` 渲染为 ``{"error": {...}}`` 信封，
避免 FastAPI 默认的 ``{"detail": ...}`` 与业务错误混杂。
"""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    """业务异常基类。子类通过类属性声明状态码与错误码。"""

    status_code: int = 500
    code: str = "INTERNAL_ERROR"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if status_code is not None:
            self.status_code = status_code
        self.details = details or {}


class BadRequestError(AppError):
    status_code = 400
    code = "BAD_REQUEST"


class UnauthorizedError(AppError):
    status_code = 401
    code = "UNAUTHORIZED"


class ForbiddenError(AppError):
    status_code = 403
    code = "FORBIDDEN"


class NotFoundError(AppError):
    status_code = 404
    code = "NOT_FOUND"


class ConflictError(AppError):
    status_code = 409
    code = "CONFLICT"


class PayloadTooLargeError(AppError):
    status_code = 413
    code = "FILE_TOO_LARGE"


class UnsupportedMediaTypeError(AppError):
    status_code = 415
    code = "UNSUPPORTED_FILE_TYPE"


class ParseError(AppError):
    """文件解析失败（明确报错，绝不静默错数）。"""

    status_code = 422
    code = "FILE_PARSE_FAILED"


class ProfileError(AppError):
    """列画像失败。"""

    status_code = 422
    code = "PROFILE_FAILED"


class AccessDeniedError(NotFoundError):
    """无权访问的资源按 404 处理，避免泄露资源是否存在。"""

    code = "DATASET_NOT_FOUND"

    def __init__(self, message: str = "数据集不存在或无权访问") -> None:
        super().__init__(message)


class InvalidCredentialsError(UnauthorizedError):
    code = "INVALID_CREDENTIALS"

    def __init__(self, message: str = "邮箱或密码不正确") -> None:
        super().__init__(message)


class SessionNotFoundError(NotFoundError):
    """会话不存在或不属于当前用户（与数据集同样不泄露存在性）。"""

    code = "SESSION_NOT_FOUND"

    def __init__(self, message: str = "会话不存在或无权访问") -> None:
        super().__init__(message)


class PlanValidationError(AppError):
    """分析计划未通过语义校验（幻觉列名 / 非法枚举 / 类型不匹配等）。

    ``details["errors"]`` 为可逐条展示的校验错误，可直接反馈给 LLM 做一次修订。
    """

    status_code = 422
    code = "PLAN_INVALID"

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {"errors": []}
        payload.update(details or {})
        super().__init__(message, details=payload)

    @property
    def errors(self) -> list[dict[str, Any]]:
        return list(self.details.get("errors") or [])


class PlanGenerationError(AppError):
    """计划生成失败（LLM 不可用或多次修订后仍不合法）。"""

    status_code = 422
    code = "PLAN_FAILED"
