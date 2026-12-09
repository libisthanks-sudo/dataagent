"""认证路由：登录 / 登出 / 当前用户。"""

from __future__ import annotations

from fastapi import APIRouter, Request, Response

from app.api.deps import CurrentUser
from app.api.presenters import user_dict
from app.api.schemas import LoginRequest, UserOut
from app.errors import InvalidCredentialsError

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/login", response_model=UserOut, summary="登录（bcrypt + 会话 Cookie）")
def login(payload: LoginRequest, request: Request, response: Response) -> dict[str, str]:
    auth = request.app.state.auth
    settings = request.app.state.settings
    platform = request.app.state.platform

    user = auth.authenticate(payload.email, payload.password)
    if user is None:
        raise InvalidCredentialsError()

    token, ttl = auth.start_session(user.id)
    response.set_cookie(
        key=settings.session_cookie_name,
        value=token,
        max_age=ttl,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )
    platform.audit(
        user_id=user.id,
        action="auth.login",
        resource_type="user",
        resource_id=user.id,
        summary={"email": user.email},
    )
    return user_dict(user)


@router.post("/logout", status_code=204, summary="登出并吊销会话")
def logout(request: Request, user: CurrentUser) -> Response:
    settings = request.app.state.settings
    token = request.cookies.get(settings.session_cookie_name, "")
    if token:
        request.app.state.auth.revoke_session(token)
    request.app.state.platform.audit(
        user_id=user.id,
        action="auth.logout",
        resource_type="user",
        resource_id=user.id,
    )
    response = Response(status_code=204)
    response.delete_cookie(settings.session_cookie_name, path="/")
    return response


@router.get("/me", response_model=UserOut, summary="当前登录用户")
def me(user: CurrentUser) -> dict[str, str]:
    return user_dict(user)
