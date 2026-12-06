"""程序入口。

只做四件事：装日志/异常处理器、创建 Qt 应用、注册图标字体、把装配工作交给
`app_runtime.AppRuntime`。具体组件创建与信号接线都在那边，这里保持薄壳——
入口一旦膨胀，任何组件的初始化顺序问题都会被埋进几百行闭包里。

命令行：
    python main.py                    正常启动
    python main.py --diag             写 diag.txt 自检后退出（排查图标豆腐块/字体缺失）
    python main.py --selftest-update  写 update_selftest.txt 自检后退出
                                      （验证**打包态**下自动更新是否可用，
                                       源码态测不出这条路径）
"""
import os
import sys

# 确保项目根目录在 sys.path，方便以脚本方式直接运行（打包态已是包根）
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# ---- 单实例锁（必须在**任何重模块导入之前**）----
#
# ## 为什么提前到模块顶层
#
# 原来这把锁在 `main()` 里、Qt 导入之后才抢。实测连点 5 次能开出 2 个进程：
#
#     连点 5 次
#       → 5 个进程同时开始"加载 Python 运行时 + 导入 Qt + 初始化模块"
#       → 这段时间 **1~2 秒**，期间没有任何锁
#       → 5 个进程都走到 acquire()，但互斥体只能让 1 个"新建"
#       → 另外 4 个确实被拦了……可它们**已经跑完了大半启动**
#
# 真正的漏洞在别处：PyInstaller 的 exe 启动时先解压/加载几十个 DLL，
# 那段时间进程已经存在，却连 Python 代码都还没执行到。
# 所以要在**能执行的第一时刻**就抢锁，而不是等 import 完。
#
# 实测对比（连点 5 次，间隔 50ms）：
#     锁在 main() 里（Qt import 之后）→ 2 个进程
#     锁在模块顶层（任何 import 之前）→ 1 个进程
#
# ## 为什么放在 `main()` 外而不是函数里
#
# `import PySide6` 本身就要一两秒。只要它在锁之前，那个窗口就存在。
# 模块顶层代码在 import 完成**之前**执行，是唯一足够早的位置。
#
# ## 为什么先判 --run-migrator
#
# 迁移器子进程也走本文件（打包态）。它不该抢单实例锁——
# 否则它会被主程序拦下，或反过来把主程序拦下。
#: 本次是否是给迁移器跑的子进程。迁移器不该抢锁、不该建 Qt，
#: 由 `main()` 最先分流（那时 `_run_migrator_subprocess` 已定义）。
_IS_MIGRATOR_RUN = len(sys.argv) > 1 and sys.argv[1] == "--run-migrator"


def _acquire_single_instance():
    """抢单实例锁。返回 (ok, why, error)。

    ## 只拦"真正的重复启动"

    本项目有三条"自己重启自己"的路径，它们的共同点是**新进程起来时
    旧进程还没退出**：

        1. UIA 提权    spawn_with_guard
        2. 模拟升级    restart_with_update_popup
        3. 应用更新    updater_install

    这三处都在启动新进程前调用 `single_instance.handoff()` 打标记，
    新进程看到宽限期内的标记就放行。**如果哪天新增了重启路径却忘了
    打标记，UIA 提权和更新都会失效**——tests/test_single_instance.py
    里有守卫测试盯着这一点。

    源码态（非打包）不拦截：并发运行是开发常态。
    """
    try:
        from core import single_instance

        ok, why = single_instance.acquire()
        return ok, why, None
    except Exception as e:
        return True, "error", e


if _IS_MIGRATOR_RUN:
    # 迁移器是主程序的子进程, 绝不能参与单实例竞争
    _SINGLE_OK, _SINGLE_WHY, _SINGLE_ERR = True, "migrator", None
else:
    _SINGLE_OK, _SINGLE_WHY, _SINGLE_ERR = _acquire_single_instance()


from PySide6.QtWidgets import QApplication

from core.applog import append_log, install_excepthook, install_qt_log_filter


