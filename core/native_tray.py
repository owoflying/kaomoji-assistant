"""原生 Win32 托盘图标：Qt 的 `QSystemTrayIcon` 不生效时的兜底方案。

## 为什么需要这个

`QSystemTrayIcon.show()` **不保证成功**，而且失败时**不报错**：

    tray.isVisible()      → True      （Qt 只记录"我想显示"）
    tray.geometry()       → QRect()   （全 0 = 系统里根本没有这个图标）

实测某台机器上：`Shell_NotifyIcon(NIM_ADD)` 返回 `FALSE`，
`GetLastError()` 是 **5（ACCESS_DENIED）**，而 Qt 全程静默。
用户看到的就是"程序在跑、热键能用、但托盘没有图标"，
且**没有任何日志线索**。

## 为什么不修 Qt 而是另起一套

`QSystemTrayIcon` 内部用 `Shell_NotifyIcon`，但它把返回值丢了。
我们没法从外面判断它为什么失败，也没法让它重试。

所以这里**直接用 Win32 API 自己注册**：

    * 成功 → 补上了图标，用户正常使用
    * 失败 → 至少拿到错误码，能写进日志、能重试

## 怎么和 Qt 的托盘共存

两条路都试，**先 Qt、后原生**：

    托盘创建 → Qt.show() → 延迟 1.5 秒检查 geometry
             → 是 (0,0,0,0) 就判定失败 → 原生补一个

不直接弃用 Qt 是因为 Qt 那条路在大多数机器上没问题，
而且它自带右键菜单、气泡通知等完整能力。原生这条路只做"图标 + 菜单"。

## 限制

原生托盘不接管 Qt 的 `showMessage()`（气泡通知）。
那条路径在原生模式下降级为**静默**——宁可少一个提示，
也不要因为一个提示让主程序崩掉。
"""
import ctypes
import os
from ctypes import wintypes

#: 自定义消息：托盘图标被点击
WM_TRAY_CALLBACK = 0x8000 + 1

#: 托盘图标 ID（进程内唯一即可）
TRAY_UID = 1

#: NOTIFYICONDATA 用到的标志
NIF_MESSAGE = 0x01
NIF_ICON = 0x02
NIF_TIP = 0x04

#: Shell_NotifyIcon 的动作
NIM_ADD = 0
NIM_MODIFY = 1
NIM_DELETE = 2


class _NOTIFYICONDATA(ctypes.Structure):
    """`NOTIFYICONDATAW` 结构（Windows 2000+ 完整版）。

    字段顺序必须与 SDK 完全一致，否则 `cbSize` 对不上，
    `Shell_NotifyIcon` 会返回 `FALSE` 且错误码可能是 87（参数错误）。
    """

    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


#: Shell_NotifyIcon 的常见错误码 → 中文说明
_ERROR_HINTS = {
    0: "成功",
    5: "拒绝访问（ACCESS_DENIED）：本进程无权与任务栏通信。"
       "常见于以低权限/服务会话运行，或任务栏由更高权限的进程托管。",
    87: "参数错误（INVALID_PARAMETER）：NOTIFYICONDATA 结构或 cbSize 不对。",
    1410: "类已存在（CLASS_ALREADY_EXISTS）。",
}


def explain_error(code):
    """把 `GetLastError()` 翻成人话。"""
    if code in _ERROR_HINTS:
        return _ERROR_HINTS[code]
    return "未知错误（%s）" % (code,)


