"""FastAPI 依赖注入。"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.config import Settings
from app.domain.interfaces import UserIdentity
from app.domain.platform.auth import LocalAuthProvider
from app.domain.platform.service import PlatformServiceImpl
from app.errors import AccessDeniedError, UnauthorizedError
from app.models.entities import Dataset


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_db(request: Request) -> Iterator[Session]:
    session: Session = request.app.state.session_factory()
    try:
        yield session
    finally:
        session.close()


def get_auth(request: Request) -> LocalAuthProvider:
    return request.app.state.auth


def get_platform(request: Request) -> PlatformServiceImpl:
    return request.app.state.platform


def get_current_user(
    request: Request,
    auth: Annotated[LocalAuthProvider, Depends(get_auth)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> UserIdentity:
    token = request.cookies.get(settings.session_cookie_name, "")
    user = auth.resolve_session(token)
    if user is None:
        raise UnauthorizedError("请先登录")
    return user


DbSession = Annotated[Session, Depends(get_db)]
CurrentUser = Annotated[UserIdentity, Depends(get_current_user)]
Platform = Annotated[PlatformServiceImpl, Depends(get_platform)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


def load_accessible_dataset(
    dataset_id: str,
    session: Session,
    user: UserIdentity,
    platform: PlatformServiceImpl,
) -> Dataset:
    """按 ID 加载数据集并执行文件级 ACL（全系统唯一强制点）。"""
    dataset = session.get(Dataset, dataset_id)
    if dataset is None:
        # 与「无权访问」返回同一错误码，避免通过状态差异探测数据集是否存在
        raise AccessDeniedError()
    platform.check_access(user, owner_id=dataset.owner_id, dataset_id=dataset.id, mode="read")
    return dataset


def get_dataset(
    dataset_id: str,
    request: Request,
    session: DbSession,
    user: CurrentUser,
    platform: Platform,
) -> Dataset:
    """路径参数版本的数据集依赖（上传详情/画像/删除等路由使用）。"""
    return load_accessible_dataset(dataset_id, session, user, platform)


DatasetDep = Annotated[Dataset, Depends(get_dataset)]