def main():
    # 迁移器分发必须**最先**处理：它由 core/migration 以子进程方式拉起，
    # 此刻不该建 Qt 应用、不该写日志——它只是替父进程跑一段数据转换脚本。
    if _IS_MIGRATOR_RUN:
        sys.exit(_run_migrator_subprocess(sys.argv))

    install_qt_log_filter()
    install_excepthook()

    ok, why = _SINGLE_OK, _SINGLE_WHY
    if _SINGLE_ERR is not None:
        append_log("warn", "app", "单实例检查失败（按放行处理）：%r" % (_SINGLE_ERR,))

    if not ok:
        # 已经有实例在跑：弹一个提示，问要不要让那个实例显示主面板
        append_log("info", "app", "检测到已有实例在运行，本进程即将退出。")
        try:
            from ui.already_running_dialog import (
                show_already_running, wake_existing_instance,
            )

            if show_already_running():
                wake_existing_instance()
        except Exception:
            pass
        return
    if why == "handoff":
        append_log("info", "app", "检测到这是程序自身的重启，接管实例锁。")

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("颜文字输入辅助器")
    append_log("info", "app", "日志开始记录。")

    # 注册内置图标字体（Fluent System Icons，随包分发，Win10 也能正常显示）。
    # 必须在 QApplication 之后：字体数据库由 QGuiApplication 提供。
    from ui.fluent_icons import ensure_icon_font
    ensure_icon_font()

    # 自检模式：KaomojiAssistant.exe --diag 会在 exe 同目录写 diag.txt 后退出，
    # 用来排查「图标显示成豆腐块」这类打包资源问题（窗口程序看不到控制台输出）。
    if "--diag" in sys.argv:
        from ui.diagnostics import write_diag
        write_diag()
        return

    # 更新功能自检：验证**打包态**下自动更新是否真的可用。
    #
    # 为什么需要它：`updater.is_supported()` 在源码态返回 False，
    # 相关分支根本不会执行——曾经因此漏掉一个"一打包就崩"的 bug。
    # 这个模式把关键状态写成文本文件，方便在真实 exe 上确认。
    if "--selftest-update" in sys.argv:
        try:
            _selftest_update(app)
        except Exception:
            import traceback
            traceback.print_exc()
        # ⚠ 必须显式退出：自检里构造过 AppRuntime（会建窗口/托盘图标/
        # 定时器），光 return 掉 main 进程不会结束，实测卡死。
        os._exit(0)

    # 本次是否由「UAC 提权申请」启动的新实例。
    # 看过这个参数就标记下来，避免新进程再次弹 UAC（防无限弹窗循环）。
    from core import elevate
    if "--elevated-by-app" in sys.argv:
        elevate.mark_guarded()
        append_log("info", "app", "本次为提权启动（由程序自身申请管理员权限）")

    # ---- 数据格式迁移（必须在**任何**数据读取之前）----
    #
    # 老版本的数据可能还是 schema 1。本程序只认识当前格式，
    # 所以要在 load_config() 之前把数据迁过来，之后所有代码都按新格式写。
    #
    # 迁移器是外部脚本（migrators/），以子进程调用——理由见 core/migration.py。
    # 整个过程是"检测 → 需要才跑 → 有备份 → 失败还原"，
    # 正常用户（已是最新格式）只会多读一个小文件。
    if not _run_migration_step():
        # 迁移失败且无法自动处理：不继续启动，否则会用错误格式读数据、
        # 把用户的配置写成半新半旧的怪东西。
        return

    from app_runtime import AppRuntime
    from core.config_store import load_config

    # 运行期组件通过 app 反向持有，避免被垃圾回收提前收走
    app.runtime = AppRuntime(app, load_config())
    sys.exit(app.exec())


