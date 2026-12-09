"""运维命令行：创建账号、清理过期会话。

用法::

    python -m app.cli create-user --email demo@example.com --display-name 演示账号
    python -m app.cli purge-sessions
"""

from __future__ import annotations

import argparse
import getpass
import sys

from app.config import get_settings
from app.db import Base, build_engine, build_session_factory, prepare_database_dir
from app.domain.platform import LocalAuthProvider
from app.errors import ConflictError


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dataagent", description="dataagent 运维命令")
    subparsers = parser.add_subparsers(dest="command", required=True)

    create_user = subparsers.add_parser("create-user", help="创建本地账号")
    create_user.add_argument("--email", required=True)
    create_user.add_argument("--display-name", default=None)
    create_user.add_argument("--password", default=None, help="缺省时交互输入")

    subparsers.add_parser("purge-sessions", help="清理过期登录会话")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    settings = get_settings()
    prepare_database_dir(settings.database_url)
    engine = build_engine(settings.database_url)
    Base.metadata.create_all(engine)
    session_factory = build_session_factory(engine)
    auth = LocalAuthProvider(session_factory, settings)

    if args.command == "create-user":
        password = args.password or getpass.getpass("密码：")
        if len(password) < 8:
            print("密码至少 8 位", file=sys.stderr)
            return 2
        try:
            user = auth.create_user(
                args.email, args.display_name or args.email.split("@")[0], password
            )
        except ConflictError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"已创建账号：{user.email}（{user.id}）")
        return 0

    if args.command == "purge-sessions":
        removed = auth.purge_expired_sessions()
        print(f"已清理 {removed} 个过期会话")
        return 0

    return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
