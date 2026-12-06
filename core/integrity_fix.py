"""程序自检发现被降权时，主动抬起完整性并重启自己。

## 要解决什么

`Shell_NotifyIcon(NIM_ADD)` 返回 `ACCESS_DENIED`（错误码 5），
托盘图标完全不出现，而 Qt 全程静默。根因是**进程完整性低于任务栏**：

    Windows 的 UIPI 规则：
        低完整性进程**不能**向高完整性进程发窗口消息
    托盘注册的本质：
        向任务栏（explorer，通常 Medium）发消息

于是 Low 进程调 `Shell_NotifyIcon` 必然失败。

## 低完整性是怎么来的

最常见的一种，也是最隐蔽的一种：

    **exe 文件本身带 `Mandatory Label\\Low` 标签。**

Windows 决定进程完整性时，**文件标签优先于 manifest 的 asInvoker**。
文件是 Low，进程就一定是 Low，父进程是什么都救不了。

标签通常来自"创建这个文件的进程是 Low"——比如在受限终端里构建。
本地开发永远发现不了，因为开发者自己的构建环境是 Medium。

## 修法：不能就地改，只能换进程

完整性级别是**进程级令牌属性，运行中改不了**（和 UIAccess 一样）。
唯一出路是：**用一个新的、正常完整性的进程替换自己。**

但我们又不能简单"以管理员身份重启"——那会弹 UAC，对普通用户是骚扰，
而且托盘本来就不需要管理员权限，只需要不低于任务栏。

所以策略是**分级**：

    1. 先尝试普通重启（不带 runas）—— 若新进程能拿到 Medium 就够用。
       这适用于"父进程是 Medium、但 exe 文件被打了 Low 标签"的情况：
       重新执行时 Windows 会重新按标签决定，**改了标签就能拿到 Medium**。
    2. 标签没改（我们无权改别人的文件）时，普通重启也没用 ——
       此时才考虑提权，但**必须由用户主动确认**，不能在启动时偷偷弹。

## 为什么默认不自动提权

`--elevated-by-app` 属于"用户明确要求"，而完整性抬升是"程序自己觉得需要"。
后者弹 UAC 属于越权打扰。所以本模块**只做普通重启**，
提权留给用户从界面主动触发。
"""
import os
import subprocess
import sys

#: 环境变量：标记「本次是为抬升完整性而重启」
INTEGRITY_GUARD = "KAOMOJI_INTEGRITY_GUARD"

#: 防循环：同一次启动链上最多抬升几次
MAX_RAISE_ATTEMPTS = 1


def guard_active():
    """本次启动是否已经为抬升完整性重启过（防无限重启）。"""
    return os.environ.get(INTEGRITY_GUARD) == "1"


def mark_guarded():
    os.environ[INTEGRITY_GUARD] = "1"


def can_raise():
    """当前形态是否可能通过重启抬升完整性。

    ## 源码态为什么不行

    `sys.executable` 在源码态是 `python.exe`，重启它只会得到一个空解释器。
    而且源码态的进程完整性来自 python.exe，我们改不了它。
    """
    return bool(getattr(sys, "frozen", False))


def relaunch(extra_args=None):
    """用**普通权限**重新启动自身（不带 runas），并标记防循环。

    :return: `(ok, message)`

    ## 为什么普通重启就够了

    进程完整性由「被执行的 exe 文件的标签」决定。只要文件标签是 Medium，
    重新执行一次就会拿到 Medium——**和父进程无关**。

    所以：文件标签被修正过 → 普通重启立即可用；
    文件标签没修正过 → 普通重启也还是 Low，此时不该再重启，
    应当提示用户手动处理（见 `describe_failure`）。

    ## 交接标记

    重启是"起新进程、旧进程退出"，新进程起来时旧进程还占着单实例锁。
    不标记交接的话新进程会被判定"已有实例"而自杀。
    """
    if not can_raise():
        return False, "源码态无法重启自身"

    if guard_active():
        return False, "已经尝试过抬升完整性，不再重复重启"

    args = list(sys.argv[1:])
    for a in (extra_args or []):
        if a not in args:
            args.append(a)

    env = dict(os.environ)
    env[INTEGRITY_GUARD] = "1"

    try:
        from core import single_instance

        single_instance.handoff()
    except Exception:
        pass

    try:
        subprocess.Popen(
            [sys.executable] + args,
            env=env,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as e:
        return False, "无法重启自身：%r" % (e,)
    return True, "已用普通权限重启，等待新进程接管"


def describe_failure(me, taskbar):
    """给用户看的说明（当抬升失败时）。"""
    return (
        "托盘图标无法显示：本程序进程的完整性级别（%s）低于任务栏（%s），"
        "系统禁止它与任务栏通信。\n\n"
        "这通常是因为程序文件带有「低完整性」标签。可以这样修复：\n"
        "  1. 右键程序所在文件夹 → 属性 → 安全 → 高级\n"
        "  2. 或者以管理员身份运行一次 cmd，执行：\n"
        "       icacls \"<程序目录>\" /setintegritylevel Medium /T\n\n"
        "热键与主功能不受影响，可以继续使用。" % (me, taskbar)
    )
