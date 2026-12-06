"""应用重启辅助（开发者模式「模拟升级」用）。

restart_with_update_popup()：关闭当前进程并以新进程重启自身，给子进程注入
KAOMOJI_FORCE_UPDATE_POPUP=1 环境变量，使新进程启动后强制弹出更新提示框。
用于在不重新打包的情况下测试更新弹窗流程。

重启复用 CREATE_NO_WINDOW，避免在 GUI 形态下弹出命令行黑框（参见 core/version.py
_git_commit 的同类处理）。
"""
import os
import sys
import subprocess

from PySide6.QtWidgets import QApplication

FORCE_UPDATE_ENV = "KAOMOJI_FORCE_UPDATE_POPUP"


def restart_with_update_popup():
    """关闭当前进程并以新进程重启，启动时强制弹出更新提示框。

    本函数不返回（成功路径下旧进程会 quit）。
    """
    env = dict(os.environ)
    env[FORCE_UPDATE_ENV] = "1"

    # 区分打包态（sys.executable 即 exe）与源码态（sys.executable 是 python，argv[0] 为脚本）。
    if getattr(sys, "frozen", False):
        args = [sys.executable] + sys.argv[1:]
    else:
        args = [sys.executable] + sys.argv

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    # ⚠⚠ 必须先签发交接令牌，再启动新进程。
    #
    # 这里是**程序自己重启自己**：新进程起来时旧进程还没退出，
    # **仍然持有单实例互斥体**。注入 DLL 看到锁被占，会把它当成
    # 用户的重复启动：弹窗 + ExitProcess。
    #
    # 令牌是 DLL 认出"这是程序自己在重启"的唯一凭据：
    #
    #     重启前写令牌到交接文件
    #     → 命令行带上同一个令牌
    #     → DLL 比对两者，相等才放行
    #
    # ⚠ 不能用 try/except 包一下就完事：旧代码调的是
    #   `single_instance.handoff()`（写时间戳），那个机制已被令牌取代。
    #   旧调用点靠 `except: pass` 吞掉了 AttributeError，
    #   于是**功能静默坏掉**——模拟升级后程序不见了。
    try:
        from core import single_instance

        args = args[:1] + single_instance.args_with_token(args[1:])
    except Exception as e:
        # 拿不到令牌就**不重启**：新进程必然被 DLL 拦下，
        # 用户会看到"升级后程序没了"。不如把错误报出来。
        import sys as _sys

        _sys.stderr.write("无法签发交接令牌，重启已取消：%r\n" % (e,))
        return

    try:
        subprocess.Popen(args, env=env, creationflags=flags)
    except Exception:
        # 兜底：不带环境变量重试，至少把应用重新拉起来
        subprocess.Popen(args, creationflags=flags)

    app = QApplication.instance()
    if app is not None:
        app.quit()
    else:  # 极端情况：没有 QApplication 实例，直接退出进程
        sys.exit(0)