class NativeTray:
    """用 Win32 API 注册一个托盘图标。

    ## 使用方式

        tray = NativeTray(tip="颜文字输入辅助器", on_click=callback)
        ok, err = tray.show()          # err 是 GetLastError
        ...
        tray.hide()

    `callback(hwnd, msg)` 在图标被点击时**从 Qt 主线程**调用
    （消息由隐藏窗口接收，窗口属于主线程）。
    """

    def __init__(self, tip="", on_click=None, on_menu=None):
        self._tip = tip or ""
        self._on_click = on_click
        self._on_menu = on_menu
        self._hwnd = None
        self._hicon = None
        self._wndproc_ref = None
        self._class_name = None
        #: Qt 图标（由 set_qicon 设置，用于转成 HICON）
        self._qicon = None
        self.visible = False
        self.last_error = 0

    # ------------------------------------------------------------ 窗口
    def _ensure_window(self):
        """建一个隐藏窗口接收托盘回调消息。"""
        if self._hwnd:
            return self._hwnd

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        # ⚠ 必须显式声明签名。
        #
        # ctypes 默认把返回值当 `c_int`（32 位），而 HWND/HINSTANCE 是
        # 64 位指针。不声明的话在 64 位 Windows 上返回值会被**截断**，
        # 表现为"调用成功但返回 0"——这正是本模块最初死活建不出窗口、
        # 且 `GetLastError()` 一直是 0 的原因（根本没失败，是结果丢了）。
        user32.RegisterClassW.restype = wintypes.ATOM
        user32.RegisterClassW.argtypes = [ctypes.c_void_p]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
            wintypes.DWORD, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
        user32.DefWindowProcW.restype = ctypes.c_ssize_t
        user32.DefWindowProcW.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]

        WNDPROC = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
            wintypes.WPARAM, wintypes.LPARAM)

        def _proc(hwnd, msg, wparam, lparam):
            try:
                if msg == WM_TRAY_CALLBACK:
                    # lparam 低字是鼠标消息
                    #
                    # ⚠ 只处理**抬起**事件，不处理按下。
                    #
                    # 原来写的是 `ev in (0x0205, 0x0204)`，注释还标成
                    # "RCLICK/LCLICK" —— 但这两个其实是：
                    #
                    #     0x0204 = WM_RBUTTONDOWN  （右键按下）
                    #     0x0205 = WM_RBUTTONUP    （右键抬起）
                    #
                    # 于是**一次右键会触发两次回调**：按下一次、抬起一次。
                    # 每次都会排一个"弹菜单"，两个 QMenu.popup 前后脚叠在一起，
                    # 加上自绘玻璃重绘，表现就是右键瞬间剧烈卡顿直到崩溃。
                    #
                    # 正确做法：和 Windows 的惯例一致，只在**抬起**时响应。
                    # 右键用 WM_RBUTTONUP(0x0205)，左键用 WM_LBUTTONUP(0x0202)。
                    ev = lparam & 0xFFFF
                    if ev in (0x0205, 0x0202) and self._on_click:
                        self._on_click(hwnd, ev)
                return user32.DefWindowProcW(hwnd, msg, wparam, lparam)
            except Exception:
                # ⚠ 异常时**仍要**调用 DefWindowProcW，不能直接 return 0。
                #
                # 窗口过程必须为它不认识的每条消息把处理交回系统：
                # `DefWindowProcW` 负责默认行为（移动/缩放/关闭/滚动…）。
                # 直接 return 0 等于声称"我处理过了，而且结果是 FALSE"——
                # 系统会认为这条消息处理失败，某些场景下会产生连锁问题
                # （消息积压、窗口状态异常）。
                #
                # 在 `WM_TRAY_CALLBACK` 这种自定义消息上无所谓，
                # 但这个窗口过程同时要处理系统消息。
                try:
                    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)
                except Exception:
                    return 0

        # 必须持有引用，否则回调被 GC 带走 → 收到消息时进程崩溃
        self._wndproc_ref = WNDPROC(_proc)

        class _WNDCLASS(ctypes.Structure):
            _fields_ = [
                ("style", wintypes.UINT),
                ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
            ]

        hinst = kernel32.GetModuleHandleW(None)
        # 类名带 PID，避免多个实例共用同一个窗口类（第二次注册会失败）
        self._class_name = "KaoNativeTray_%d" % os.getpid()
        wc = _WNDCLASS(0, self._wndproc_ref, 0, 0, hinst,
                       None, None, None, None, self._class_name)
        ctypes.set_last_error(0)
        if not user32.RegisterClassW(ctypes.byref(wc)):
            err = ctypes.get_last_error()
            # ERROR_CLASS_ALREADY_EXISTS(1410) 说明之前注册过，可以继续用
            if err != 1410:
                raise OSError(err or -1, "RegisterClassW 失败")

        # 消息专用窗口：不可见，尺寸 0
        ctypes.set_last_error(0)
        # 注意：hInstance 必须传**注册窗口类时用的那个**，否则
        # ERROR_CANNOT_FIND_WND_CLASS(1407)。
        hwnd = user32.CreateWindowExW(
            0, self._class_name, "KaoNativeTray", 0,
            0, 0, 0, 0, None, None, hinst, None)
        if not hwnd:
            # 一定要把真实错误码带出来：5=拒绝访问 / 1407=找不到窗口类
            # / 87=参数错误。没有错误码就没法判断下一步。
            raise OSError(ctypes.get_last_error(),
                          "CreateWindowExW 失败")
        self._hwnd = hwnd
        return hwnd

    # ------------------------------------------------------------ 图标
    def _load_icon(self):
        """把 QIcon 转成 HICON。

        传了 QIcon 就用它（保证和程序其它地方的图标一致）；
        没传或转换失败则退回系统默认图标——**有图标总比没有强**。
        """
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.LoadIconW.restype = wintypes.HICON
        user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
        try:
            if self._qicon is not None and not self._qicon.isNull():
                for size in (32, 24, 16):
                    pm = self._qicon.pixmap(size, size)
                    if not pm.isNull():
                        h = pm.toImage().toHICON() if hasattr(pm, "toHICON") else None
                        if h:
                            return h
        except Exception:
            pass
        # 兜底：系统应用程序图标
        return user32.LoadIconW(None, ctypes.c_wchar_p(32512))

    def set_qicon(self, qicon):
        """设置 Qt 图标（用于转成 HICON）。"""
        self._qicon = qicon

    # ------------------------------------------------------------ 注册
    def show(self):
        """注册托盘图标。

        :return: `(ok, err)`；`ok=False` 时 `err` 是 `GetLastError()`
        """
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.Shell_NotifyIconW.argtypes = [
            wintypes.DWORD, ctypes.POINTER(_NOTIFYICONDATA)]
        shell32.Shell_NotifyIconW.restype = wintypes.BOOL

        try:
            hwnd = self._ensure_window()
        except OSError as e:
            # errno 是 CreateWindowExW / RegisterClassW 的真实错误码
            code = e.errno if isinstance(e.errno, int) else -1
            self.last_error = code
            return False, code
        except Exception:
            self.last_error = -1
            return False, -1

        self._hicon = self._load_icon()

        nid = _NOTIFYICONDATA()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATA)
        nid.hWnd = hwnd
        nid.uID = TRAY_UID
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY_CALLBACK
        nid.hIcon = self._hicon or 0
        nid.szTip = (self._tip or "")[:127]

        ctypes.set_last_error(0)
        ok = shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
        err = ctypes.get_last_error()
        self.last_error = err
        self.visible = bool(ok)
        return bool(ok), err

    def hide(self):
        """注销托盘图标。"""
        if not self._hwnd:
            return True
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        nid = _NOTIFYICONDATA()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATA)
        nid.hWnd = self._hwnd
        nid.uID = TRAY_UID
        ok = shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        self.visible = False
        return bool(ok)


