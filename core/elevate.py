"""通过 UAC 弹窗申请管理员权限，然后提权重启自身。

## 为什么需要这个

`ui_elevation` 要在进程令牌上设 `TokenUIAccess=1`，而这一步需要
**`SeTcbPrivilege`**。实测：非管理员进程的令牌里**根本没有这个特权**
（`GetTokenInformation(TokenPrivileges)` 查询不到），所以：

- 不是"权限不够可以先试试"，而是**根本做不到**；
- 唯一获得方式是通过 UAC 把进程提到管理员（High 完整性级别），
  此时令牌才带上 `SeTcbPrivilege`。

原先的做法是提示用户"请以管理员身份运行本程序"——需要用户自己找到 exe
→ 右键 → 以管理员身份运行，体验很差。这里改成程序自己弹 UAC：

    ShellExecuteW(None, "runas", exe, args, None, SW_SHOWNORMAL)

`"runas"` 会自动弹出系统的 UAC 确认框，用户点"是"后以管理员身份启动新进程。

## 为什么要重启而不是就地提权

Windows **不支持**提升已在运行进程的权限（`TokenElevation` 是创建进程时
决定的）。想提权只有一条路：**用新令牌/新提权方式启动一个新进程**，
旧进程退出。这与 UIAccess 本身的约束一致（UIAccess 也是进程级令牌属性）。

## 防重复弹窗

提权重启后新进程会再次走到"检查是否需要提权"的逻辑。若不拦，就会无限
弹窗。用环境变量 `KAOMOJI_ELEVATE_GUARD` 标记"这次是提权启动的"，
新进程看到它就直接跳过，避免循环。

## 与 UIAccess 重启的协同

完整链路：

    普通启动 → 用户开启「UIA 提权」 → 检测到非管理员
      → 弹 UAC 申请管理员（本模块）
      → 以管理员重启
      → 再次检测：已是管理员，但还没有 UIAccess
      → 派生 UIAccess 令牌并重启（ui_elevation 的既有流程）
      → 最终进程具备 UIAccess

即"两次重启"：先解决管理员，再解决 UIAccess。
"""
import os
import sys
import ctypes

#: 提权重启的防循环标记（记录目标状态）
ELEVATE_GUARD = "KAOMOJI_ELEVATE_GUARD"

#: ShellExecuteW 的返回值阈值：> 32 表示成功
_SW_SHOWNORMAL = 1
_ERROR_CANCELLED = 1223

class ElevateResult:
    """一次提权申请的结果。

    :ivar started:  是否成功启动了提权进程
    :ivar cancelled: 用户是否在 UAC 框点了"否"（或直接关掉）
    :ivar message:  面向用户的说明
    """

    __slots__ = ("started", "cancelled", "message", "error_code")

    def __init__(self, started=False, cancelled=False, message="", error_code=0):
        self.started = started
        self.cancelled = cancelled
        self.message = message
        self.error_code = error_code

    def __bool__(self):
        return bool(self.started)

    def __repr__(self):
        return "<ElevateResult started=%s cancelled=%s code=%s>" % (
            self.started, self.cancelled, self.error_code)

#: 源码态（python main.py）不支持 UIA 提权的说明
SOURCE_MODE_MESSAGE = (
    "源码运行（python main.py）不支持 UIA 提权："
    "提权后只能启动 python.exe 而不是本程序。请使用打包后的 exe。")

def is_supported():
    """当前形态是否支持 UIA 提权 / 提权申请。

    **源码态一律禁用**。原因：提权重启依赖 `sys.executable` 指向"本程序"，
    而源码态它是 `python.exe`——用 "runas" 启动 `python.exe` 只会打开一个
    空的交互式解释器（还带着 `main.py` 之类的参数，实际是被忽略），
    既不会启动本程序，也无法继续 UIAccess 流程。

    只有 PyInstaller 打包后的 exe 形态（`sys.frozen`）才是指向自身的可执行文件。
    """
    if sys.platform != "win32":
        return False
    return bool(getattr(sys, "frozen", False))

def unsupported_reason():
    """不支持提权时返回原因文案；支持时返回空串。"""
    if sys.platform != "win32":
        return "当前平台非 Windows，不支持 UIA 提权。"
    if not getattr(sys, "frozen", False):
        return SOURCE_MODE_MESSAGE
    return ""

def guard_is_active():
    """本次启动是否由"提权申请"引发（用于防循环）。"""
    return os.environ.get(ELEVATE_GUARD) == "1"

def mark_guarded():
    """标记当前进程是提权启动的。"""
    os.environ[ELEVATE_GUARD] = "1"

def clear_guard():
    """清除标记（下一次用户主动操作时允许再次申请）。"""
    os.environ.pop(ELEVATE_GUARD, None)

