"""单实例锁：同一时刻只允许一个程序实例在跑。

## 要解决什么

用户双击了两次图标、或者开机自启 + 手动启动撞在一起，会出现**多个
进程**：多个托盘图标、多个热键监听（互相抢键）、多个情感监听线程，
行为完全不可预测。

## 为什么不是简单的命名互斥体

本项目有个特殊情况：**UIA 提权会启动新进程**。

    main.py 启动
      → 检测到需要 uiAccess
      → ShellExecuteW 以管理员身份启动**新进程**（带 --elevated-by-app）
      → 旧进程退出

如果在 `main()` 一开头就抢锁，提权后的新进程启动时旧进程可能还没
退出，新进程就被判成"重复启动"而自杀——**UIA 功能直接炸掉**。

（这正是用户特意提醒"别把 uia 功能搞炸了"的原因。）

所以设计上必须区分两件事：

    A. 「已有实例在跑」→ 拦截并提示
    B. 「我主动在交接给提权后的自己」→ 放行

## 做法

### 1. 锁用 Ptych 的命名互斥体（全局命名空间）

`Global\\<name>` 让不同会话（比如提权前后）能互相看见。
用普通 `Local\\` 的话，管理员进程和普通进程看到的锁是两把，就没用了。

### 2. 交接用"标记 + 短暂宽容期"

提权前调用 `handoff()`：

    * 记下"我要交接了"（写临时标记文件 + 记录时间戳）
    * 然后旧进程正常退出

新进程启动时如果发现标记在**宽限期（如 15 秒）内**，
就不做拦截，直接接管锁。

### 3. 只拦截"真正重复"的情况

    owner 不存在 / 已退出   → 拿锁成功，正常启动
    有 owner 且不是交接中   → 拦截，提示用户
    有 owner 但在交接宽限期内 → 放行（提权重启）

## 编译态与源码态

需求明确是**编译态**才拦截（源码态并发运行是开发常态，不该被打断）。
`is_frozen()` 判断；源码态直接放行。
"""
import os
import sys
import time

#: 互斥体名字（全局命名空间，跨权限级别可见）
MUTEX_NAME = "Global\\KaomojiAssistant.SingleInstance.v1"

#: 交接宽限期（秒）。提权重启时，新进程要在这段时间内接管锁。
#:
#: 太短：提权慢一点（UAC 弹窗等用户点确定）就超时，新进程被拦。
#: 太长：真的重复启动时，用户要等这么久才会被拦。
#:
#: 30 秒覆盖"UAC 弹窗停留 + 启动耗时"，足够宽松；而真正的重复启动
#: 通常发生在几秒内，仍能被拦住。
HANDOFF_GRACE = 30.0

#: 交接标记文件（放在数据目录，跨进程共享）
_HANDOFF_FILE = "instance_handoff.txt"

#: 互斥体句柄（进程内保持，退出时由系统释放）
_handle = None


def is_frozen():
    """当前是否运行在打包后的 exe 里。"""
    return bool(getattr(sys, "frozen", False))


def _handoff_path():
    try:
        from core.runtime import app_data_dir

        return os.path.join(app_data_dir(), _HANDOFF_FILE)
    except Exception:
        return os.path.join(os.path.expanduser("~"),
                            ".kaomoji_handoff.txt")


def handoff():
    """声明"我要把控制权交给下一个进程"（任何重启前都要调）。

    ## 哪些地方必须调

    本项目有三条"自己重启自己"的路径，它们都会在新进程起来之后才
    退出旧进程（存在**并存窗口期**）：

        1. UIA 提权      main.py → spawn_with_guard → 新进程带 --elevated-by-app
        2. 模拟升级      开发者页 → restart_with_update_popup
        3. 应用更新      updater_install → 脚本替换后重新拉起

    如果这些路径不标记交接，新进程启动时看到锁还在，就会判定
    "已有实例在运行"而自杀——**UIA 提权直接失效、更新后程序打不开**。

    所以 `handoff()` 必须在这三条路径**启动新进程之前**调用。

    写一个带时间戳的标记，让下一个启动的进程知道这次不是
    "用户重复双击"，而是程序自己在重启。
    """
    try:
        path = _handoff_path()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("%.3f\n" % time.time())
        return True
    except Exception:
        return False


