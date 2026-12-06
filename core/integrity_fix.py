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

    ## ⚠ 重启**不可能**修好这种情况

    进程完整性来自**被执行的 exe 文件的 Mandatory Label**：

        文件标了 `Mandatory Label\\Low` → 启动的进程必然是 Low
        `manifest` 里写 `asInvoker` 也没用，文件标签优先级更高

    而"用普通权限重启自己"执行的**还是同一个文件**——标签没变，
    新进程拿到的仍是 Low。所以这条路在标签未修正时**完全无效**，
    只会让程序：

        旧进程退出 → 新进程启动 → 又是 Low → 再退出

    实测就踩到了：程序构造完 `AppRuntime`、还没进事件循环就退出，
    用户看到"双击闪一下就没了"，而且 atexit 显示是**正常退出**，
    完全看不出和完整性有关。

    ## 所以什么时候才真的重启

    只有一个条件成立时才有意义：**有人已经把文件标签改回 Medium**，
    比如用户照着提示手动执行了 `icacls /setintegritylevel`。
    这种情况下重启能拿到 Medium，托盘就能显示。

    判定方式是看"本进程是不是从一次完整性重启里起来的"
    （`guard_active()`）。如果不是，说明标签大概率还没修，
    **不重启**——由 `_ensure_integrity_at_startup` 记下问题、
    继续以降级状态运行，只少了托盘图标。

    ## 交接令牌为什么必须有

    重启是"起新进程、旧进程退出"，新进程起来时旧进程还占着单实例锁。
    注入 DLL 看到锁被占用，会把它当成**用户的重复启动**：
    弹窗提示"程序已在运行"然后退出——新的那个反而起不来。
    所以必须签发交接令牌，让 DLL 认出"这是程序自己在重启"。
    """
    if not can_raise():
        return False, "源码态无法重启自身"

    if guard_active():
        return False, "已经尝试过抬升完整性，不再重复重启"

    # ⚠ 关键判断：重启执行的是**同一个 exe 文件**，文件标签没变，
    #   新进程的完整性也不会变。所以"发现自己被降权就重启"是无效的，
    #   只会变成"旧进程退出、新进程也退出"的死循环。
    #
    #   真正能改变完整性的是**修改文件标签**（需要用户手动 icacls，
    #   或者构建时保证产物标签正确——见 build.clear_low_integrity）。
    return False, ("重启无法改变完整性（文件标签决定了进程级别），"
                   "跳过重启，继续以降级状态运行")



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
