"""自动弹出监听：在用户于任意程序中打字时，识别情绪并触发候选条。

架构（键盘钩子 + 独立采样线程，两级分离）：
  * 键盘钩子回调只做最轻的事：记一个可见字符、置一个「有新输入」事件，
    微秒级返回，绝不在钩子里做 UIA/COM 调用，否则全系统打字都会卡；
  * 采样线程被事件唤醒后，先等约 40ms 让刚敲的字符落进控件（消除“多按一键”竞态），
    再节流（默认 200ms 一次）去读「当前焦点控件的真实文本」：
        1. 原生 Win32 编辑框（记事本等，class=Edit/RichEdit）走 WM_GETTEXT——
           亚毫秒级可靠快速路径，确认是原生编辑框时优先使用；
        2. UI Automation（core.uia_text）—— 覆盖浏览器 / Electron / Qt / WPF / UWP 等
           自绘控件，它们不响应 WM_GETTEXT（只能拿到窗口标题等无效文本），
           必须回退到此读取真实输入框内容；
        3. 可见字符缓冲 —— 英文/拼音场景的最后兜底。
  * 只在文本尾部判定情绪，避免整段历史文字把情绪「焊死」；
  * 取「最靠右」命中的情绪（detect_last），保证推荐跟着最新输入走。

防「注入后自我重触发」（三重保险，缺一不可）：
  1. 注入静默期：上屏前由主程序调用 notify_injected()，其后 _inject_quiet 秒内
     完全不采样 —— 挡掉模拟键入 / Ctrl+V 自己敲出来的按键事件；
  2. 剔除已注入文本：采样到的文本会把最近上屏过的颜文字整段删掉再判定。
     颜文字里常含 "?"「哇」等字符，不剔除就会命中「思考」等分类自我循环；
  3. 情绪锁定：某个情绪弹过一次后就锁定，直到它从扫描窗口里消失
     （用户删掉/继续打字把它挤出尾部）或检测到别的情绪，才允许再弹。
"""
import threading
import time
from collections import deque

from PySide6.QtCore import QObject, Signal

from core import emotion_classifier
from core import win_utils

try:
    from core import uia_text
except Exception:  # pragma: no cover - 非 Windows 或 COM 不可用
    uia_text = None