def handoff_and_spawn(fn, *args, **kwargs):
    """先标记交接，再执行"启动新进程"的动作。

    把"标记 + 启动"绑在一起，避免调用方漏掉标记。用法：

        handoff_and_spawn(subprocess.Popen, args, env=env)

    :return: `fn` 的返回值
    """
    handoff()
    return fn(*args, **kwargs)


def _recent_handoff():
    """最近是否刚做过交接（宽限期内）。

    :return: 剩余宽限秒数；不在宽限期返回 0
    """
    try:
        with open(_handoff_path(), "r", encoding="utf-8") as f:
            ts = float(f.read().strip() or 0)
    except Exception:
        return 0.0
    left = HANDOFF_GRACE - (time.time() - ts)
    return left if left > 0 else 0.0


def clear_handoff():
    """消费掉交接标记（新进程接管成功后调用，避免影响下次启动）。"""
    try:
        os.remove(_handoff_path())
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 互斥体
# ---------------------------------------------------------------------------

def _create_mutex():
    """创建/打开命名互斥体。

    :return: (句柄, 是否已存在)
    """
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = (
        wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    kernel32.CreateMutexW.restype = wintypes.HANDLE

    ERROR_ALREADY_EXISTS = 183
    h = kernel32.CreateMutexW(None, True, MUTEX_NAME)
    err = ctypes.get_last_error()
    if not h:
        raise OSError("CreateMutexW 失败：%d" % err)
    return h, (err == ERROR_ALREADY_EXISTS)


def acquire():
    """尝试获取单实例锁。

    :return: `(ok, reason)`

        * `(True, "frozen-off")`  —— 源码态，不拦截
        * `(True, "acquired")`    —— 拿到锁
        * `(True, "handoff")`     —— 提权重启中，放行
        * `(False, "already")`    —— 已有实例在跑
        * `(True, "error")`       —— 锁机制本身不可用，放行（不能因为
                                     锁坏了让程序完全打不开）
    """
    global _handle

    if not is_frozen():
        # 源码态并发运行是开发常态，不拦
        return True, "frozen-off"

    try:
        h, existed = _create_mutex()
    except Exception:
        # 锁机制不可用时**放行**：宁可多开，也不能让程序打不开
        return True, "error"

    if not existed:
        _handle = h
        clear_handoff()
        return True, "acquired"

    # 已存在：判断是不是我们自己正在交接
    grace = _recent_handoff()
    if grace > 0:
        # 提权重启：放行，并把锁接管过来
        _handle = h
        clear_handoff()
        return True, "handoff"

    # 真正的重复启动：放开这把新建的句柄，避免影响现有实例
    try:
        import ctypes

        ctypes.windll.kernel32.CloseHandle(h)
    except Exception:
        pass
    return False, "already"


def notify_existing():
    """告诉**已经运行的那个实例**：有人又启动了一次，请把主面板显示出来。

    用一个命名事件（`OpenEventW`）实现最省事：现有实例在等待这个
    事件，新实例 SetEvent 一下即可。找不到事件就静默失败——
    新进程本身马上就要退出，弹不出提示也不影响使用。
    """
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenEventW.argtypes = (
            wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
        kernel32.OpenEventW.restype = wintypes.HANDLE
        kernel32.SetEvent.argtypes = (wintypes.HANDLE,)
        kernel32.SetEvent.restype = wintypes.BOOL

        EVENT_MODIFY_STATE = 0x0002
        h = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, _WAKE_EVENT)
        if not h:
            return False
        try:
            return bool(kernel32.SetEvent(h))
        finally:
            kernel32.CloseHandle(h)
    except Exception:
        return False


#: 唤醒事件名（与互斥体同一命名空间）
_WAKE_EVENT = "Global\\KaomojiAssistant.Wake.v1"


def create_wake_event():
    """由**第一个**实例创建唤醒事件，并返回句柄（调用方负责保留）。"""
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateEventW.argtypes = (
            wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
        kernel32.CreateEventW.restype = wintypes.HANDLE
        # 手动重置 = False（自动重置），初始未触发
        return kernel32.CreateEventW(None, False, False, _WAKE_EVENT)
    except Exception:
        return None


def release():
    """释放锁（正常退出时调用；进程崩了系统也会自动释放）。"""
    global _handle
    h, _handle = _handle, None
    if h is None:
        return
    try:
        import ctypes

        ctypes.windll.kernel32.CloseHandle(h)
    except Exception:
        pass