#: 完整性级别 RID → 名字
_INTEGRITY_NAMES = {
    0x0000: "Untrusted",
    0x1000: "LOW",
    0x2000: "MEDIUM",
    0x3000: "HIGH",
    0x4000: "SYSTEM",
}


def _integrity_of_pid(pid):
    """查某个进程的完整性级别 RID；任何异常都返回 None。

    ## 实现要点（踩过的坑）

    1. **必须先取缓冲区长度**。`GetTokenInformation(..., None, 0, &len)`
       按设计会返回 FALSE 并填好 `len`——这是"探测需要多大"的标准用法，
       **不是失败**。若不检查 `len`，拿到的就是 0 长度缓冲区，
       后面解引用空指针会直接让进程**硬崩**（不是 Python 异常，
       连 traceback 都没有）。

    2. **`TOKEN_MANDATORY_LABEL` 的布局**是两个字段：
       `SID_AND_ATTRIBUTES { PSID Sid; DWORD Attributes; }`。
       所以第二个字段是 PID 指针，用 `void_p` 数组取 [1] 是对的，
       但前提是缓冲区真的够大。

    3. **SID 的子权限**用 `GetSidSubAuthority(psid, n-1)` 取。
       SID 结构是 `[rev(1)][count(1)][authority(6)][sub0..subN]`，
       完整性级别是**最后一个**子权限。
    """
    import ctypes
    from ctypes import wintypes

    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    adv.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    adv.GetTokenInformation.restype = wintypes.BOOL
    adv.OpenProcessToken.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    adv.OpenProcessToken.restype = wintypes.BOOL
    adv.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    adv.GetSidSubAuthorityCount.restype = ctypes.c_void_p
    adv.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    adv.GetSidSubAuthority.restype = ctypes.c_void_p
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]

    # PROCESS_QUERY_LIMITED_INFORMATION：普通用户也能打开同会话其它进程
    h = k32.OpenProcess(0x1000, False, pid)
    if not h:
        return None
    th = wintypes.HANDLE()
    if not adv.OpenProcessToken(h, 0x0008, ctypes.byref(th)):   # TOKEN_QUERY
        k32.CloseHandle(h)
        return None
    try:
        # 第一次调用只为拿长度（返回 FALSE 是正常的）
        sz = wintypes.DWORD(0)
        adv.GetTokenInformation(th, 25, None, 0, ctypes.byref(sz))  # 25=Integrity
        if sz.value <= 0:
            return None
        buf = ctypes.create_string_buffer(sz.value)
        if not adv.GetTokenInformation(
                th, 25, ctypes.cast(buf, ctypes.c_void_p),
                sz.value, ctypes.byref(sz)):
            return None
        # TOKEN_MANDATORY_LABEL = { PSID Sid; DWORD Attributes; }
        psid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        if not psid:
            return None
        cp = adv.GetSidSubAuthorityCount(psid)
        if not cp:
            return None
        n = ctypes.cast(cp, ctypes.POINTER(ctypes.c_ubyte))[0]
        if n == 0:
            return None
        vp = adv.GetSidSubAuthority(psid, n - 1)
        if not vp:
            return None
        return ctypes.cast(vp, ctypes.POINTER(wintypes.DWORD))[0]
    except Exception:
        return None
    finally:
        k32.CloseHandle(th)
        k32.CloseHandle(h)