def request_elevation(args=None):
    """弹 UAC 申请管理员权限，成功后以管理员身份**启动新实例**。

    :param args: 传给新进程的命令行参数列表（不含 exe 本身）。
    :return: :class:`ElevateResult`

    注意：调用成功时**新进程已在跑**，调用方应立即退出旧进程
    （见 `ui_elevation` 里的调用处），否则会出现两个实例。
    """
    # 源码态必须拒绝：sys.executable 是 python.exe，用 runas 启动它只会
    # 打开一个空解释器，既不是本程序也走不通 UIAccess 流程。
    if not is_supported():
        return ElevateResult(message=unsupported_reason(), error_code=-3)

    exe = sys.executable
    if not exe:
        return ElevateResult(message="无法定位当前程序路径")

    if args is None:
        args = sys.argv[1:]

    try:
        shell32 = ctypes.windll.shell32
        shell32.ShellExecuteW.restype = ctypes.c_void_p
        # lpVerb = "runas" → 触发 UAC 弹窗
        ret = shell32.ShellExecuteW(
            None,              # hwnd
            "runas",           # 提权动词
            exe,               # 目标程序
            _quote_args(args), # 参数
            None,              # 工作目录（继承）
            _SW_SHOWNORMAL,
        )
        code = int(ret) if ret is not None else 0
    except Exception as e:
        return ElevateResult(message="申请提权失败：%r" % (e,), error_code=-1)

    # ShellExecuteW 返回 > 32 为成功；1223 = 用户取消（点了"否"）
    if code > 32:
        return ElevateResult(
            started=True,
            message="已以管理员身份启动新进程",
        )
    if code == _ERROR_CANCELLED:
        return ElevateResult(
            cancelled=True,
            error_code=code,
            message="已取消提权，UIA 提权需要管理员权限才能生效",
        )
    return ElevateResult(
        error_code=code,
        message="提权启动失败（ShellExecute 返回 %d）" % code,
    )

def _quote_args(args):
    """把参数列表拼成命令行字符串，含空格的参数加引号。"""
    out = []
    for a in args or []:
        s = str(a)
        if not s:
            continue
        if " " in s or "\t" in s:
            out.append('"%s"' % s.replace('"', '\\"'))
        else:
            out.append(s)
    return " ".join(out)

def spawn_with_guard(args=None):
    """以提权方式启动新实例，并把"防循环标记"通过命令行传过去。

    ## 两个必须携带的标记，少一个都会出问题

    ### 1. `--elevated-by-app`（防循环）

    提权后的新进程如果再申请提权，会无限弹 UAC。这个标记让
    `main.py` 调 `mark_guarded()`，下一轮不再申请。

    ### 2. `--instance-token=xxx`（交接令牌）

    提权是"启动新进程、旧进程退出"。新进程起来时旧进程还活着、
    **仍然持有单实例互斥体**——注入 DLL 会把它当成用户的重复启动：

        弹窗"程序已在运行" + ExitProcess

    表现为"UIA 提权点了没用，程序自己消失了"。

    令牌让 DLL 认出"这是程序自己在重启"：

        重启前写令牌到交接文件
        → 命令行带上同一个令牌
        → DLL 比对两者，相等就放行

    ⚠ **两个标记缺一不可，而且都必须在启动新进程之前准备好。**
      之前这里调的是 `single_instance.handoff()`（写时间戳），
      那个机制已被令牌取代——旧调用点靠 `try/except` 吞掉了
      `AttributeError`，于是**静默失效**：提权后新进程被 Docker 拦下。
      这种"异常被吞掉、功能悄悄坏掉"的模式要特别警惕。

    ## 为什么用 ShellExecuteW

    提权必须走 `runas` 动词，而它只能通过 `ShellExecuteW` 调用
    （`CreateProcess` 无法指定提权）。也正因如此，参数只能拼成
    一个命令行字符串，不能像 `Popen` 那样传列表。
    """
    a = list(args if args is not None else sys.argv[1:])
    if "--elevated-by-app" not in a:
        a.append("--elevated-by-app")

    # 签发交接令牌：新进程靠它通过 DLL 的单实例检查。
    #
    # 拿不到令牌就**不启动**：新进程必然被 DLL 拦下，
    # 用户会看到"提权后程序不见了"，比不启动更糟。
    try:
        from core import single_instance

        a = single_instance.args_with_token(a)
    except Exception as e:
        import sys as _sys

        _sys.stderr.write("提权前无法签发交接令牌，已中止：%r\n" % (e,))
        return ElevateResult(started=False,
                                message="无法准备实例交接令牌，提权已取消")

    return request_elevation(a)
