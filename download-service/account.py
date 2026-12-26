"""Manage only the current user's local browser session."""
import argparse
import asyncio
import os
import sys

from scraper import session_store as store
from scraper import login_check as check


async def verify_search(search_id, fresh, *, non_interactive=False):
    from scraper.desktop import DesktopSession
    async with DesktopSession(search_id, fresh=fresh, non_interactive=non_interactive) as session:
        print(f"已验证融文搜索，账户尾号 {session.account[-4:]}，Search ID {session.search_id}。")
        if os.name == "nt":
            print("已加密保存本机登录会话。")


def main(argv=None):
    parser = argparse.ArgumentParser(description="本机融文会话管理，不启动采集")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("doctor", help="离线检查 Python、依赖及浏览器，不启动采集")
    commands.add_parser("open", help="用系统默认浏览器打开官网，由用户核对，不导入授权")
    commands.add_parser("status", help="离线查看缓存状态，不验证线上有效性")
    commands.add_parser("logout", help="清除本机会话，不影响其他设备")
    for name, help_text in [("login", "独立网页登录验收，无需打开搜索，不保存新会话"),
                            ("verify", "验证指定或最近的保存搜索，Windows 成功后保存会话"),
                            ("switch", "在新窗口切换账户并核验搜索")]:
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("--search-id", type=check.parse_search_id,
                         help="保存搜索链接或数字 ID，login 指定后兼容旧版 verify 行为")
        if name == "verify":
            sub.add_argument("--non-interactive", action="store_true",
                             help="仅尝试已有会话，不弹出登录窗口，未能确认时退出")
        if name == "login":
            sub.add_argument("--timeout", type=int, help="仅独立登录验收，默认等待 300 秒，范围 15–900")
    args = parser.parse_args(argv)
    try:
        if args.action == "doctor":
            return check.doctor()
        if args.action == "open":
            return check.open_official()
        if args.action == "login":
            if args.timeout is not None and (args.search_id or not 15 <= args.timeout <= 900):
                parser.error("--timeout 仅用于无搜索参数的登录验收，范围为 15–900 秒")
            if not args.search_id:
                asyncio.run(check.login_only(args.timeout or 300))
                return 0
            print("已指定保存搜索，兼容旧版命令，执行 auth verify。", flush=True)
        if args.action == "status":
            saved = store.read()
            if saved:
                print(f"[SESSION_SAVED] 本机已保存会话，账户尾号 {saved['account'][-4:]}，"
                      f"最近搜索 ID {saved['search']}。未联网验证是否有效。")
            else:
                print("[NOT_LOGGED_IN] 未保存 Skill 本机会话。未联网检查普通浏览器登录状态。")
        elif args.action == "logout":
            with store.exclusive():
                store.clear()
            print("已清除本机浏览器模式会话。未更改融文服务器、其他设备或旧版配置。")
        else:
            options = {"non_interactive": True} if getattr(args, "non_interactive", False) else {}
            asyncio.run(verify_search(args.search_id, args.action == "switch", **options))
        return 0
    except check.CheckFailed as exc:
        print(str(exc), file=sys.stderr)
        return check.FAILURE_CODES.get(exc.code, 2)
    except ImportError:
        print("本机依赖不完整，请执行 auth doctor 检查。", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"无法完成本机会话操作（{type(exc).__name__}）。", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
