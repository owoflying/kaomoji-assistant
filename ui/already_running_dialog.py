"""重复启动提示：告诉用户"程序已经在运行了"。

## 需求

编译态下再开一个进程时，只弹**一个**「颜文字输入法已启动」窗口，
两个按钮：

    关闭弹窗   —— 什么都不做（用户以为自己开了两个，看一眼就关掉）
    打开主面板 —— 让已经在跑的那个实例把主面板显示出来

## 「有且只有一个」怎么保证

这个提示由**后启动的那个进程**弹出——它拿到锁失败后立刻弹窗、
用户关掉就退出，不存在"多个进程各弹一个"的情况（本进程本身就
只有一个）。

但有一种情况会重复：用户连续双击三次，会弹出两个提示。所以
这里加一个"同屏去重"：弹窗期间用命名互斥体占位，第二个进程
发现已有提示在显示，就不再弹，直接退出。

## 为什么不用 QDialog

这个提示要在**主程序初始化之前**弹出（锁检查在 `main()` 开头），
此时 `QApplication` 可能还没建好。所以用 Win32 原生 `MessageBox`
最简单，也不依赖任何 UI 层。

代价是它不跟随主题——但一个"你已经在运行了"的提示，风格朴素
反而更清楚。
"""
import ctypes
from ctypes import wintypes

#: 提示窗的独占锁名（防止连点弹出多个提示）
_PROMPT_MUTEX = "Global\\KaomojiAssistant.AlreadyRunPrompt.v1"

#: 按钮返回值
IDOK = 1
IDCANCEL = 2

_TITLE = "颜文字输入辅助器"
_TEXT = ("颜文字输入辅助器已经在运行了。\n\n"
         "它可能最小化到了系统托盘（看任务栏右下角，"
         "图标可能被折叠在 ^ 里）。")
_BTN_CLOSE = "关闭弹窗"
_BTN_OPEN = "打开主面板"


def _already_prompting():
    """是否已经有提示窗在显示（连点去重）。"""
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = (
            wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        ERROR_ALREADY_EXISTS = 183
        h = kernel32.CreateMutexW(None, True, _PROMPT_MUTEX)
        if not h:
            return False
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(h)
            return True
        return False          # 本进程持有，弹完由系统在退出时释放
    except Exception:
        return False


def show_already_running():
    """弹出"已在运行"提示。

    :return: 用户是否点了「打开主面板」
    """
    if _already_prompting():
        # 已经有一个提示在显示（用户连点了），不再重复弹
        return False
    # TaskDialog 支持自定义按钮文字；不可用时自动退回 MessageBox
    return _show_task_dialog()


def _show_task_dialog():
    """用 TaskDialog 弹带自定义按钮的提示（失败则退回 MessageBox）。

    TaskDialog 的好处：按钮文字可以自定义，且样式是现代 Windows 风格。
    """
    try:
        comctl = ctypes.WinDLL("comctl32", use_last_error=True)
    except Exception:
        return _show_messagebox()

    class TASKDIALOG_BUTTON(ctypes.Structure):
        _fields_ = [("nButtonID", ctypes.c_int),
                    ("pszButtonText", wintypes.LPCWSTR)]

    class TASKDIALOGCONFIG(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("hwndParent", wintypes.HWND),
            ("hInstance", wintypes.HINSTANCE),
            ("dwFlags", wintypes.DWORD),
            ("dwCommonButtons", wintypes.UINT),
            ("pszWindowTitle", wintypes.LPCWSTR),
            ("pszMainIcon", wintypes.LPCWSTR),
            ("pszMainInstruction", wintypes.LPCWSTR),
            ("pszContent", wintypes.LPCWSTR),
            ("cButtons", wintypes.UINT),
            ("pButtons", ctypes.POINTER(TASKDIALOG_BUTTON)),
            ("nDefaultButton", ctypes.c_int),
            ("cRadioButtons", wintypes.UINT),
            ("pRadioButtons", ctypes.c_void_p),
            ("nDefaultRadioButton", ctypes.c_int),
            ("pszVerificationText", wintypes.LPCWSTR),
            ("pszExpandedInformation", wintypes.LPCWSTR),
            ("pszExpandedControlText", wintypes.LPCWSTR),
            ("pszCollapsedControlText", wintypes.LPCWSTR),
            ("pszFooterIcon", wintypes.LPCWSTR),
            ("pszFooter", wintypes.LPCWSTR),
            ("pfCallback", ctypes.c_void_p),
            ("lpCallbackData", ctypes.c_void_p),
            ("cxWidth", wintypes.UINT),
        ]

    try:
        BTN_CLOSE, BTN_OPEN = 1001, 1002
        arr = (TASKDIALOG_BUTTON * 2)()
        arr[0].nButtonID = BTN_OPEN
        arr[0].pszButtonText = _BTN_OPEN
        arr[1].nButtonID = BTN_CLOSE
        arr[1].pszButtonText = _BTN_CLOSE

        cfg = TASKDIALOGCONFIG()
        cfg.cbSize = ctypes.sizeof(TASKDIALOGCONFIG)
        cfg.hwndParent = None
        cfg.dwFlags = 0x0001 | 0x1000        # TDF_ALLOW_DIALOG_CANCELLATION | TDF_POSITION_RELATIVE_TO_WINDOW
        cfg.dwCommonButtons = 0
        cfg.pszWindowTitle = _TITLE
        cfg.pszMainIcon = None
        cfg.pszMainInstruction = "颜文字输入辅助器已经在运行"
        cfg.pszContent = _TEXT
        cfg.cButtons = 2
        cfg.pButtons = arr
        cfg.nDefaultButton = BTN_OPEN

        pressed = ctypes.c_int(-1)
        comctl.TaskDialogIndirect.argtypes = (
            ctypes.POINTER(TASKDIALOGCONFIG),
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_void_p, ctypes.c_void_p)
        comctl.TaskDialogIndirect.restype = ctypes.HRESULT if hasattr(
            ctypes, "HRESULT") else ctypes.c_long

        hr = comctl.TaskDialogIndirect(cfg, ctypes.byref(pressed),
                                       None, None)
        if hr != 0:
            return _show_messagebox()
        return pressed.value == BTN_OPEN
    except Exception:
        return _show_messagebox()


def _show_messagebox():
    """兜底：普通 MessageBox（按钮文字无法自定义，但至少能提示）。"""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        MB_OK = 0x0
        MB_ICONINFORMATION = 0x40
        MB_TOPMOST = 0x40000
        MB_SETFOREGROUND = 0x10000
        user32.MessageBoxW(
            None, _TEXT + "\n\n（无法显示带按钮的提示框，已退化为普通提示）",
            _TITLE, MB_OK | MB_ICONINFORMATION | MB_TOPMOST
            | MB_SETFOREGROUND)
        return False
    except Exception:
        return False


def wake_existing_instance():
    """唤醒已经运行的实例（让它显示主面板）。"""
    try:
        from core import single_instance

        return single_instance.notify_existing()
    except Exception:
        return False