def integrity_level(pid=None):
    """本进程（或指定进程）的完整性级别名，如 `MEDIUM`。"""
    import os

    rid = _integrity_of_pid(os.getpid() if pid is None else pid)
    if rid is None:
        return "?"
    return _INTEGRITY_NAMES.get(rid, hex(rid))


def taskbar_integrity():
    """任务栏（explorer）的完整性级别名。

    ## 为什么关心它

    托盘注册 = 向任务栏发消息。发件人完整性**低于**收件人时，
    Windows 的 UIPI 会直接拒绝（`ACCESS_DENIED`）。
    所以"本进程 LOW / 任务栏 MEDIUM"就是托盘不出现的充分解释。
    """
    import ctypes
    from ctypes import wintypes

    u = ctypes.WinDLL("user32")
    u.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    h = u.FindWindowW("Shell_TrayWnd", None)
    if not h:
        return ""
    pid = wintypes.DWORD()
    u.GetWindowThreadProcessId(h, ctypes.byref(pid))
    rid = _integrity_of_pid(pid.value)
    if rid is None:
        return "?"
    return _INTEGRITY_NAMES.get(rid, hex(rid))


def probe_register():
    """试着注册一次托盘图标，验完立刻注销。

    :return: `(ok, error_code)`

    不影响正在使用的托盘：注册用独立的 uID 和窗口，
    完成后马上 `NIM_DELETE`。
    """
    t = NativeTray(tip="probe")
    ok, err = t.show()
    if ok:
        t.hide()
    return ok, err


#: 完整性级别的数值（用于比较高低）
_RID_LOW = 0x1000
_RID_MEDIUM = 0x2000


def needs_integrity_raise():
    """本进程是否因为完整性低于任务栏而**必然**注册不了托盘。

    :return: `(True, 原因)` / `(False, "")`

    ## 为什么先判这个再谈修复

    这不是"可能有问题"，而是**确定性失败**：

        文件带 `Mandatory Label\\Low` → 进程必然 Low
        任务栏是 Medium → UIPI 禁止 Low 向 Medium 发消息
        `Shell_NotifyIcon` 必然返回 ACCESS_DENIED(5)

    也就是说，这种情况下重试、换 API、改参数都没用，
    唯一出路是**换一个完整性的进程**。

    ## 判断依据

        本进程 RID >= 任务栏 RID  → 正常，不用管
        本进程 RID <  任务栏 RID  → 必然失败

    只比较 RID 而不写死"必须 Medium"：若任务栏本身是 High
    （某些系统加固配置），本进程也必须是 High 才行。
    """
    import os

    me_rid = _integrity_of_pid(os.getpid())
    if me_rid is None:
        return False, ""
    tb_rid = _integrity_of_pid(_taskbar_pid())
    if tb_rid is None:
        return False, ""
    if me_rid >= tb_rid:
        return False, ""
    return True, ("本进程完整性 %s 低于任务栏 %s，"
                  "托盘注册必然被拒绝"
                  % (_INTEGRITY_NAMES.get(me_rid, hex(me_rid)),
                     _INTEGRITY_NAMES.get(tb_rid, hex(tb_rid))))


def _taskbar_pid():
    """任务栏窗口所属的 PID；找不到返回 0。"""
    import ctypes
    from ctypes import wintypes

    u = ctypes.WinDLL("user32")
    u.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    h = u.FindWindowW("Shell_TrayWnd", None)
    if not h:
        return 0
    pid = wintypes.DWORD()
    u.GetWindowThreadProcessId(h, ctypes.byref(pid))
    return pid.value