class EmotionMonitor(QObject):
    emotion_detected = Signal(str, str)   # (emotion, source_text)
    trigger_detected = Signal(str, str, bool)  # (output, trigger_word, delete_trigger)
    diagnostic = Signal(str)        # 开发者模式诊断：防重触发/命中原因（仅 DevPage 订阅）

    def __init__(self, triggers=None):
        super().__init__()
        self._listener = None
        self._buffer = ""           # 可见字符缓冲（中文捕获失败时的兜底）
        self._paused = True
        self._max_buf = 60
        self._triggers = triggers   # UserTriggers 实例（可为 None）
        self._trigger_locked = None # 已触发过、暂不重复触发的触发词
        self._scan_tail = 30        # 只在文本尾部这段长度内做情绪判定（取最近输入）
        # 采样线程
        self._thread = None
        self._stop_evt = threading.Event()
        self._typed_evt = threading.Event()
        self._interval = 0.20       # UIA 采样节流间隔（秒）
        self._settle = 0.04         # keydown 后等字符落进控件再读的短暂延迟（消“多按一键”）
        # 一次唤醒后连采几次的“驻留轮询”窗口：中文输入法(IME)在 keydown 后
        # 数十~数百毫秒才把中文落定到控件（如「开心」要等空格上屏），单采一次往往
        # 读不到，必须多采几次直到提交完成，否则就表现为“打完关键词还得再多按一键才弹”。
        self._dwell_count = 6       # 连采次数
        self._dwell_gap = 0.06      # 两次采样之间的间隔（秒）
        # 防重触发
        self._lock = threading.Lock()
        self._locked = None         # 已弹出过、暂不重复弹的情绪
        self._injected = deque(maxlen=8)   # 最近上屏过的颜文字
        self._inject_quiet = 1.5    # 上屏后的静默秒数
        self._quiet_until = 0.0
        # 开发者模式可视化所需的“最近状态”快照（仅读取，不影响主流程）
        self.last_text = ""
        self.last_emotion = ""
        self.last_trigger = ""
        self.last_suppress = ""

    # ---------- 生命周期 ----------
    def start(self):
        if self._listener is not None:
            return
        try:
            from pynput import keyboard as kb
        except Exception:
            return
        self._paused = False
        self._buffer = ""
        self._locked = None

        def on_press(key):
            self._on_press(key)

        self._listener = kb.Listener(on_press=on_press)
        self._listener.start()

        # 每轮启动都用**全新**的停止事件，并把事件对象作为参数交给线程。
        # 旧实现复用同一个 Event（start 里 clear、stop 里 set），若上一轮线程
        # 还没退出就被 clear 掉，它会“复活”继续跑 —— 于是两条采样线程同时存在，
        # 同一次按键被采样两遍、情绪被重复判定。
        stop_evt = threading.Event()
        self._stop_evt = stop_evt
        self._thread = threading.Thread(
            target=self._sample_loop, args=(stop_evt,),
            name="emotion-sampler", daemon=True,
        )
        self._thread.start()

    def stop(self):
        self._stop_evt.set()
        self._typed_evt.set()          # 唤醒采样线程让它退出
        if self._listener is not None:
            try:
                self._listener.stop()
            except Exception:
                pass
            self._listener = None
        th, self._thread = self._thread, None
        if th is not None and th.is_alive():
            th.join(timeout=1.0)       # 等它真正退出，别让下一轮 start 与它并存
        self._paused = True
        self._buffer = ""

    def pause(self):
        self._paused = True
        self._buffer = ""

    def resume(self):
        if self._listener is not None:
            # 面板刚关闭时，目标输入框里往往还留着刚触发过的那句话，
            # 立刻恢复采样会马上又命中一次；给一小段静默期缓冲。
            self._quiet_until = max(self._quiet_until, time.time() + 0.6)
            self._paused = False

    # ---------- 上屏通知（由主程序在注入前调用） ----------
    def notify_injected(self, text):
        """告知监听器「即将把 text 上屏」，用于静默 + 后续剔除，避免自我重触发。"""
        now = time.time()
        with self._lock:
            if text:
                self._injected.append(text)
            self._quiet_until = max(self._quiet_until, now + self._inject_quiet)
            self._buffer = ""

    def notify_shown(self, emotion):
        """面板已因某情绪弹出（含手动场景）——锁定它，避免同一句话反复弹。"""
        with self._lock:
            self._locked = emotion

    # ---------- 键盘钩子（必须极快） ----------
    def _on_press(self, key):
        if self._paused or self._listener is None:
            return
        if time.time() < self._quiet_until:
            # 静默期内的按键多半是注入器自己模拟出来的，不能进缓冲
            return
        ch = None
        if getattr(key, "char", None) and len(key.char) == 1 and key.char.isprintable():
            ch = key.char
        if ch is not None:
            self._buffer = (self._buffer + ch)[-self._max_buf:]
        # 只置事件，重活交给采样线程
        self._typed_evt.set()

    # ---------- 采样线程 ----------
    def _read_focus_text(self, hwnd=None, native=None):
        """按 原生编辑框(WM_GETTEXT) -> UIA -> 字符缓冲 的优先级读取当前输入内容。

        仅当焦点控件确为原生 Win32 编辑框（记事本等，class=Edit/RichEdit）时，
        WM_GETTEXT 才是可靠且亚毫秒级的快速路径，优先使用；
        浏览器 / Electron / Qt / WPF 等自绘控件不响应 WM_GETTEXT，拿到的是窗口标题
        等无效文本，一旦被当作输入内容就会让情绪判定全盘失败（自动弹出失效），
        因此这类控件必须交给 UI Automation（core.uia_text）读取真实输入框文本。

        hwnd / native 可由调用方在「一次按键的连采窗口」内缓存后传入，
        避免每次采样都重复 GetGUIThreadInfo + GetClassNameW（见 _dwell_sample）。
        """
        if hwnd is None:
            hwnd = win_utils.get_focused_control_hwnd()
            native = win_utils.is_native_edit(hwnd) if hwnd else False
        else:
            native = bool(native)
        # 保守判断：只有确认是原生编辑框才走 WM_GETTEXT，否则直接 UIA
        if native:
            try:
                t = win_utils.get_focused_text(self._max_buf)
                if t:
                    return t
            except Exception:
                pass
        if uia_text is not None:
            try:
                # 给 UIA 调用设较短超时：目标程序卡顿时绝不拖死采样线程，
                # 超时即回退到原生 WM_GETTEXT / 字符缓冲，保证自动弹出永不“假死失效”。
                t = uia_text.get_focused_text(self._max_buf, timeout=0.2)
                if t:
                    return t
            except Exception:
                pass
        # 兜底：UIA 不可用（非 Windows / COM 异常）且非原生编辑框时，再试一次 WM_GETTEXT
        if not native:
            try:
                t = win_utils.get_focused_text(self._max_buf)
                if t:
                    return t
            except Exception:
                pass
        return self._buffer

    def _strip_injected(self, text):
        """把最近上屏过的颜文字从采样文本里删掉。

        颜文字里高频出现 "?"、"哇"、"泪" 之类的字符，它们正好也是情绪关键词，
        不删就会形成「上屏 -> 被自己读到 -> 再次弹出」的自激循环。
        """
        if not text:
            return text
        with self._lock:
            recent = list(self._injected)
        for kao in reversed(recent):
            if kao and kao in text:
                text = text.replace(kao, "")
        return text

    def _sample_loop(self, stop_evt):
        while not stop_evt.is_set():
            # 无人打字时阻塞等待，几乎不占 CPU
            if not self._typed_evt.wait(0.5):
                continue
            self._typed_evt.clear()
            if stop_evt.is_set():
                break
            if self._paused:
                continue
            # 上屏静默期：注入器正在模拟按键 / 粘贴，此刻读到的都是自己写的内容
            remain = self._quiet_until - time.time()
            if remain > 0:
                stop_evt.wait(min(remain, 1.0))
                continue
            # 驻留轮询：连采几次，捕捉 IME 组字完成后的中文，
            # 避免“打完关键词还得再多按一键才弹”。
            self._dwell_sample(stop_evt)
            # 节流：一次采样后至少间隔 _interval 再采下一次
            stop_evt.wait(self._interval)

    def _dwell_sample(self, stop_evt):
        """一次唤醒后连采若干次：覆盖 IME 提交中文的滞后窗口。

        进入连采前先算一次焦点 hwnd 与原生判定（一次按键内不会换窗口），
        后续每次采样复用，避免重复 GetGUIThreadInfo + GetClassNameW；
        IME 提交完成后文本会稳定下来，若连续两次采样文本一致说明已上屏，
        提前结束轮询，避免浏览器/Electron 场景下反复做昂贵的 UIA COM 遍历。
        命中情绪即停（已锁定，不再重复打扰）；未命中则继续轮询直到窗口结束。
        """
        hwnd = win_utils.get_focused_control_hwnd()
        native = win_utils.is_native_edit(hwnd) if hwnd else False
        last_text = None
        for _ in range(self._dwell_count):
            if stop_evt.is_set() or self._paused:
                return
            remain = self._quiet_until - time.time()
            if remain > 0:
                stop_evt.wait(min(remain, 1.0))
                return
            # 等刚敲下的字符先落进目标控件再读：keydown 瞬间读取会落后一个字符。
            stop_evt.wait(self._settle)
            try:
                text = self._read_focus_text(hwnd, native)
            except Exception:
                text = self._buffer
            text = self._strip_injected(text)
            if text:
                self._evaluate(text)
            # 已锁定（命中过情绪）则无需继续轮询
            with self._lock:
                if self._locked is not None:
                    return
            # IME 已上屏、文本稳定 -> 无需再采（省去后续昂贵的 UIA 遍历）
            if text and text == last_text:
                return
            last_text = text
            stop_evt.wait(self._dwell_gap)

    # ---------- 情绪判定 ----------
    def _emit_safe(self, signal, *args):
        """安全 emit：底层 C++ 对象已销毁时静默跳过。

        ## 为什么需要

        监听器跑在**后台线程**（pynput）。主窗口关掉、`EmotionMonitor`
        被回收之后，那个线程可能还在处理最后几帧输入，于是：

            RuntimeError: Signal source has been deleted

        实测后果是整个 pytest 进程 access violation 崩掉（不只是这条
        测试失败）。生产环境下则表现为"关窗口时偶尔闪退"。

        Qt 的信号对象被删除后再 emit 就是这个报错，且**无法预先判断**
        （`sip.isdeleted` 并非所有情况都可靠），所以只能 try。
        这不是掩盖问题——监听器本来就该在被回收后安静下来。
        """
        try:
            signal.emit(*args)
            return True
        except RuntimeError:
            return False

    def _evaluate(self, text):
        self.last_text = text
        tail = text[-self._scan_tail:]
        # 触发词片段优先：打字尾部命中用户定义的触发词，直接给出特定输出
        if self._triggers is not None:
            m = self._triggers.match(tail)
            if m is not None:
                out = m["output"]
                with self._lock:
                    if self._trigger_locked == out:
                        self._emit_safe(self.diagnostic, "触发词已锁定，跳过重复弹出：%s" % out)
                        self.last_suppress = "触发词已锁定：%s" % out
                        return      # 同一个输出刚弹过，不重复打扰
                    self._trigger_locked = out
                    self._locked = None   # 触发片段不兼带情绪弹出
                self.last_trigger = out
                self._emit_safe(
                    self.trigger_detected,
                    out, m["trigger"], m["delete_trigger"])
                return
            else:
                with self._lock:
                    self._trigger_locked = None

        # 情绪判定：网络优先、关键词兜底（见 core/emotion_classifier.py）。
        # 网络能整体理解句子，例如「今天一点都不开心」→ 伤心；
        # 纯关键词只会看到"开心"两个字，判反。
        hit = emotion_classifier.shared().detect(tail)
        if hit is None:
            # 扫描窗口里已经没有任何情绪词 -> 解锁，下次命中可以重新弹
            with self._lock:
                if self._locked is not None:
                    self._emit_safe(self.diagnostic, "扫描窗口无情绪词，已解锁情绪")
                self._locked = None
            return
        emotion = hit[0]
        with self._lock:
            if emotion == self._locked:
                self._emit_safe(self.diagnostic, "情绪已锁定，跳过重复弹出：%s" % emotion)
                self.last_suppress = "情绪已锁定：%s" % emotion
                return          # 这个情绪刚弹过且还挂在尾部，不重复打扰
            self._locked = emotion
            self._buffer = ""
        # 直接 emit：跨线程时 Qt 自动排队到主线程，已实测可正确投递。
        # 一并带上触发原句（tail）：在线学习要拿它当训练样本。
        self.last_emotion = emotion
        self._emit_safe(self.emotion_detected, emotion, tail)