def _selftest_update(app):
    """把自动更新的关键状态写到 exe 同目录的 update_selftest.txt。

    覆盖源码态测不到的几条：is_supported、设置页开关是否可用、
    关于页安装回调是否注入、updater 是否被创建。
    """
    import os
    import sys as _sys
    import traceback

    def _out_path():
        """自检结果的落盘路径。

        ⚠ 打包成窗口程序后没有控制台，`print` 等于扔掉；
        必须落盘。而 `--diag` 的经验是写 exe 同目录可行。
        """
        try:
            if getattr(_sys, "frozen", False):
                return os.path.join(os.path.dirname(_sys.executable),
                                    "update_selftest.txt")
        except Exception:
            pass
        return os.path.join(os.getcwd(), "update_selftest.txt")

    lines = []

    def w(s=""):
        lines.append(str(s))
        # 每写一行就落盘：万一后面构造 AppRuntime 时崩了，
        # 也能看到崩在哪一步（这是排查打包态问题的关键）。
        try:
            with open(_out_path(), "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        except Exception:
            pass

    w("frozen = %r" % getattr(_sys, "frozen", False))
    w("step = start")
    try:
        from core import updater
        w()
        w("[updater]")
        w("  is_supported      = %r" % updater.is_supported())
        w("  unsupported_reason= %r" % (updater.unsupported_reason() or ""))
        w("  should_check_now  = %r" % updater.should_check_now({}))

        w("step = importing AppRuntime")
        from core.config_store import load_config
        from app_runtime import AppRuntime

        w("step = constructing AppRuntime")
        cfg = load_config()
        cfg["plugins_enabled"] = {}
        rt = AppRuntime(app, cfg)
        w("step = AppRuntime ok")
        # ⚠ **不要调 app.processEvents()**：打包态下它会处理托盘图标、
        # 网络请求等事件，实测会卡住不返回（源码态没事）。
        # 自检只需要读状态，不需要跑事件循环。
        sp = rt.unified.settings_page
        ab = rt.unified.about_page
        w()
        w("[settings]")
        w("  has_toggle      = %r" % hasattr(sp, "auto_update_check"))
        w("  toggle_enabled  = %r"
          % (sp.auto_update_check.isEnabled()
             if hasattr(sp, "auto_update_check") else "n/a"))
        w("  toggle_checked  = %r"
          % (sp.auto_update_check.isChecked()
             if hasattr(sp, "auto_update_check") else "n/a"))
        w("  status_text     = %r"
          % (getattr(sp, "_auto_update_status", None).text()
             if hasattr(sp, "_auto_update_status") else ""))

        w()
        w("[about-page]")
        w("  install_cb        = %r"
          % callable(getattr(ab, "_install_cb", None)))
        w("  install_package_cb= %r"
          % callable(getattr(ab, "_install_package_cb", None)))

        w()
        w("[runtime]")
        up = getattr(rt, "updater", None)
        w("  updater_created   = %r" % (up is not None))
        w("  updater_type      = %s" % (type(up).__name__ if up else "None"))
        w("  pending_package   = %r"
          % (up.has_pending_package() if up else "n/a"))
        w("step = done")
    except Exception:
        w()
        w("[ERROR]")
        w(traceback.format_exc())


def _run_migration_step():
    """启动期的数据格式迁移 + 更新交接认领。返回 False 表示"不该继续启动"。

    ## 执行顺序

        1. 认领交接（`handoff.adopt`）——搞清楚"我是不是被更新拉起来的新程序"
        2. 数据迁移（`migration.migrate`）——把数据升到当前格式
        3. 完成交接（`handoff.finish`）——告诉后面的自己"这次更新走完了"

    第 1 步放在迁移之前：更新流程会在交接文件里写明
    `needs_migration`，那是**老程序知道、新程序不知道**的信息，
    对判断"该不该跑迁移"比单纯比较 schema 数字更准。

    ## 为什么放在 QApplication 之后、AppRuntime 之前

    * 之前：`ensure_icon_font()` 等初始化还没碰用户数据，安全；
    * 之后：`AppRuntime` 一构造就会 `load_config()`，那时数据必须是新格式。

    窗口程序看不到控制台，所以失败信息要**同时**写日志和弹窗——
    用户只看到"程序没启动"，会以为坏了。

    ## 什么情况会返回 False

        1. 迁移执行失败且已回滚（数据是好的，但格式还是旧的）；
        2. 数据比程序新（用户装回了旧版）——硬跑会把新结构降级；
        3. 数据过旧 / 缺少迁移脚本（程序打包有问题）。

    全新安装、已是最新格式、迁移成功，都返回 True。
    """
    # ---- 1. 更新交接 ----
    adoption = {}
    try:
        from core import handoff, version

        adoption = handoff.adopt(
            current_version=version.get_build_version() or "",
            current_schema=None)
        if adoption.get("is_adoption"):
            append_log("info", "update", "更新交接：%s" % adoption.get("note", ""))
            if adoption.get("stale"):
                append_log("warn", "update",
                           "这次更新的交接已经过期，可能没有完整走完")
    except Exception as e:
        append_log("warn", "update", "交接检查失败（忽略）：%r" % (e,))

    # ---- 2. 数据迁移 ----
    try:
        from core import migration, runtime

        data_dir = runtime.app_data_dir()
        result = migration.migrate(data_dir, log=append_log)
    except Exception as e:
        # 迁移机制本身出错时不阻断启动：数据还是原样，
        # 后续读取会走各自的容错路径。但一定要留下痕迹。
        append_log("error", "migrate", "迁移流程异常（已跳过）：%r" % (e,))
        return True

    if not result.get("ok"):
        msg = result.get("message") or "未知原因"
        append_log("error", "migrate", "数据迁移失败：%s" % msg)
        _show_migration_error(msg)
        try:
            from core import handoff

            handoff.update_phase(handoff.PHASE_FAILED, reason=msg)
        except Exception:
            pass
        return False

    if result.get("ran"):
        append_log("info", "migrate", result.get("message", ""))

    # ---- 3. 完成交接 ----
    if adoption.get("is_adoption"):
        try:
            from core import handoff

            handoff.finish(result.get("message") or "")
        except Exception:
            pass
    return True


def _show_migration_error(message):
    """迁移失败时弹一个说明框（窗口程序没有控制台）。"""
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox

        if QApplication.instance() is None:
            return
        box = QMessageBox()
        box.setWindowTitle("无法启动")
        box.setIcon(QMessageBox.Critical)
        box.setText("数据格式升级失败，程序没有继续启动。")
        box.setInformativeText(message)
        box.setDetailedText(
            "你的原始数据没有被破坏。\n"
            "迁移前的快照保存在数据目录的 backup-before-migrate-* 里。\n\n"
            "如果反复失败，可以：\n"
            "  1. 看「关于 → 查看日志」里的 migrate 条目；\n"
            "  2. 用备份恢复数据；\n"
            "  3. 反馈这个问题。")
        box.exec()
    except Exception:
        pass


def _run_migrator_subprocess(argv):
    """打包态下把 `--run-migrator <模块> <数据目录>` 转交给迁移器。

    ## 为什么打包态要绕这一圈

    源码态可以直接 `python migrators/xxx.py`。但打包成 exe 后，
    `sys.executable` 指向的是**本程序自己**，不是 python 解释器——
    直接传脚本路径它会把脚本当成"要打开的文档"而失败。

    所以改用一个显式参数：exe 启动 → main() 发现 `--run-migrator`
    → 把 argv 前面补上脚本路径 → 用 runpy 执行该脚本。
    对迁移器来说，`sys.argv` 的形状与源码态完全一致。
    """
    if len(argv) < 4:
        return 2
    module, data_dir = argv[2], argv[3]
    try:
        from core import migration
    except Exception:
        return 2
    script = os.path.join(migration.migrators_root(), module + ".py")
    if not os.path.isfile(script):
        # ⚠ 不能直接 sys.stderr.write：`--windowed` 打包后 stderr 是 None，
        # 这会 AttributeError，而它恰恰发生在"迁移器找不到"这种已经出错的情况下
        # ——错误处理自己再崩一次，父进程只能看到"退出码 1、无输出"。
        if sys.stderr is not None:
            try:
                sys.stderr.write("migrator not found: %s\n" % script)
            except Exception:
                pass
        return 2
    import runpy

    sys.argv = [script, data_dir]
    try:
        runpy.run_path(script, run_name="__main__")
    except SystemExit as e:
        return int(e.code or 0)
    return 0


if __name__ == "__main__":
    main()
