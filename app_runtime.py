"""应用装配层：把配置、核心组件、窗口、托盘、热键接线成一个可运行的应用。

为什么不再写在 `main()` 里：原先入口函数一个人干了 400 多行，内部十几个闭包
互相引用（`on_selected` 调 `_apply_trigger_with_delete`、`apply_settings` 调
`_warn_uia_once`、主题轮询回调又要摸 `menu`/`window`/`unified`），结果是
**无法单独测试任何一个环节**，也没法说清某个函数到底依赖哪些组件。
现在这些状态与行为成为实例属性/方法，`main()` 只负责"建窗口程序 → 交给运行时 →
进事件循环"。

装配顺序是有讲究的（改动前请先读）：
  1. UIA 提权必须最早——它可能直接重启进程，后面的组件都不必建；
  2. 插件必须在 UserState 之前加载——插件提供的颜文字要进「最近/收藏」白名单；
  3. 托盘最后建——插件 UI 能力（托盘气泡）需要它已就绪，故用后置注入
     （`plugins.set_ui_hooks`）而不是构造参数；
  4. 「欢迎更新」弹窗与插件 startup 事件都用 `QTimer.singleShot(0)` 投递，
     靠投递顺序保证前者先弹，避免两个模态框抢焦点。
"""
from PySide6.QtCore import QObject, QTimer, Qt, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMessageBox, QSystemTrayIcon

from core import autostart, runtime, uia_elevation, win_utils
from core.app_icon import make_icon
from core.applog import LOG_BUFFER, append_log
from core.config_store import DEFAULT_CONFIG, save_config
from core.emotion_monitor import EmotionMonitor
from core.hotkey import NativeHotkeyManager
from core.injector import KaomojiInjector
from core.kaomoji_data import KaomojiData
from core.plugins import PluginManager
from core.ui_registry import UiRegistry
from core.user_kaomoji import UserKaomoji
from core.user_state import UserState
from core.user_triggers import UserTriggers
from ui.log_viewer import show_log_viewer
from ui.picker_window import PickerWindow
from ui.plugin_ui_hooks import build_ui_hooks
from ui.unified_window import UnifiedSettingsWindow
from ui.win11_theme import (
    resolve_theme_name, set_app_theme, system_theme_name,
    resolved_mode_of,
)
from ui.theme_manager import build_theme
from ui.theme_controller import ThemeController

try:                                    # 判断窗口 C++ 对象是否仍然有效
    from shiboken6 import isValid as shiboken_is_valid
except Exception:                       # pragma: no cover - 极端环境兜底
    def shiboken_is_valid(obj):
        try:
            return bool(obj)
        except RuntimeError:
            return False

try:
    from core import uia_text   # 浏览器/Electron 读取真实焦点文本；非 Windows 下为 None
except Exception:               # pragma: no cover - COM 不可用
    uia_text = None

HOTKEY_DEFAULT = DEFAULT_CONFIG["hotkey"]
# 「跟随系统」主题的轮询间隔：系统主题变化没有可靠的回调，只能低频轮询
SYSTEM_THEME_POLL_MS = 3000

#: 只影响「绘制」而不影响「布局/控件结构」的配置项。
#:
#: 这类改动走 `refresh_visuals()`（只重绘）而不是 `apply_config()`
#: （重贴 QSS + 刷全部子页，实测 ≈320ms）。用户拖动不透明度滑块时
#: 每一档都走全量刷新会明显卡顿。
_LIGHT_CHANGE_KEYS = frozenset({
    "panel_alpha",   # 面板不透明度：只影响 paintEvent 的合成图
    "opacity",       # 候选条不透明度：只影响窗口透明度
    # ---- 背景材质参数 ----
    #
    # 这些只影响窗口 `paintEvent` 的合成图，**不需要**重贴 QSS、
    # 也不需要重建设置页控件。之前它们落不进这个集合，于是调一下
    # 材质走的是全量刷新（重贴 321 条 QSS 规则 + 刷所有子页，
    # 实测 ≈320ms 起），表现为"切材质卡好久"。
    "material_enabled",
    "material_type",
    "material_strength",
    "material_saturate",
    "material_brightness",
    "material_dim",
    "material_image_opacity",
})

def _glass_enabled(config):
    """材质开启 → 控件用玻璃样式（底色透、边框高光）。

    判定收敛到 `ui.material_composer.material_active()`——全项目只此一处。
    （这条判断曾经在四个文件里各写了一遍，任何一处改口径另外三处都不会跟，
    表现为"设置页说开了，但某个窗口没反应"。）
    """
    try:
        from core.theme_profile import resolve
        from ui.material_composer import material_active
        from ui.window_material import background_path

        prof = resolve(config or {}, "main")
        return material_active(prof, background_path())
    except Exception:
        return False

def _apply_tooltip_palette(app, theme):
    """把主题交给自绘 tooltip（并保留调色板兜底）。

    ## 为什么最后改成完全自绘

    原生 `QToolTip` 在 Windows 上有两个治不好的毛病，前前后后试了三种方案：

    1. **QSS 的 `QToolTip {{}}` 规则不生效** —— 它是原生弹出窗口，
       Qt 绘制时优先取 QPalette，QSS 被跳过。改 QPalette 能救文字，
       但救不了背景。

    2. **系统阴影变成黑块** —— 实测枚举窗口能看到：

           Qt6111QWindowToolTipDropShadowSaveBits   423x33
           SysShadow                                428x38

       `SysShadow` 是 Windows 给带 `CS_DROPSHADOW` 风格的窗口画的系统阴影。
       Qt 的 tooltip 默认带这个风格，同时又设半透明背景，两边打架，
       阴影就变成**一条纯黑块**露在提示框外面。

       试过用事件过滤器在显示后补 `Qt.NoDropShadowWindowHint`——**无效**，
       窗口类风格在创建时就定了，改 flag 不会让 Windows 收回阴影。

    所以最终方案是 `ui/fluent_tooltip.py` 的**完全自绘气泡**：
    纯 Qt 绘制、无边框、无系统阴影，颜色 100% 由主题决定。
    事件过滤器会吃掉原生 tooltip（返回 True），业务代码的
    `setToolTip(...)` 一行都不用改。

    ## 这里还要设 palette 吗

    要。有些老路径（比如插件里自己 new 的 QToolTip）可能绕过过滤器；
    设了调色板至少不会出现"黑底黑字"这种完全看不见的情况。
    """
    try:
        from PySide6.QtGui import QColor, QPalette
        from core.theme_presets import parse_color

        pal = app.palette()
        bg = parse_color(theme.card) or (255, 255, 255, 1.0)
        fg = parse_color(theme.text) or (0, 0, 0, 1.0)
        pal.setColor(QPalette.ToolTipBase,
                     QColor(int(bg[0]), int(bg[1]), int(bg[2])))
        pal.setColor(QPalette.ToolTipText,
                     QColor(int(fg[0]), int(fg[1]), int(fg[2])))
        # ⚠ 只改 ToolTipBase / ToolTipText，**不要**动 Window / WindowText：
        # 那两个是全局窗口色，改了会影响所有没写样式的原生窗口
        # （包括文件对话框、消息框），副作用远大于收益。
        app.setPalette(pal)
    except Exception:
        # 调色板设置失败不该影响主题切换本身
        pass

    # 装自绘 tooltip（幂等）。provider 每次取**当前**主题对象，
    # 所以主题切换后新弹出的提示自动是新配色，不用重新安装。
    try:
        from ui.fluent_tooltip import install_tooltips

        install_tooltips(app, lambda: getattr(app, "_kao_theme_obj", None)
                         or theme)
        app._kao_theme_obj = theme
    except Exception:
        pass

def _valid_item_pool(data, user_kao, triggers):
    """「合法条目」集合：内置库 + 插件数据源 + 我的颜文字 + 快捷短语输出。

    这是 UserState 的「自净」白名单：不在集合里的最近使用/收藏/统计条目会被丢弃。
    快捷短语的输出必须算进来 —— 它们同样是用户真的上屏过的内容，漏掉就会出现
    「统计里明明有，重启后凭空少了几条」。
    """
    pool = list(data.get_items()) + list(user_kao.get_all())
    if triggers is not None:
        pool += triggers.outputs()
    return pool

class DevEventBus(QObject):
    """开发者模式事件总线：把核心组件的关键事件聚合为统一信号，供开发者标签页订阅。

    event: (level, source, message)
    """
    event = Signal(str, str, str)

    def log(self, level, source, message):
        self.event.emit(level, source, message)


class AppRuntime:
    """持有全部运行期组件，并负责它们之间的信号接线与配置应用。"""

    def __init__(self, app, config):
        self.app = app
        self.config = config          # 权威配置字典：**原地更新**，引用始终不变

        # ---- 崩溃兜底（始终开启）----
        #
        # 异常不再静默：写日志 + 弹窗告知 + 可导出诊断报告。
        # 这里注入弹窗回调（无头/测试环境里 UI 层可能还没准备好，
        # 回调内部会兜住异常，不影响安装）。
        self._install_crash_guard()
        # 配置变更通道：显式声明意图，不靠 diff 推断
        try:
            self._register_config_handlers()
        except Exception as e:
            append_log("error", "config", "配置通道注册失败：%r" % (e,))
        # 监听"另一个进程请求显示主面板"（单实例锁的配套能力）
        try:
            self._install_wake_listener()
        except Exception as e:
            append_log("warn", "app", "唤醒监听安装失败：%r" % (e,))
        # 动画开关集中读取（core/anim_settings 缓存配置引用）
        try:
            from core import anim_settings

            anim_settings.install(self.config)
        except Exception:
            pass

        self._uia_warn_shown = False
        #: 情绪推荐"已展示待确认"：(emotion, source_text)。
        #: 面板关闭时若它还在，说明用户没采用这次推荐 → 弱负反馈。
        self._pending_emotion = None
        #: 自动更新的延迟检查定时器（可被"关闭自动更新"取消）
        self._auto_update_timer = None
        self._log_viewer = None
        # 上一次真正贴到 QApplication 上的样式串，**仅用于幂等短路**。
        # ⚠ 它不再代表"当前主题是什么"——那是 theme_ctrl 的职责。
        self._applied_style = None
        #: 主题唯一权威源。所有窗口从这里取主题，不要自己 build/cache。
        self.theme_ctrl = ThemeController(self.config)
        self.theme_ctrl.changed.connect(self._on_theme_changed)
        # 让主线程槽能取到排队中的弹窗回调（见 _dispatch_to_main）
        self.theme_ctrl._dispatch_owner = self

        self.data = None
        self.plugins = None
        self.user_kao = None
        self.triggers = None
        self.state = None
        self.injector = None
        self.hotkey = None
        self.monitor = None
        self.bus = None
        self.window = None            # 候选条
        self.unified = None           # 统一主面板
        self.tray = None
        self.menu = None

        # 系统主题轮询（仅「跟随系统」模式启用）
        self._last_system_theme = system_theme_name()
        self._system_theme_timer = QTimer(app)
        self._system_theme_timer.setInterval(SYSTEM_THEME_POLL_MS)
        self._system_theme_timer.timeout.connect(self._check_system_theme)

        self._build()

    # ------------------------------------------------------------------
    # 装配
    # ------------------------------------------------------------------
    def _build(self):
        self._ensure_uiaccess_at_startup()
        # 完整性自检必须**早于托盘**：低于任务栏时托盘必然注册失败，
        # 能重启就先重启，别等建完了再发现没有图标。
        self._ensure_integrity_at_startup()
        self._apply_initial_theme()
        self._sync_autostart()
        self._build_core()
        self._build_windows()
        self._wire_components()
        self._build_tray()
        self._update_system_theme_watcher()
        self._schedule_startup_hooks()
        self._start_services()
        self._install_quit_hooks()

    def _ensure_uiaccess_at_startup(self):
        """配置开启「使用 UIA 提权」时，在启动期为自身进程尝试 UIAccess。

        成功时会以 UIAccess 令牌重启自身（本进程随即退出），失败/未开启时
        零副作用——函数内部先读配置。
        """
        uia_elevation.ensure_uiaccess(self.config, append_log)

    def _ensure_integrity_at_startup(self):
        """检测到完整性低于任务栏时，尝试重启自身以拿到正常级别。

        ## 要解决什么

        `Shell_NotifyIcon` 返回 `ACCESS_DENIED` 时托盘完全隐身，而 Qt 不报错
        ——用户只看到"程序在跑、热键能用、就是没有图标"。能提前判断出
        "必然失败"，就该在建托盘之前处理。

        ## ⚠ 抬升失败时**绝不能退出程序**

        最初的实现是"重启成功就退出当前进程"。但一旦重启本身有问题
        （新进程拿不到交接令牌、或被注入 DLL 当成重复启动拦下），
        结果就是**两个进程都退出**——程序彻底打不开。

        实测就踩到了：程序构造完 `AppRuntime`、还没进事件循环就退出了，
        用户看到的是"双击闪一下就没了"。

        现在的原则：

            重启成功 → 当前进程退出，交给新进程（正常交接）
            重启失败 → **继续启动**，只是没有托盘图标

        托盘图标不是核心功能。为了它让程序打不开，是本末倒置。
        """
        try:
            from core import integrity_fix, native_tray

            bad, why = native_tray.needs_integrity_raise()
            if not bad:
                return
            append_log("warn", "tray", "检测到降权：%s" % why)

            # 先记下问题描述：万一不能重启，托盘真失败时还要用它提示用户
            self._integrity_problem = integrity_fix.describe_failure(
                native_tray.integrity_level(), native_tray.taskbar_integrity())

            ok, msg = integrity_fix.relaunch()
            if ok:
                append_log("info", "tray", msg)
                # 新进程即将接手，本进程退出。这是**唯一**允许主动退出的路径。
                self._quit_for_integrity()
                return

            # 走不到重启：降级继续运行，托盘不可用但主功能正常
            append_log("warn", "tray",
                       "无法自动抬升完整性（%s），继续启动但托盘图标不可用。"
                       % msg)
        except Exception as e:
            append_log("warn", "tray", "完整性自检失败（忽略）：%r" % (e,))

    def _quit_for_integrity(self):
        """已重启新实例，优雅退出当前进程。"""
        try:
            append_log("info", "app", "完整性重启成功，本进程退出。")
        except Exception:
            pass
        try:
            from PySide6.QtCore import QTimer

            QTimer.singleShot(200, self.app.quit)
        except Exception:
            import os

            os._exit(0)

    def _on_theme_changed(self, _palette=None):
        """ThemeController 广播：把新主题应用到所有窗口。

        ## 这是**唯一**的换肤入口

        重构前有三条互不相同的路径（正式 / 预览 / 系统跟随），
        各自手动改 `app`、`unified.theme`、`window._theme_obj`——
        状态必然不同步，用户看到的"切换自定义主题有概率生效"就是这么来的。

        现在所有变更（改配置、预览、系统强调色变化）都收敛到 controller，
        它广播一次，这里统一重绘。预览和正式只是 controller 内部
        数据来源不同，对外的重绘流程**完全一致**。

        ⚠ 带重入保护：换肤动画是分帧跑的，期间不应该再触发一轮。
        """
        if getattr(self, "_in_theme_broadcast", False):
            return
        ctrl = getattr(self, "theme_ctrl", None)
        if ctrl is None:
            return
        self._in_theme_broadcast = True
        try:
            theme = ctrl.current()
            self.theme_obj = theme
            self._apply_theme_object(theme)

            # 候选条：让它重新取主题（内部会从 controller 拿）
            try:
                if self.window is not None:
                    self.window.apply_config(self.config)
            except Exception as e:
                append_log("warn", "theme", "候选条换肤失败：%r" % (e,))

            # 主窗口：走它自己的应用链路（含动画判定）
            try:
                if self.unified is not None:
                    self.unified.apply_config(self.config)
            except Exception as e:
                append_log("warn", "theme", "主窗口换肤失败：%r" % (e,))

            # 日志窗口（可能开着）—— 传完整主题，才能带上配色预设
            self._theme_log_viewer(theme=theme)

            # 托盘右键菜单：独立 QMenu 不继承全局 QSS，必须显式刷新
            self._theme_tray_menu(theme)

        finally:
            self._in_theme_broadcast = False

    def _preview_theme_palette(self, cfg=None, palette=None):
        """主题编辑器的实时预览：按编辑中的色板重绘，**不落盘**。

        :param cfg: 忽略（保留参数只为兼容旧的注入签名）；
            主题状态已由 ThemeController 统一持有
        :param palette: 编辑中的色板 `{"name","light","dark"}`；
            传 None 表示退出预览，回到已保存的主题

        ## 重构后的实现

        原来这里手动拼了一堆：改全局 QSS、改 `unified.theme`、
        置空 `window._theme_obj` 再 apply——三个窗口三套写法，
        必然不同步（用户看到"切换自定义主题有概率生效"）。

        现在只做一件事：告诉 controller"进入/退出预览"。
        它内部的 `rebuild()` 走的是和正式应用**完全相同**的路径，
        所有窗口通过订阅统一收到通知。

        ## 为什么不落盘

        `apply_settings` 会写磁盘、触发换肤动画、广播给所有窗口——
        拖动调色板时每秒几十次，会把磁盘和界面都打爆。
        预览只更新内存态并重绘，保存时才走 `apply_settings`。
        """
        ctrl = getattr(self, "theme_ctrl", None)
        if ctrl is None:
            return
        try:
            if palette is None:
                ctrl.clear_preview()
            else:
                ctrl.set_preview(palette)
        except Exception as e:
            append_log("warn", "theme", "主题预览失败：%r" % (e,))

    def _refresh_material(self):
        """背景材质参数变化后重绘主窗口。

        ## 为什么只重绘主窗口

        背景材质只作用于统一主窗口（卡片列表那种大界面）。候选条和
        各种弹窗保持纯色——它们很小，背景图在上面反而看不清内容，
        而且每多一个窗口就要多算一次模糊。

        ## 为什么要清缓存

        材质 pixmap 按输入做缓存（见 `UnifiedSettingsWindow._background_material`），
        调了强度/换了图之后缓存键会变，自然重算。这里只需触发重绘。
        """
        try:
            if self.unified is not None:
                self.unified.update()
        except Exception as e:
            append_log("warn", "theme", "背景材质刷新失败：%r" % (e,))

    def _install_crash_guard(self):
        """安装崩溃兜底：异常不静默、程序不退出、可导出报告。

        ## 三层

            1. `core.crash_guard.install()` 捕获 sys / threading 的未捕获异常
            2. 回调里弹 `ui.crash_dialog.CrashDialog`（非阻塞）
            3. 弹窗提供「导出报告」，内含堆栈 + 环境 + 最近日志 + 配置

        同一异常 30 秒内只弹一次（`crash_guard` 内部去重），
        否则循环里的异常会刷屏。
        """
        try:
            from core import crash_guard

            crash_guard.set_alert_callback(self._on_crash_alert)
            # 关键：告诉 crash_guard 怎么把弹窗转回主线程。
            #
            # Qt 控件只能在主线程创建。子线程异常时若直接在异常线程里
            # new QDialog，会触发
            #   QObject::setParent: Cannot set parent, new parent is in
            #   a different thread
            # 进而让整个进程无响应退出——崩溃兜底反而成了崩溃源。
            crash_guard.set_dispatch(self._dispatch_to_main)
            crash_guard.install()
            append_log("info", "app", "崩溃兜底已启用（异常会弹窗提示并记录）")
        except Exception as e:
            append_log("error", "app", "崩溃兜底安装失败：%r" % (e,))

        # ---- 开发者模式：error/exception 级别日志即时弹窗 ----
        #
        # 订阅中央日志流，而不是改每一个 append_log 调用点。
        # 只有 `developer_mode` 打开时才真的弹（普通用户仍只看日志）。
        try:
            from core.applog import subscribe

            self._log_unsubscribe = subscribe(self._on_log_for_dev)
        except Exception:
            pass

    def _on_log_for_dev(self, level, source, message):
        """日志订阅者：开发者模式下把 error / exception 弹出来。

        ## ⚠ 这个函数可能在**子线程**里被调用

        `append_log` 是全局的，任何线程都可能写日志（子线程崩溃时
        `threading.excepthook` 就会写一条 exception 日志）。

        如果在子线程里直接创建 QWidget 弹窗，会触发

            QObject::setParent: Cannot set parent, new parent is in a
            different thread

        实测后果：**进程无响应然后退出**——崩溃兜底自己变成了崩溃源。
        这就是用户报的"子线程异常会导致进程无响应后退出"。

        所以这里必须：
          1. 只读配置（纯 Python，线程安全）
          2. 弹窗交给 `_dev_error_alert`，它内部会调度到主线程

        ## ⚠ 崩溃类日志不再二次弹窗

        `crash_guard._handle()` 记的 exception 日志，已经**由崩溃弹窗
        告知过用户**了。如果这里再弹一个"运行时错误"，一次崩溃会出现
        **两个弹窗**——用户实测反馈过。

        所以 `level == "exception"` 或者来自崩溃兜底的日志一律跳过：
        崩溃只用一种弹窗告知，日志里也只留崩溃本身那一条。
        """
        try:
            if level not in ("error", "exception"):
                return
            # 崩溃已由 crash_guard 的弹窗告知，这里不重复
            if level == "exception":
                return
            if not bool(self.config.get("developer_mode", False)):
                return
            summary = "[%s] %s" % (source or "-", str(message)[:200])
            self._dev_error_alert(summary, str(message))
        except Exception:
            pass

    def _dispatch_to_main(self, fn):
        """把可调用对象调度到 Qt 主线程执行。

        ## 为什么不能在子线程里造 QObject

        第一版我 `new` 一个一次性 QObject 再 `moveToThread(app.thread())`，
        结果反而触发了原本要避免的错误：

            QObject::setParent: Cannot set parent, new parent is in a
            different thread

        因为**对象本身是在子线程创建的**，跨线程设置父子关系就是非法的。
        这等于把问题原样搬了一遍，进程照样无响应退出。

        ## 正确做法

        用一个**主线程已经存在的** QObject 当接收者，通过
        `QMetaObject.invokeMethod(..., Qt.QueuedConnection)` 投递。
        队列连接由 Qt 内部把调用排进**接收者所属线程**的事件队列，
        跨线程调用是合法的。

        接收者用 `self.theme_ctrl`——它由 AppRuntime 在主线程构造，
        生命周期与程序一致，不需要额外管理。回调内容存在
        `self._pending_dispatch` 里，由接收者的槽取走。
        """
        try:
            from PySide6.QtCore import QCoreApplication, Qt

            app = QCoreApplication.instance()
            if app is None:
                fn()
                return
            receiver = getattr(self, "theme_ctrl", None)
            if receiver is None:
                fn()
                return
            # 队列里可能排着多个回调，用列表保序
            pending = getattr(self, "_pending_dispatch", None)
            if pending is None:
                pending = []
                self._pending_dispatch = pending
            pending.append(fn)
            from PySide6.QtCore import QMetaObject

            QMetaObject.invokeMethod(receiver, "_run_pending_dispatch",
                                     Qt.QueuedConnection)
        except Exception:
            # 兜底：直接调用。宁可冒线程风险，也不要让异常彻底消失
            try:
                fn()
            except Exception:
                pass

    def close_alert_dialogs(self):
        """关掉并释放常驻的报错窗口（退出 / 测试清理用）。

        这些窗口为了"合并连环报错"会被宿主长期持有，属于**正常**的
        顶层窗口。但退出时不清掉，测试里就会看到"多出来的顶层窗口"。
        """
        for attr in ("_crash_dialog", "_error_dialog"):
            dlg = getattr(self, attr, None)
            setattr(self, attr, None)
            if dlg is None:
                continue
            try:
                dlg.close()
                dlg.deleteLater()
            except Exception:
                pass

    def _bind_dialog_close(self, dlg, attr):
        """让窗口关闭时清掉宿主持有的引用。

        :param dlg: 弹窗对象
        :param attr: 宿主上保存它的属性名（如 `"_crash_dialog"`）

        复用弹窗的前提是"引用能及时释放"。否则用户关掉窗口后，
        下一次报错会往一个已不可见的窗口里追加内容。
        """
        def _on_closed(_d, _self=self, _attr=attr, _dlg=dlg):
            try:
                if getattr(_self, _attr, None) is _dlg:
                    setattr(_self, _attr, None)
            except Exception:
                pass

        try:
            dlg._on_closed = _on_closed
        except Exception:
            pass

    def _on_crash_alert(self, summary, detail):
        """崩溃回调：弹窗告知用户（非阻塞）。

        ## 三条硬规则（都是踩过坑加的）

        ### 1. 这里**不写日志**

        崩溃本身已经被 `crash_guard._handle()` 记进日志了。这里再写
        "已弹出崩溃提示"只是**弹窗动作的回显**，不是新信息；而且它会
        触发日志订阅者 → 又弹一个开发者报错窗 → 用户看到两个弹窗。

        用户明确要求："崩溃弹窗就不用写到日志了，只要日志有报错就行"。

        ### 2. 合并而不是新开

        已有窗口且仍可见 → 把新报错追加进那个窗口；否则才新建。

        ### 3. 关闭时释放引用

        见 `_bind_dialog_close`。
        """
        try:
            from ui.crash_dialog import show_crash

            parent = self.unified if getattr(self, "unified", None) else None
            dlg = getattr(self, "_crash_dialog", None)
            if dlg is not None:
                try:
                    if dlg.isVisible():
                        dlg.add_report(summary, detail)
                        return          # 不写日志（见 docstring 第 1 条）
                except RuntimeError:
                    dlg = None          # 底层 C++ 对象已销毁
            dlg = show_crash(summary, detail, parent=parent)
            if dlg is not None:
                self._crash_dialog = dlg
                self._bind_dialog_close(dlg, "_crash_dialog")
        except Exception:
            pass

    def _dev_error_alert(self, summary, detail):
        """开发者模式下的即时报错弹窗。

        只有在 `developer_mode` 打开时才弹——普通用户不需要看到
        每一次内部错误的细节（那些仍然写日志）。

        ## ⚠ 必须调度到主线程

        这个方法可能被**子线程**调用（子线程崩溃 → `threading.excepthook`
        → `append_log` → 日志订阅者 → 这里）。Qt 控件只能在主线程创建，
        否则会触发 "Cannot set parent, new parent is in a different thread"，
        进而让进程无响应退出。
        """
        try:
            if not bool(self.config.get("developer_mode", False)):
                return
            from ui.crash_dialog import show_error

            parent = self.unified if getattr(self, "unified", None) else None

            def _show():
                try:
                    from core.crash_guard import _on_main_thread

                    if not _on_main_thread():
                        return
                    # 已有开发者报错窗口 → 合并进去，不要越弹越多
                    dlg = getattr(self, "_error_dialog", None)
                    if dlg is not None:
                        try:
                            if dlg.isVisible():
                                dlg.add_report(summary, detail)
                                return
                        except RuntimeError:
                            dlg = None
                    dlg = show_error(summary, detail, parent=parent)
                    if dlg is not None:
                        self._error_dialog = dlg
                        self._bind_dialog_close(dlg, "_error_dialog")
                except Exception:
                    pass

            self._dispatch_to_main(_show)
        except Exception:
            pass

    def _apply_initial_theme(self):
        """启动时应用主题（含 "system" 解析）。"""
        # controller 在 _build_core 里已按 self.config 初始化过，
        # 这里只需把它算出的主题贴到应用级 QSS 上
        ctrl = getattr(self, "theme_ctrl", None)
        theme = ctrl.current() if ctrl is not None else None
        if theme is None:
            from ui.theme_manager import build_theme

            theme = build_theme(self.config)
        self._apply_theme_object(theme)
        # set_app_theme 供独立弹层（拿不到 config）用
        set_app_theme(theme)

    def _apply_theme_object(self, theme, chunked=False):
        """把一个 Theme 对象贴成应用级 QSS。

        :return: `chunked=True` 时返回生成器，否则返回 None

        ## 这里也是 `theme_changed` 事件的发生点

        **所有换肤路径都必经这里**（首次应用、设置里改、跟随系统、
        换肤动画的分步执行）。之前我把事件挂在 `_on_theme_changed`
        上——那个方法实际上**从来没被调用过**（换肤走的是
        `apply_settings → _apply_theme_with_fade`），插件永远收不到。

        放在入口而不是末尾，是因为这个方法有两条返回路径
        （同步 `return None` 和生成器 `return _steps()`），
        放末尾要写两遍。
        """
        # 通知插件：主题变了（放在真正贴 QSS 之前，
        # 让插件的界面重建能和换肤同一帧完成）
        try:
            if getattr(self, "plugins", None) is not None:
                self.plugins.emit("theme_changed", theme)
        except Exception:
            pass

        ss = theme.style_sheet(glass=_glass_enabled(self.config))
        if ss == self._applied_style:
            return None
        if not chunked:
            self.app.setStyleSheet(ss)
            _apply_tooltip_palette(self.app, theme)
            if self.menu is not None:
                self.menu.setStyleSheet(theme.menu_style(
            glass=getattr(self.menu, "material_enabled", lambda: False)()))
            self._applied_style = ss
            return None

        def _steps():
            self.app.setStyleSheet(ss)
            _apply_tooltip_palette(self.app, theme)
            self._applied_style = ss
            yield                      # 让事件循环跑一轮（遮罩/图标能刷一帧）
            if self.menu is not None:
                self.menu.setStyleSheet(theme.menu_style(
            glass=getattr(self.menu, "material_enabled", lambda: False)()))
            yield

        return _steps()

    def _apply_app_theme(self, theme_name=None, chunked=False, preview=None):
        """按配置重贴应用级 QSS（兼容旧调用点的薄包装）。

        ⚠ 新代码请直接用 `_apply_theme_object(ctrl.current())`——
        主题的唯一真相是 `self.theme_ctrl`，不要绕过它自己 build。
        """
        from ui.theme_manager import build_theme

        ctrl = getattr(self, "theme_ctrl", None)
        if ctrl is not None and preview is None and theme_name is None:
            theme = ctrl.current()
        else:
            theme = build_theme(self.config, mode_override=theme_name,
                                preview_palette=preview)
        self.theme_obj = theme
        return self._apply_theme_object(theme, chunked=chunked)

    def _sync_autostart(self):
        """让「配置里的 autostart」与注册表实际状态保持一致（仅 exe 形态）。"""
        if not autostart.is_supported():
            return
        want = bool(self.config.get("autostart", False))
        if want != autostart.is_enabled():
            autostart.set_enabled(want)

    def _build_core(self):
        self.data = KaomojiData()
        # 界面元素登记表：插件通过 api.ui.find("home.greeting.title") 定位控件。
        # 窗口还没建，先把 registry 造出来并注入 manager；等 _build_windows 之后
        # 再让窗口把自己登记的 id 写进来（见 _register_ui_elements）。
        self.ui_registry = UiRegistry()
        self.plugins = PluginManager(
            plugins_dir=runtime.plugins_dir(),
            config=self.config,
            save_config=save_config,
            log=append_log,
            settings_dir=runtime.plugin_settings_dir(),
            # 主题提供者：插件弹窗据此取当前深浅色（避免 core 反向依赖 ui）
            theme_provider=lambda: resolved_mode_of(self.config),
            # UI 能力注入点：core 只声明协议，实现留在 ui/（见 core/ui_hooks.py）。
            # 托盘尚未创建，notify 由 _build_tray 用 set_ui_hooks 后置补齐。
            ui_hooks=build_ui_hooks(
                theme_provider=lambda: resolved_mode_of(self.config)),
            ui_registry=self.ui_registry,
        )
        self.plugins.discover()
        # 插件已是**正式功能**：不再受 use_test_features 门控，按 plugins_enabled 加载。
        # （历史：插件曾在测试门控下，关闭测试模式时一个都不加载。）
        n_loaded = self.plugins.load_all()
        if n_loaded:
            append_log("info", "plugins", "已加载 %d 个插件" % n_loaded)
        self.plugins.refresh_sources(self.data)

        # 用户自定义颜文字 / 快捷短语（可写，独立于只读库）
        self.user_kao = UserKaomoji()
        self.triggers = UserTriggers()
        # 传入颜文字库作为白名单：最近/收藏只保留库中真实存在的条目，
        # 任何脏数据（测试残留、手改 JSON 出错）都会在载入时被自动清掉
        self.state = UserState(
            max_recent=int(self.config.get("max_recent", 30)),
            valid_items=_valid_item_pool(self.data, self.user_kao, self.triggers),
        )
        # 推荐排序网络：从磁盘读回权重；没有就用全新网络（输出接近 0.5，
        # blend_weight 为 0，完全不影响排序，见 core/rank_net.py 冷启动说明）
        try:
            net = self.state.load_rank_net()
            if net is not None:
                self.state.attach_rank_net(net, self.data)
        except Exception as e:
            append_log("warn", "rank", "推荐网络加载失败：%r" % (e,))
        self.injector = KaomojiInjector()
        self.bus = DevEventBus()

    def _build_windows(self):
        self.window = PickerWindow(
            self.data, self.config, self.state, self.user_kao)
        # 候选条也从同一个 controller 取主题，不再自己 build/缓存
        self.window._theme_ctrl = self.theme_ctrl
        self.hotkey = NativeHotkeyManager()
        self.monitor = EmotionMonitor(triggers=self.triggers)
        self.unified = UnifiedSettingsWindow(
            self.data, self.config, self.state, self.user_kao, self.triggers,
            save_config=save_config,
            open_log=self.open_log_viewer,
            dev_refs={
                "hotkey": self.hotkey, "monitor": self.monitor,
                "injector": self.injector, "data": self.data,
                "config": self.config, "window": self.window, "bus": self.bus,
                "log_buffer": LOG_BUFFER, "plugins": self.plugins,
                "ui_registry": self.ui_registry,
            },
            plugins=self.plugins,
            ui_registry=self.ui_registry,
            # 注入唯一主题源：主窗口不再自己 build，避免两份状态不同步
            theme_ctrl=self.theme_ctrl,
        )
        # 注入宿主的配置通道引用：外观页的精确变更要转给
        # `apply_config_change`（靠 diff 推断会漏掉嵌套变更）
        try:
            self.unified.runtime = self
        except Exception:
            pass

    def _wire_components(self):
        w = self.window
        self.hotkey.hotkey_pressed.connect(w.toggle)
        # emotion_detected 现在带两个参数：(emotion, source_text)。
        # source_text 是触发那次弹窗的用户原句，在线学习要拿它当训练样本。
        # 外面包一层：`emotion_suggest` 关闭时不弹（热键唤起等不受影响）。
        self.monitor.emotion_detected.connect(self._on_emotion_detected)
        self.monitor.trigger_detected.connect(w.show_for_output)
        # 候选条可见时暂停监听、隐藏时恢复（避免把候选条自身当输入）
        w.isVisibleChanged.connect(self._on_picker_visibility)        # 面板因某情绪弹出后立即锁定该情绪，避免同一句话被反复推荐
        w.emotion_shown.connect(self.monitor.notify_shown)
        w.selected.connect(self.on_selected)
        # Ctrl+R：重复上一条（同一句里想再用一次同一个颜文字）
        w.repeat_last_requested.connect(self.repeat_last_injected)
        w.settings_requested.connect(lambda: self.open_unified("settings"))

        # 开发者事件流
        self.hotkey.hotkey_pressed.connect(
            lambda: self.bus.log("事件", "热键", "热键触发"))
        self.monitor.emotion_detected.connect(
            lambda e, src="": self.bus.log(
                "情绪", "监听", "命中情绪：%s（原句：%s）" % (e, src)))
        self.monitor.trigger_detected.connect(
            lambda out, tw, dt: self.bus.log(
                "触发", "监听",
                "命中短语：%s（触发词=%s，应用后删除=%s）" % (out, tw, dt)))
        self.monitor.diagnostic.connect(
            lambda d: self.bus.log("诊断", "监听", d))
        w.emotion_shown.connect(
            lambda e: self.bus.log("弹出", "面板", "候选条弹出（情绪=%s）" % e))

        # 配置与页面联动
        self.unified.config_applied.connect(self.apply_settings)
        self.unified.finished.connect(self.resume_global_hooks)
        self.unified.output_selected.connect(self._on_unified_output)

        # ⚠ 设置页的信号**不能在启动时连**：页面改成了懒加载，
        # 这里一访问 `settings_page` 就会立刻把它构造出来，
        # 等于把刚省下的 1.6 秒又花回去。
        #
        # 改为"页面第一次创建时再连"。`unified.page_created` 在每次
        # 物化懒加载页面后发出（见 ui/unified_window._build_pages）。
        self.unified.page_created.connect(self._on_unified_page_created)
        # 如果设置页已经存在（例如用户配置里 developer_mode 导致提前建了），
        # 立刻补连一次。
        if self.unified.has_page("settings"):
            self._connect_settings_page()

        # 数据源变化：用户新增/编辑自定义颜文字、插件启用/停用都要刷新白名单
        self.user_kao.changed.connect(self._refresh_valid_items)
        self.plugins.changed.connect(self._on_plugins_changed)

    def _about_page_if_ready(self):
        """取关于页——**已构造才返回**，没构造返回 None。

        关于页是懒加载的。这里如果直接 `getattr(self.unified, "about_page")`，
        `__getattr__` 会立刻把它构造出来（482ms）——等于把懒加载白做了。

        所以：只在用户已经打开过关于页时才给它更新状态；
        没打开过的话，进页面时会按当前状态重新渲染（页面自己会读 config）。
        """
        try:
            if not self.unified.has_page("about"):
                return None
            return self.unified._page("about")
        except Exception:
            return None

    def _on_unified_page_created(self, key):
        """懒加载页面刚建好——给它补连启动时连不上的信号。"""
        if key == "settings":
            self._connect_settings_page()
        elif key == "about":
            self._connect_about_page()

    def _connect_settings_page(self):
        """把设置页的两个信号接到本运行时。

        ⚠ 必须幂等：页面可能被销毁重建，重复连接会导致回调执行两次。
        用标记属性记住"已经连过这个实例"。
        """
        page = self.unified._page("settings")
        if page is None or getattr(page, "_runtime_connected", False):
            return
        try:
            page.opacity_preview.connect(self._preview_picker_opacity)
            # 录制热键期间临时停用全局热键（其余时间热键始终可用）
            page.hotkey_capture_changed.connect(self._on_hotkey_capture)
            # 主题编辑器的实时预览：直接改样式，不落盘
            page._theme_preview_cb = self._preview_theme_palette
            # 背景材质参数变化：清缓存并重绘（模糊要重算）
            page._material_changed_cb = self._refresh_material
            page._runtime_connected = True
        except Exception as e:
            append_log("warn", "app", "设置页信号连接失败：%r" % (e,))

    def _connect_about_page(self):
        """关于页：注入"立即安装"与"安装指定包"两个回调。"""
        page = self.unified._page("about")
        if page is None or getattr(page, "_runtime_connected", False):
            return
        try:
            setter = getattr(page, "set_install_callback", None)
            if callable(setter):
                setter(self.install_update_now)
            setter2 = getattr(page, "set_install_package_callback", None)
            if callable(setter2):
                setter2(self.install_update_from_package)
            page._runtime_connected = True
        except Exception as e:
            append_log("warn", "app", "关于页回调注入失败：%r" % (e,))

    def _on_picker_visibility(self, visible):
        """候选条显隐联动监听器：显示时暂停，隐藏时恢复。

        恢复有个前提——统一主面板没开着。设置界面里用户在搜索框打字同样是「输入」，
        监听器若在这时恢复，会把设置页的输入当成触发词乱弹候选条。
        """
        if visible:
            self.monitor.pause()
        else:
            if not self.unified.isVisible():
                self.monitor.resume()
            # 面板关掉了但「待确认」还挂着 = 用户没采用这次情绪推荐。
            # 给一次很弱的负反馈（见 _learn_emotion_ignored）。
            self._learn_emotion_ignored()

    def _build_tray(self):
        icon = make_icon()
        self.app.setWindowIcon(icon)
        self.tray = QSystemTrayIcon(icon, self.app)
        # 托盘菜单用 GlassMenu：**自绘**玻璃底（背景图裁剪 + 模糊 + 釉面高光）。
        # 托盘菜单用**自绘玻璃材质**（背景图裁剪 + 模糊 + 釉面高光）。
        # 与统一主窗口共用一套 MaterialComposer，材质开关/强度跟着主配置走。
        # 深色玻璃的额外压暗在 `GlassMenu._render_glass()` 里按主题处理。
        from ui.glass_menu import GlassMenu

        _t0 = (getattr(self, "theme_obj", None)
               or build_theme(self.config))
        self.menu = GlassMenu(
            config=self.config,
            theme_provider=lambda: self._menu_surface_theme(),
            surface="menu")
        # 若用户给托盘菜单单独配了外观，立刻应用
        self._theme_tray_menu(_t0)

        show_action = QAction("唤起面板", self.app)
        show_action.triggered.connect(self.window.toggle)
        panel_action = QAction("打开主面板", self.app)
        panel_action.triggered.connect(self.open_unified)
        settings_action = QAction("设置", self.app)
        settings_action.triggered.connect(lambda: self.open_unified("settings"))
        # 从剪贴板提取别人用的颜文字
        extract_action = QAction("从剪贴板提取颜文字", self.app)
        extract_action.setToolTip(
            "先在聊天里选中含颜文字的文字并复制，再点这里")
        extract_action.triggered.connect(self.extract_from_clipboard)
        quit_action = QAction("退出", self.app)
        quit_action.triggered.connect(self.app.quit)
        # 日志入口整合进开发者模式：未启用时不可访问。菜单每次弹出时重新判定，
        # 因为用户可能刚在设置里开关过开发者模式。
        log_action = QAction("查看日志", self.app)
        log_action.triggered.connect(self.open_log_viewer)
        log_action.setVisible(self._developer_mode())

        for act in (show_action, panel_action, extract_action,
                    settings_action, log_action):
            self.menu.addAction(act)
        self.menu.addSeparator()
        self.menu.addAction(quit_action)
        self.menu.aboutToShow.connect(
            lambda: log_action.setVisible(self._developer_mode()))
        # 每次弹出前**重刷一次外观**。
        #
        # 用户反馈："深色下第一次打开文字是白色，第二次打开就变成黑色"。
        # 样式表本身查过是对的（两次都是 #ffffff），所以问题出在
        # 绘制/内部状态在两次弹出之间被改动了——托盘菜单是常驻对象，
        # 两次弹出之间可能发生主题广播、材质重建、QSS 重排等。
        #
        # 与其去追"是哪一次副作用改坏了"，不如在弹出前把该做的都做一遍：
        # 重新解析主题 → 重贴样式 → 清玻璃缓存。这样每次弹出的起点
        # 都是确定的，不会带着上一次的残留状态。
        self.menu.aboutToShow.connect(self._refresh_tray_menu)
        self.tray.setContextMenu(self.menu)

        self.tray.setToolTip("颜文字输入辅助器")
        self.tray.show()

        # 延迟校验：Qt 的 `show()` **不保证**图标真的进了系统托盘。
        #
        # ## 为什么必须校验
        #
        # `QSystemTrayIcon.isVisible()` 只表示"我想显示"，不表示注册成功。
        # `Shell_NotifyIcon(NIM_ADD)` 失败时 Qt 全程静默——用户看到的是
        # "程序在跑、热键能用、但托盘没有图标"，且日志里一条线索都没有。
        #
        # 判据是 `geometry()`：真正注册成功的图标会被任务栏安排到某个
        # 坐标，返回非零矩形；没注册上的恒为 (0,0,0,0)。
        #
        # ## ⚠ 但不能等到 1.5 秒
        #
        # 实测：托盘注册失败时，Qt 认为"没有窗口也没有托盘"，
        # 事件循环在 **0.1 秒** 就返回了——1.5 秒后才跑的校验永远等不到。
        #
        # 所以保活窗口必须**先于事件循环**建好。这里在建托盘的同时
        # 就挂一个一次性的保活窗口，然后在下一个事件循环周期立刻判断：
        # 托盘正常 → 拆掉保活窗口；托盘失败 → 留着它让程序活下去。
        self._keep_alive_pending_tray()
        QTimer.singleShot(0, self._verify_tray_visible)

        # 插件 UI 能力所需的宿主回调（托盘通知）；托盘此刻才就绪
        self.plugins.set_ui_hooks(
            notify=lambda title, message, ms: self.tray.showMessage(
                title, message, QSystemTrayIcon.MessageIcon.NoIcon, int(ms)))

    def _keep_alive_pending_tray(self):
        """先挂一个隐藏窗口，等托盘校验结果决定是否拆掉。

        ## 为什么必须"提前挂"

        `QApplication` 的默认退出条件是"没有可见顶层窗口"。托盘程序启动时
        不显示主窗口（要按热键才弹），**唯一存活依据就是托盘图标**。

        托盘注册失败时（实测：进程完整性低于任务栏 → `Shell_NotifyIcon`
        返回 `ACCESS_DENIED`），Qt 看到"没有窗口也没有托盘"，
        事件循环**立刻返回**：

            exec-returned code=0 elapsed=0.10s

        用户观感就是"双击闪一下就没"。

        但如果等到校验完再补窗口，那时事件循环早就退出了——实测把校验
        延迟 1.5 秒，程序 0.1 秒就没了，校验代码根本没机会跑。

        所以顺序必须是：

            建托盘 → **立刻挂保活窗口** → 下一个事件循环周期校验
                   → 托盘正常 → 拆掉保活窗口
                   → 托盘失败 → 留着它

        ## 保活窗口为什么用户看不见

        `WA_DontShowOnScreen`：不渲染、不进任务栏、Alt+Tab 也不出现，
        但对 Qt 来说它是一个合法的顶层窗口，足以让事件循环不退出。
        """
        try:
            from PySide6.QtCore import Qt as _Qt
            from PySide6.QtWidgets import QWidget

            w = QWidget()
            w.setAttribute(_Qt.WidgetAttribute.WA_DontShowOnScreen, True)
            w.setWindowTitle("KaomojiAssistantKeepAlive")
            w.resize(1, 1)
            w.show()
            self._keepalive_window = w
        except Exception as e:
            append_log("warn", "tray", "无法创建保活窗口：%r" % (e,))

    def _drop_keepalive(self):
        """托盘确认可用，拆掉保活窗口（它只是为了撑住事件循环）。"""
        w = getattr(self, "_keepalive_window", None)
        self._keepalive_window = None
        if w is None:
            return
        try:
            w.hide()
            w.deleteLater()
        except Exception:
            pass

    def _keep_alive_without_tray(self):
        """托盘确认不可用：**保留**保活窗口，让程序继续跑。

        保留的是 `_keep_alive_pending_tray()` 已经建好的那个窗口；
        若那时创建失败，这里再补一次。

        托盘图标不是核心功能——热键、插件、数据处理都不依赖它。
        为了一个图标让程序打不开，是本末倒置。
        """
        if getattr(self, "_keepalive_window", None) is not None:
            append_log("warn", "tray",
                       "托盘不可用，保活窗口继续维持程序运行，"
                       "热键与主功能不受影响。")
            return
        self._keep_alive_pending_tray()
        if getattr(self, "_keepalive_window", None) is not None:
            append_log("warn", "tray",
                       "托盘不可用，已补建保活窗口，热键与主功能不受影响。")

    def _verify_tray_visible(self):
        """确认托盘图标是否真的显示出来了；必要时用原生 API 兜底。

        ## 原来的判断方式是错的，会造出「两个托盘」

        最初用 `self.tray.geometry()` 是否全 0 来判断 Qt 托盘有没有注册成功。
        实测两个方向都会出错：

            真失败（UIPI 拒绝）        → geometry 是 0  ✓ 判断对
            注册成功但任务栏还没回填   → geometry 也是 0 ✗ 误判成失败

        误判的后果：以为 Qt 失败 → 注册原生托盘兜底 → 而 Qt 那边其实
        也成功了 → 任务栏里出现**两个一模一样的图标**，
        点哪个都不知道对应哪套菜单。

        加"再等一轮"只是把误判概率压小，没根治——因为
        `geometry()` 由任务栏**异步**回填，快慢完全不可控。

        ## 现在：用同步探测替代异步状态

        `core/tray_probe.can_register_tray()` 拿一个临时窗口试一次
        `Shell_NotifyIcon(NIM_ADD)`：

            返回 TRUE  → 通道是通的，Qt 托盘**必然**也注册成功了
            返回 FALSE + err=5 → UIPI 拒绝，Qt 那边绝无可能成功

        这个判断是同步的、确定的，不依赖任何回填时序。

        ## 两条路必须互斥

            探测通过 → **只信 Qt**，不动原生
            探测失败 → 才注册原生，并确保 Qt 那个不显示
        """
        try:
            from core import native_tray

            ok, err = native_tray.probe_register()
        except Exception as e:
            append_log("warn", "tray", "托盘探测失败（按可用处理）：%r" % (e,))
            ok, err = True, 0

        if ok:
            # 系统通道正常 → Qt 托盘一定能显示。
            # **不要再注册原生**，否则就是两个图标。
            self._drop_keepalive()
            return

        append_log("warn", "tray",
                   "本进程无法向任务栏注册图标（错误码 %r），改用原生托盘" % (err,))

        try:
            from core.native_tray import NativeTray, explain_error
        except Exception as e:
            append_log("error", "tray", "无法加载原生托盘模块：%r" % (e,))
            self._keep_alive_without_tray()
            return

        # 原生图标要接上点击回调，否则它是个"看得见但点不动"的图标。
        # 点击时弹出与 Qt 完全相同的 GlassMenu，外观功能都不变。
        #
        # ## ⚠ 不能在回调里**直接**调用 Qt
        #
        # 这个回调是从 **Win32 窗口过程**（`_proc`）里同步调用的——那是
        # 我们自己的 `DefWindowProc` 链条，**不在 Qt 的事件循环之内**。
        #
        # 而 `menu.popup()` 内部会开一个**嵌套事件循环**（菜单就是模态的）。
        # 在非 Qt 的窗口过程里开嵌套事件循环，等于让 Qt 的栈被递归压进去：
        # 主题广播、样式重贴、玻璃自绘都会在这期间反复触发，
        # 实测表现就是**右键一瞬间剧烈卡顿，随后崩溃**。
        #
        # 所以这里**只做一件事**：把真正的弹菜单动作投递给 Qt 事件循环，
        # 由 `QTimer.singleShot(0, ...)` 在下一轮消息循环里执行。
        # 这样它就回到了 Qt 的正常上下文，和 `aboutToShow` 里的
        # 刷新逻辑走的是同一条路径。
        def _on_native_click(hwnd, event):
            try:
                from PySide6.QtCore import QTimer

                QTimer.singleShot(0, self._show_tray_menu_at_cursor)
            except Exception as e:
                append_log("warn", "tray", "原生托盘菜单投递失败：%r" % (e,))

        # ⚠ 这个回调由 Win32 的 `DefWindowProc` 链条同步触发，
        #   不在 Qt 的事件循环里。**绝不能在回调里直接调 Qt 的阻塞 API**
        #   （`menu.popup()` 会开嵌套事件循环，在非 Qt 上下文里会重入崩溃）。
        #   所以上面只做 `QTimer.singleShot`，把真正的动作排到下一轮。
        #
        #   实测：右键 → 剧烈卡顿 → 崩溃。改动前是直接同步调
        #   `_show_tray_menu_at_cursor()`，那里面又有一次
        #   `_refresh_tray_menu()`（与 aboutToShow 重复，每次刷新两遍）。

        nt = NativeTray(tip="颜文字输入辅助器", on_click=_on_native_click)
        try:
            nt.set_qicon(self.tray.icon())
        except Exception:
            pass

        ok2, err2 = nt.show()
        if ok2:
            self._native_tray = nt      # 持有引用，防止被 GC
            append_log("info", "tray", "原生托盘图标已注册（兜底生效）")
            self._drop_keepalive()
            # ⚠ 把 Qt 那个藏掉。
            #
            # 虽然探测说"本进程注册不了"，但 Qt 可能有别的注册时机
            # （比如它内部重试过）。只要原生已经顶上了，Qt 的绝不能
            # 同时出现——两个图标比一个都没有更让人困惑。
            try:
                self.tray.hide()
            except Exception:
                pass
        else:
            append_log("error", "tray",
                       "原生托盘也失败：%s（错误码 %r）。"
                       "托盘图标将不可用，但热键与主功能不受影响。"
                       % (explain_error(err2), err2))
            # 两种托盘都失败 → 必须开隐藏窗口让事件循环活下去，
            # 否则 Qt 认为"没有窗口也没有托盘"，事件循环立刻退出。
            self._keep_alive_without_tray()

    def _show_tray_menu_at_cursor(self):
        """在光标位置弹出托盘菜单（原生托盘点击时用）。

        ## 为什么要自己取坐标

        Qt 的 `QSystemTrayIcon` 在弹出 `contextMenu` 时会自动算位置；
        但原生托盘走的是自己注册的 Win32 回调，那里拿不到这个信息。

        用 `GetCursorPos` 现取——用户点击图标时光标必然在图标上，
        这个位置正好就是菜单该出现的地方。

        ## 为什么菜单要复用 `self.menu`

        托盘菜单是 `GlassMenu`（自绘玻璃底 + 主题跟随），外观已经调好。
        如果为了原生兜底另做一个菜单，两套外观迟早不一致。
        复用同一个对象，两条路径的观感完全相同。
        """
        if getattr(self, "menu", None) is None:
            return

        try:
            import ctypes
            from ctypes import wintypes
            from PySide6.QtCore import QPoint

            pt = wintypes.POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))

            # ⚠ **不要在这里再调 `_refresh_tray_menu()`。**
            #
            # `menu.aboutToShow` 已经连着它（见 `_build_tray` 里的
            # `self.menu.aboutToShow.connect(self._refresh_tray_menu)`）。
            # `popup()` 会触发 `aboutToShow`，所以刷新本来就会发生一次。
            #
            # 这里再显式调一次 = **每次右键刷新两遍**。而一次刷新包括：
            #
            #     解析主题 → 清玻璃 composer 缓存 → 清 QSS 再重贴（强制
            #     repolish）→ menu.update()
            #
            # 其中 GlassMenu 的自绘玻璃要在 `paintEvent` 里做图像合成。
            # 在 `popup()` 即将显示菜单的当口同步做两遍，实测表现就是
            # **右键瞬间剧烈卡顿，随后崩溃**。
            #
            # 交给 `aboutToShow` 就够了——它本来就是为"每次弹出前刷新"
            # 设计的，且时机在菜单真正绘制之前，不会和绘制抢资源。

            self.menu.popup(QPoint(pt.x, pt.y))
        except Exception as e:
            append_log("warn", "tray", "托盘菜单定位失败：%r" % (e,))

    def _schedule_startup_hooks(self):
        """投递「欢迎更新」弹窗与插件 startup 事件（顺序敏感）。

        两者都走 `QTimer.singleShot(0)`，按投递顺序执行：先弹更新框，再发 startup
        事件，避免插件在回调里弹窗抢在界面初始化之前、或与更新框抢模态。
        startup 整个生命周期只发一次——中途启用的插件收不到，需重启生效。

        **首次使用的欢迎页排在最前**：它是"第一次接触软件"的仪式，
        要在任何其它弹窗之前出现（否则用户先看到更新提示会莫名其妙）。
        """
        QTimer.singleShot(0, self._maybe_show_welcome)
        QTimer.singleShot(0, self._maybe_show_update)
        # startup：窗口已建好、元素表已登记 —— 这是读界面的正确时机。
        #
        # ⚠ 与 setup() 的区别：setup 时窗口还没建，pi.ui.ids() 是空的、
        # pi.ui.exists() 恒为 False（写操作会排队，读不会）。
        # 需要先读原值再改的插件必须等到这里。
        QTimer.singleShot(0, lambda: self.plugins.emit("startup"))
        # 自动更新：延迟检查（避开启动高峰），见 core/updater.py
        self._schedule_auto_update()

    def _maybe_show_welcome(self):
        """首次使用引导：介绍用法 + 让用户定下热键和主题。

        用户选的配置会合并进主配置并立即生效（不必再进设置页改一遍）。
        风险提示**不在这里**——它挂在各自功能的入口上，见 ui/risk_dialog.py。
        """
        try:
            from ui.welcome_dialog import WelcomeDialog
            chosen = WelcomeDialog.maybe_show(
                theme_name=resolved_mode_of(self.config),
                config=self.config,
                parent=self.unified)
        except Exception as e:
            append_log("warn", "app", "欢迎页展示失败：%r" % (e,))
            return
        if not chosen:
            return
        # 用户在引导页里改了热键/主题：直接应用，省掉再进设置页的步骤
        merged = dict(self.config)
        merged.update(chosen)
        append_log("info", "app", "首次使用：已应用引导设置 %s" % dict(chosen))
        self.apply_settings(merged)

    def _start_services(self):
        self.hotkey.start(self.config.get("hotkey", HOTKEY_DEFAULT))
        if self.config.get("auto_popup", True):
            self.monitor.start()

    # ------------------------------------------------------------------
    # 自动更新
    # ------------------------------------------------------------------
    def _schedule_auto_update(self):
        """启动后延迟检查更新（每天最多一次）。

        延迟而非立即：启动瞬间要建窗口、加载插件、注册热键，此时发起网络请求
        与用户操作争资源；而且刚开机时用户往往还没准备好被打扰。
        """
        from core import updater

        # 上次更新是否成功（有新版本但版本号没变 = 失败，提示一次）
        self._report_pending_update_result()

        # 关于页的「立即重启并更新」按钮接到本运行时。
        # 页面是懒加载的，这里若不存在就等它创建时由
        # `_on_unified_page_created` 补连（见 _connect_about_page）。
        page = self._about_page_if_ready()
        if page is not None:
            setter = getattr(page, "set_install_callback", None)
            if callable(setter):
                try:
                    setter(self.install_update_now)
                except Exception:
                    pass
            # 「手动检查更新 → 下载完直接安装」也接到本运行时
            setter2 = getattr(page, "set_install_package_callback", None)
            if callable(setter2):
                try:
                    setter2(self.install_update_from_package)
                except Exception:
                    pass

        if not updater.is_supported():
            msg = updater.unsupported_reason()
            append_log("info", "update", "自动更新不可用：%s" % msg)
            if page is not None:
                fn = getattr(page, "set_update_unsupported", None)
                if callable(fn):
                    try:
                        fn(msg)
                    except Exception:
                        pass
            return
        if not updater.should_check_now(self.config):
            return

        # ⚠ 不能把 self（AppRuntime）当 parent 传进去：AppRuntime 是普通
        # Python 类，不是 QObject，QObject.__init__ 会直接抛 TypeError。
        # 这个错误只在打包后的 exe 里暴露（源码态那条路径恰好没走到），
        # 一度导致程序启动即崩。见 tests/test_runtime_wiring.py。
        self.updater = updater.AutoUpdater(self.config)
        self.updater.update_available.connect(self._on_update_available)
        self.updater.up_to_date.connect(
            lambda v: append_log("info", "update", "已是最新版本 %s" % v))
        self.updater.error.connect(
            lambda m: append_log("warn", "update", m))
        self.updater.progress.connect(self._on_update_progress)
        self.updater.ready_to_install.connect(self._on_update_ready)
        self.updater.installing.connect(self._on_installing)

        # 用可取消的 QTimer 而不是 singleShot：用户可能在延迟期间
        # 就去设置里关掉了自动更新，那时要能真的取消
        self._auto_update_timer = QTimer(self.app)
        self._auto_update_timer.setSingleShot(True)
        self._auto_update_timer.timeout.connect(self._check_update_quietly)
        self._auto_update_timer.start(int(updater.STARTUP_DELAY_SEC * 1000))

    def _install_wake_listener(self):
        """监听"另一个进程请求显示主面板"。

        ## 场景

        编译态下用户又双击了一次图标 → 新进程发现自己不是唯一实例
        → 弹「已启动」提示。用户点「打开主面板」时，新进程通过
        命名事件通知**本进程**（正在运行的那个），本进程把主面板
        显示出来。

        ## 为什么用定时器轮询而不是 WaitForSingleObject

        后者会阻塞线程，要么占一个工作线程、要么阻塞事件循环。
        轮询一个事件句柄的开销极小（微秒级），1 秒一次可以忽略不计，
        换来的是**完全不碰线程模型**——不会重蹈"子线程里造控件"
        那类问题的覆辙。
        """
        self._wake_handle = None
        try:
            from core import single_instance

            self._wake_handle = single_instance.create_wake_event()
        except Exception:
            self._wake_handle = None

        if not self._wake_handle:
            return

        self._wake_timer = QTimer(self.app)
        self._wake_timer.setInterval(1000)
        self._wake_timer.timeout.connect(self._poll_wake_event)
        self._wake_timer.start()

    def _poll_wake_event(self):
        """检查唤醒事件是否被触发；触发了就显示主面板。"""
        h = getattr(self, "_wake_handle", None)
        if not h:
            return
        try:
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.WaitForSingleObject.argtypes = (ctypes.c_void_p,
                                                     ctypes.c_uint32)
            kernel32.WaitForSingleObject.restype = ctypes.c_uint32
            # 0 = 立即返回，不阻塞
            if kernel32.WaitForSingleObject(h, 0) != 0:
                return
            append_log("info", "app", "收到另一个进程的请求，打开主面板。")
            self.open_unified()
        except Exception:
            pass

    def _check_update_quietly(self):
        if getattr(self, "updater", None) is None:
            return
        append_log("info", "update", "开始检查更新…")
        self.updater.check()

    def _on_update_available(self, version, release):
        """发现新版本：静默下载（用户不必等）。"""
        append_log("info", "update", "发现新版本 %s，开始下载" % version)
        self._update_version = version
        self.updater.download()

    def _on_update_progress(self, pct):
        # 进度只在关于页展示，不打扰用户
        page = self._about_page_if_ready()
        fn = getattr(page, "set_update_progress", None)
        if callable(fn):
            try:
                fn(int(pct))
            except Exception:
                pass

    def _on_update_ready(self, version, path):
        """下载并校验完成：通知用户（可立即重启，也可退出时自动装）。"""
        append_log("info", "update",
                   "新版本 %s 已下载并校验通过，退出程序时会自动安装" % version)
        page = self._about_page_if_ready()
        fn = getattr(page, "set_update_ready", None)
        if callable(fn):
            try:
                fn(version)
            except Exception:
                pass
        try:
            if self.tray is not None:
                self.tray.showMessage(
                    "更新已就绪",
                    "新版本 %s 已下载。关闭程序时自动安装，或在「关于」页立即重启更新。"
                    % version,
                    QSystemTrayIcon.Information, 6000)
        except Exception:
            pass

    def _on_installing(self, version):
        append_log("info", "update", "正在安装 %s 并重启…" % version)

    def install_update_now(self):
        """关于页「立即重启更新」：安装后退出当前进程。"""
        if getattr(self, "updater", None) is None:
            return False
        ok = self.updater.install_now(append_log)
        if ok:
            self.app.quit()
        return ok

    def _install_update_on_exit(self):
        """退出时安装已下载的更新（对用户最无感）。"""
        try:
            if getattr(self, "updater", None) is not None \
                    and self.updater.has_pending_package():
                self.updater.install_on_exit(append_log)
        except Exception as e:
            append_log("warn", "update", "退出时安装更新失败：%r" % (e,))

    def _report_pending_update_result(self):
        """上次更新若未成功，提示一次（不重复安装，避免死循环）。

        两个信息来源：
          * `check_pending_result()` 比对**实际版本号**；
          * 脚本写的 `update_failed.txt`（回滚成功/失败都会写，
            内容是给人看的中文说明）。
        """
        from core import updater_install
        from core.version import get_build_version

        # 先处理脚本留下的失败说明（比版本号比对更直接）
        note = ""
        try:
            note = updater_install.read_failure_note()
        except Exception:
            note = ""

        try:
            state, ver = updater_install.check_pending_result(get_build_version())
        except Exception:
            state, ver = "none", ""

        if note:
            append_log("warn", "update", "更新失败：%s" % note)
            try:
                if self.tray is not None:
                    self.tray.showMessage(
                        "更新未完成", note, QSystemTrayIcon.Warning, 8000)
            except Exception:
                pass
            # 让用户在关于页也能看到
            try:
                page = self._about_page_if_ready()
                fn = getattr(page, "set_update_failed_note", None)
                if callable(fn):
                    fn(note)
            except Exception:
                pass
            updater_install.clear_failure_note()

        if state == "ok":
            append_log("info", "update", "已成功更新到 %s" % ver)
            try:
                if self.tray is not None:
                    self.tray.showMessage(
                        "更新完成", "已更新到 %s" % ver,
                        QSystemTrayIcon.Information, 4000)
            except Exception:
                pass
        elif state == "failed":
            if not note:
                append_log("warn", "update",
                           "上次更新到 %s 未成功（可能被取消或文件被占用）" % ver)
                try:
                    if self.tray is not None:
                        self.tray.showMessage(
                            "更新未完成",
                            "上次更新到 %s 没有成功，当前仍是原版本。"
                            % ver,
                            QSystemTrayIcon.Warning, 8000)
                except Exception:
                    pass
            updater_install.clear_pending()

    def _install_quit_hooks(self):
        q = self.app.aboutToQuit
        q.connect(self.hotkey.stop)
        q.connect(self.monitor.stop)
        q.connect(self.window.shutdown)
        # 退出时若有已下载待安装的更新，顺手装上（下次启动即为新版）。
        # 放在 flush 之前：安装脚本要等进程真正退出才开始替换文件，
        # 这里只是"启动脚本"，不影响随后的收尾。
        q.connect(self._install_update_on_exit)
        q.connect(self.state.flush)
        q.connect(self.user_kao.flush)
        q.connect(self.triggers.flush)
        # 情绪网络的在线学习结果：退出前落盘（否则这次会话学到的权重全丢）
        q.connect(self._flush_emotion_model)
        # 插件 shutdown 事件：主程序退出前通知（emit 内部已逐个隔离异常）
        q.connect(lambda: self.plugins.emit("shutdown"))
        # 先关掉插件可能残留的弹窗，再走各自的 flush：避免退出时弹窗回调打到已销毁对象
        q.connect(self.plugins.close_plugin_dialogs)
        q.connect(lambda: append_log("info", "app", "应用程序退出。"))

    # ------------------------------------------------------------------
    # 配置应用
    # ------------------------------------------------------------------
    def apply_config_change(self, new_values=None, scopes=(), surface=None):
        """**显式声明意图**的配置变更入口（新代码请用这个）。

        :param new_values: 要写入的键值（增量，不做全量替换）
        :param scopes: 影响范围，见 `core.config_bus` 的常量
        :param surface: 涉及的界面（`SURFACE` scope 用）

        ## 为什么需要它

        原来的 `apply_settings(new_cfg)` 靠**比对**新旧配置推断
        "什么变了、该刷新什么"。这个做法有三种结构性失效：

            1. 嵌套结构看不出变化 —— `surface_overrides` 里改了候选条，
               顶层字典对象没变，diff 判不出来 → 完全不重绘
            2. 值被提前写入 → `old` 读到新值，changed 恒为空
            3. 键名推不出意图 —— 同样是 `surface_overrides` 变了，
               到底该重绘哪个界面，diff 无法回答

        这条路径**不靠推断**：调用方直接说"我改了主题，影响候选条"，
        这里照着做。`test_theme_dataflow.py` 里有守卫测试盯着它。
        """
        from core import config_bus

        scopes = list(scopes or ())
        scopes.append(config_bus.CONFIG)

        results = self._scope_router.commit(
            self.config, new_values, scopes=scopes, surface=surface)

        # 落盘失败要记日志，但不阻断重绘
        for scope, r in results:
            if not r.ok and scope == config_bus.CONFIG:
                append_log("error", "config",
                           "配置落盘失败：%s" % (r.message or "未知"))
        return results

    def _register_config_handlers(self):
        """把各 scope 的处理函数注册到路由器上。

        ## 为什么集中在这里注册

        新增"改了要做什么"只要：加一个 scope 常量 + 在这里注册一个
        handler。不需要去改 `apply_settings` 里那一长串 if。
        """
        from core import config_bus as CB

        self._scope_router = CB.ScopeRouter()
        self._scope_router.set_logger(append_log)

        def _on_config(event):
            try:
                save_config(self.config)
            except Exception as e:
                return CB.Handler(False, repr(e))
            return CB.OK

        def _on_theme(event):
            ctrl = getattr(self, "theme_ctrl", None)
            if ctrl is None:
                return CB.OK
            ctrl.set_config(self.config, notify=False)
            self._apply_theme_with_fade(self.theme_ctrl.current())
            return CB.OK

        def _on_surface(event):
            """某个界面的外观变了 → 只重绘那个界面。

            这是"改候选条却把主窗口也换肤"的解耦点：
            以前所有变更都走 `apply_settings`，它无条件重贴主窗口的 QSS。
            现在按 `event["surface"]` 精确分派。
            """
            surface = (event or {}).get("surface")
            try:
                self._repaint_surface(surface)
            except Exception as e:
                return CB.Handler(False, repr(e))
            return CB.OK

        def _on_hotkey(event):
            try:
                self.hotkey_reregister()
            except Exception:
                pass
            return CB.OK

        def _on_autostart(event):
            try:
                want = bool(self.config.get("autostart", False))
                use_task = bool(self.config.get("use_uia_elevation", False))
                ok, msg = autostart.set_autostart(
                    want, use_task=want and use_task)
                append_log("info" if ok else "warn", "autostart", msg)
            except Exception:
                pass
            return CB.OK

        def _on_fonts(event):
            try:
                self._apply_theme_object(self.theme_ctrl.current())
            except Exception:
                pass
            return CB.OK

        self._scope_router.register(CB.CONFIG, _on_config)
        self._scope_router.register(CB.THEME, _on_theme)
        self._scope_router.register(CB.SURFACE, _on_surface)
        self._scope_router.register(CB.HOTKEY, _on_hotkey)
        self._scope_router.register(CB.AUTOSTART, _on_autostart)
        self._scope_router.register(CB.FONTS, _on_fonts)

    def _repaint_surface(self, surface=None):
        """重绘指定界面；`None` 表示全部。

        各界面各自持有一份材质合成缓存，参数变了必须让它重算——
        但**只算该重算的那个**，否则改候选条会把主窗口整窗重铺
        （≈340ms 的卡顿，而且看起来像"主窗口也被切换了主题"）。
        """
        targets = ([surface] if surface
                   else ["main", "picker", "log", "plugin", "menu", "dialog"])
        for s in targets:
            try:
                if s == "main":
                    u = getattr(self, "unified", None)
                    if u is not None:
                        if hasattr(u, "invalidate_material_cards"):
                            u.invalidate_material_cards()
                        u.update()
                elif s == "picker":
                    w = getattr(self, "window", None)
                    if w is not None and hasattr(w, "invalidate_material"):
                        w.invalidate_material()
                        w.update()
                elif s == "menu":
                    self._theme_tray_menu()
                elif s == "log":
                    v = getattr(self, "log_viewer", None)
                    if v is not None and hasattr(v, "invalidate_material"):
                        v.invalidate_material()
                        v.update()
            except Exception:
                pass

    def apply_settings(self, new_cfg):
        """配置变更的唯一落盘 + 广播入口。

        按「真正变化的键」分流：QSS 重贴、注册表写入、热键重注册都只在对应键
        变化时才做。全量重刷实测 ≈900ms，其中 app 级 QSS ≈500ms、统一窗口整窗
        重铺 ≈340ms —— 全部无条件执行的话，改任何一项设置都会卡掉近一秒。
        """
        old = dict(self.config)
        # 原地更新：config 这个 dict 的身份必须保持不变——PluginManager 持有引用，
        # 替换对象会让它继续读写一份已被丢弃的旧字典。
        self.config.clear()
        self.config.update(new_cfg)
        changed = {k for k, v in self.config.items() if old.get(k) != v}
        changed |= {k for k in old if k not in self.config}

        try:
            save_config(self.config)
        except Exception as e:
            # 磁盘只读 / 被占用 / 目录不可写时，不能因为落盘失败就中断整个「应用设置」：
            # 内存配置已更新，先让各项功能按新值生效，写盘失败单独记一条日志。
            append_log("error", "config", "配置落盘失败：%r" % (e,))

        if "autostart" in changed and autostart.is_supported():
            # 开启 UIA 提权时，自启动要改用「计划任务」才能真正带管理员权限；
            # 否则每次开机启动后还得再弹一次 UAC（本功能就是要避免这个）。
            want = bool(self.config.get("autostart", False))
            use_task = bool(self.config.get("use_uia_elevation", False))
            ok, msg = autostart.set_autostart(want, use_task=want and use_task)
            append_log("info" if ok else "warn", "autostart", msg)

        # ---------- 分流：换肤 vs 纯视觉 ----------
        # 这两类改动的代价差一个数量级（QSS 重贴 1~2.5s vs 重绘一帧），
        # 混在一个函数里会互相污染：见下面 `_apply_visual_settings` 的说明。
        if self._is_theme_change(changed):
            self._apply_theme_settings(changed)
        else:
            self._apply_visual_settings(changed)

    #: 影响「主题色板」的键。任何一个变了都要走完整的换肤流程。
    _THEME_KEYS = frozenset({
        "theme", "theme_mode", "theme_preset", "accent_mode", "accent_custom",
        "theme_profile",
    })

    def _is_theme_change(self, changed):
        """这次改动是否需要重新构建色板（= 换肤）。

        `theme_profile` 必须算进来：表面覆盖层（候选条独立配色）就存在
        它里面，改候选条的主题色不会改动任何平铺键，只改这一个嵌套结构。
        """
        return bool(self._THEME_KEYS & changed)

    def _apply_theme_settings(self, changed):
        """**换肤路径**：重贴 QSS、重铺主窗口、同步所有窗口。

        只在主题色板真的变了时才走这里。代价是 1~2.5 秒（QSS 全量重算），
        所以必须藏进淡出过渡里，且绝不能被「拖不透明度滑块」这类
        高频改动触发。

        ## 为什么单独成函数

        旧版把这些逻辑和「纯视觉改动」写在同一段直线代码里，中间用
        `theme_changed` 拦一下、再 `return` 掉后续。结果：

            if theme_changed:
                self._apply_theme_with_fade(...)
                return                       # ← 直接返回

            ...（40 行）

            if theme_changed:                # ← 永远不成立
                self._theme_log_viewer(...)  # ← 死代码
                self._update_system_theme_watcher()

        那段 `if theme_changed` 是重构残留：真正的调用被挪进了
        `_apply_theme_with_fade` 的分片里，这里忘了删。拆成两个函数后
        这种「同一条件判两次、其中一次永远为假」的结构就不可能再出现。
        """
        # 把最新配置推给 controller —— 它负责重算色板并广播
        ctrl = getattr(self, "theme_ctrl", None)
        if ctrl is not None:
            ctrl.set_config(self.config, notify=False)

        effective_theme = resolve_theme_name(
            self.config.get("theme_mode")
            or self.config.get("theme", "light"))
        self._apply_theme_with_fade(effective_theme)

    def _apply_visual_settings(self, changed):
        """**纯视觉路径**：不重建色板，只让各窗口按新参数重绘。

        ## 为什么不能和换肤走同一条路

        这里的典型改动是「拖动不透明度滑块」「调材质强度」——每秒可能
        触发十几到几十次。而换肤路径里 `app.setStyleSheet()` 实测
        0.5~2.5 秒。两者混在一起的后果是：拖一下滑块，界面卡半秒。

        `_LIGHT_CHANGE_KEYS` 里列的就是「只影响绘制、不影响布局/控件结构」
        的键，它们只需要 `refresh_visuals()`（重绘一帧）。
        """
        ctrl = getattr(self, "theme_ctrl", None)
        if ctrl is not None:
            theme_now = ctrl.current()
            self._apply_theme_object(theme_now)
            set_app_theme(theme_now)
        else:
            effective_theme = resolve_theme_name(
                self.config.get("theme_mode")
                or self.config.get("theme", "light"))
            self._apply_app_theme(effective_theme)
            set_app_theme(getattr(self, "theme_obj", None) or effective_theme)

        # ---------- 按"变化的内容"决定刷新广度 ----------
        # 全量刷新实测 ≈320ms（unified.apply_config 160 + settings 刷新 152），
        # 拖动不透明度滑块松手就走一遍会明显卡顿。但改 alpha 根本不需要
        # 重贴 QSS、也不需要重建设置页控件——只需要重绘。
        visual_only = changed <= _LIGHT_CHANGE_KEYS

        self.window.apply_config(self.config)
        if visual_only:
            # 透明/不透明度这类只影响绘制的改动：全窗口 update() 即可。
            # unified 内部会重新计算基底色，paintEvent 下一帧就反映新值。
            self.unified.refresh_visuals()
        else:
            self.unified.apply_config(self.config)

        effective_theme = resolve_theme_name(
            self.config.get("theme_mode")
            or self.config.get("theme", "light"))
        self.plugins.set_theme_name(effective_theme)
        self.state.max_recent = int(self.config.get("max_recent", 30))
        self.plugins.emit("config_changed", self.config)
        # 自动更新开关变化：开→立即排一次检查；关→取消已排的检查
        if "auto_update" in changed:
            self._on_auto_update_switched()
        # 情绪推荐：把「开关 / 灵敏度 / 是否学习」同步给分类器，实时生效
        self._apply_emotion_config()

        if "hotkey" in changed:
            # 录制完新热键必须立刻重注册，否则新组合键要等下次启动才生效。
            self._reload_hotkey()

        # 只有「用户本次主动把 UIA 提权开关打开」才做 UIA 检查。
        # 原先每次 apply_settings 都调一次，既白跑一遍 native 调用，
        # 又可能弹出模态提示框卡住界面（改个不透明度被 UIA 弹窗拦下）。
        uia_turned_on = ("use_uia_elevation" in changed
                         and bool(self.config.get("use_uia_elevation", False)))
        if uia_turned_on:
            self._handle_uia_status(allow_elevate=True)
        elif "use_uia_elevation" in changed:
            # 关掉时也要检查（要从 UIAccess 令牌重启回普通权限）
            self._handle_uia_status(allow_elevate=False)
        self._sync_auto_popup()

    def _apply_theme_with_fade(self, effective_theme):
        """换主题：把耗时的换肤动作藏进「后退 + 遮罩」的过渡里。

        ## 为什么返回生成器

        换肤分成几步，每步几百毫秒。如果一口气同步跑完，事件循环
        在这 1~2 秒里完全不转——**加载图标会定格不动**，遮罩也静止，
        用户看到一个僵死的界面。

        所以这里写成生成器，每做完一步 `yield` 一次；
        `ThemeFader._run_steps` 会在两次 yield 之间跑一轮事件循环，
        图标的旋转定时器因此能持续触发。

        ⚠ 不能改用后台线程做这些事：Qt 控件只能在主线程碰。
        """

        def _steps():
            self.unified._in_theme_fade = True
            try:
                # ① 应用级 QSS：最大的一块（0.9~1.4 秒）。
                #    分两段贴，中间让出一轮事件循环——否则整段一次贴完，
                #    加载图标在这 1.3 秒里一格都转不动。
                #
                # 主题从 controller 取（唯一真相），不再自己 build。
                ctrl = getattr(self, "theme_ctrl", None)
                theme_now = ctrl.current() if ctrl is not None else None
                if theme_now is not None:
                    self.theme_obj = theme_now
                    chunked = self._apply_theme_object(theme_now, chunked=True)
                    set_app_theme(theme_now)
                else:
                    chunked = self._apply_app_theme(effective_theme, chunked=True)
                    set_app_theme(getattr(self, "theme_obj", None)
                                  or effective_theme)
                if chunked is not None:
                    for _ in chunked:
                        yield
                yield
                # ② 日志窗口（可能开着）
                # 传完整主题：明暗名会丢掉配色预设，日志窗口就跟不上换肤
                self._theme_log_viewer(
                    theme=getattr(self, "theme_obj", None))
                self._update_system_theme_watcher()
                yield
                # ③ 候选条窗口
                self.window.apply_config(self.config)
                yield
                # ④ 主窗口：主题、QSS、子页广播
                self.unified._apply_config_now(self.config)
                yield
                # ⑤ 插件与背景
                self.plugins.set_theme_name(effective_theme)
                self.plugins.emit("config_changed", self.config)
                self.unified._update_backdrop()
                yield
            except Exception as e:
                append_log("error", "theme", "切换主题失败：%r" % (e,))
                import traceback
                traceback.print_exc()
            finally:
                self.unified._in_theme_fade = False

        # 主窗口不可见时（无头/后台）不做动画，直接执行
        fader = getattr(self.unified, "_theme_fader", None)
        if fader is None or not self.unified.isVisible():
            for _ in _steps():
                pass
            return
        fader.run(_steps, dark=(effective_theme == "dark"))

    def _reload_hotkey(self):
        """按当前配置重新注册全局热键。"""
        if getattr(self.unified.settings_page, "_capturing", False):
            # 正在录制：此时注册会把刚录的组合键当场吃掉，等录制结束后的恢复流程处理
            return
        self.hotkey.start(self.config.get("hotkey", HOTKEY_DEFAULT))

    def _handle_uia_status(self, allow_elevate=False):
        """开启了 UIA 提权但本次没生效时，给出一次性提示。

        :param allow_elevate: 是否允许弹 UAC 申请管理员权限。
            **只在用户主动开启该功能时传 True**——启动期必须传 False，
            否则每次开机都会弹 UAC，这与"开机自启自动提权"的目标相反。
        """
        status = uia_elevation.ensure_uiaccess(
            self.config, append_log, allow_elevate=allow_elevate)
        if not self.config.get("use_uia_elevation", False):
            return
        if status.get("granted"):
            return
        # 已经弹过 UAC 并以管理员重启：旧进程必须退出，否则会有两个实例
        # （新实例会继续走 UIAccess 令牌流程）。
        if status.get("relaunched") and status.get("elevate_requested"):
            self._quit_for_elevation()
            return
        if status.get("relaunched"):
            return
        self._warn_uia_once(status)

    def _quit_for_elevation(self):
        """UAC 提权已成功启动新实例，优雅退出当前进程。"""
        try:
            append_log("info", "uia_elev",
                       "已以管理员身份启动新实例，当前进程退出")
        except Exception:
            pass
        try:
            # 先把插件与各类 store 收尾，避免半写文件
            self.plugins.emit("shutdown")
            for obj in (self.state, self.user_kao, self.triggers):
                flush = getattr(obj, "flush", None)
                if callable(flush):
                    flush()
        except Exception:
            pass
        self.app.quit()

    def _warn_uia_once(self, uia_status):
        """「已开启 UIA 提权但本次未生效」只提示一次。

        必须用 self._uia_warn_shown（而不是函数内局部变量）：原先是模块级标记 +
        函数内赋值却漏写 global，`if not uia_warn_shown` 会抛 UnboundLocalError，
        异常从 apply_settings 中途抛出，把它后面的「自动弹出监听启停」整段跳过，
        表现为开过 UIA 提权之后改自动弹出开关不生效。

        ⚠ **用非模态弹窗**：`QMessageBox.warning()` 会开一个嵌套事件循环，
        在 `apply_settings` 调用链里会卡住整个界面（用户感觉"点一下卡住"）。
        改用 `open()` + `setAttribute(WA_DeleteOnClose)`，立即返回。
        """
        if self._uia_warn_shown:
            return
        self._uia_warn_shown = True
        try:
            box = QMessageBox(
                QMessageBox.Warning, "UIA 提权",
                uia_status.get("message") or "UIA 提权未生效，请查看日志。",
                QMessageBox.Ok, self.unified)
            box.setAttribute(Qt.WA_DeleteOnClose, True)
            box.open()
        except Exception:
            pass

    def _sync_auto_popup(self):
        """按「自动弹出」开关启停监听；统一窗口仍打开时保持暂停。"""
        if self.config.get("auto_popup", True):
            self.monitor.start()
            if self.window.isVisible() or self.unified.isVisible():
                self.monitor.pause()
        else:
            self.monitor.stop()

    def _preview_picker_opacity(self, value):
        """候选条不透明度实时预览（拖动滑块时即时生效，落盘仍走 apply_settings）。"""
        try:
            if getattr(self.window, "_panel_bg", None) is not None:
                self.window._panel_bg.setAlphaF(max(0.3, min(1.0, value)))
                self.window.repaint()
        except Exception:
            pass

    def _refresh_valid_items(self):
        self.state.valid_items = set(_valid_item_pool(
            self.data, self.user_kao, self.triggers))

    def _on_plugins_changed(self):
        self.plugins.refresh_sources(self.data)
        self._refresh_valid_items()

    def _developer_mode(self):
        return bool(self.config.get("developer_mode", False))

    # ------------------------------------------------------------------
    # 主题跟随
    # ------------------------------------------------------------------
    def _check_system_theme(self):
        """轮询系统深浅色与系统强调色；只有相关配置开启时才生效。

        ## 为什么要同时盯两个

        `theme_mode=system` 时用户改系统深浅色，界面要跟着变；
        `accent_mode=system` 时用户在 Windows 设置里换了个强调色，
        按钮/选中态也要跟着变。

        两者独立，所以定时器在任一模式开启时都要跑。用"上次签名"
        比较，避免每 2 秒无谓地重贴 QSS（那东西一次 0.4~1 秒）。
        """
        from ui.theme_manager import system_accent_color

        need_mode = (self._theme_mode() == "system")
        need_accent = (self.config.get("accent_mode") == "system")
        if not need_mode and not need_accent:
            return

        current = system_theme_name() if need_mode else None
        accent = system_accent_color() if need_accent else None
        sig = (current, accent)
        if sig == getattr(self, "_last_system_signature", None):
            return
        self._last_system_signature = sig
        if need_mode:
            self._last_system_theme = current

        theme = build_theme(self.config, mode_override=current)
        self.theme_obj = theme
        self.app.setStyleSheet(
            theme.style_sheet(glass=_glass_enabled(self.config)))
        if self.menu is not None:
            self.menu.setStyleSheet(theme.menu_style(
            glass=getattr(self.menu, "material_enabled", lambda: False)()))
        set_app_theme(theme)
        if self.window is not None:
            self.window.apply_config(self.config)
        if self.unified is not None:
            self.unified.apply_config(self.config)
        self._theme_log_viewer(
                theme_name=current or resolved_mode_of(self.config),
                theme=getattr(self, "theme_obj", None))

    def _theme_mode(self):
        """当前配置的明暗模式（兼容旧 theme 键）。"""
        return (self.config.get("theme_mode")
                or self.config.get("theme", "light"))

    def _update_system_theme_watcher(self):
        # 任一"跟随系统"开启就要轮询：明暗变了、或系统强调色变了，
        # 都要重新构建主题。两者都关掉时定时器完全不跑（零开销）。
        need = (self._theme_mode() == "system"
                or self.config.get("accent_mode") == "system")
        if need:
            if not self._system_theme_timer.isActive():
                self._last_system_theme = system_theme_name()
                self._last_system_signature = None   # 强制首帧同步一次
                self._system_theme_timer.start()
        else:
            self._system_theme_timer.stop()

    def _theme_log_viewer(self, theme_name=None, theme=None):
        """给开着的日志窗口换肤（销毁过/从没开过则跳过）。

        ⚠ 必须传**完整 Theme 对象**。

        原来只传 `theme.name`（"light"/"dark"），日志窗口内部用
        `Theme(name)` 重建，配色预设（午夜蓝/自定义）全部丢失——
        表现就是"日志窗口没接入主题"。
        """
        w = self._log_viewer
        if w is not None and shiboken_is_valid(w):
            try:
                if theme is not None:
                    w.set_theme(theme=theme)
                else:
                    w.set_theme(theme_name)
            except Exception as e:
                append_log("warn", "theme", "日志窗口换肤失败：%r" % (e,))

    def _refresh_tray_menu(self):
        """托盘菜单每次弹出前刷新外观，保证两次打开看起来一致。

        见 `aboutToShow` 连接处的说明：菜单是常驻对象，两次弹出之间
        可能被主题广播等改过内部状态，导致第二次的观感与第一次不同。
        这里在显示前把主题解析、样式重贴、玻璃缓存都重置一遍。
        """
        try:
            self._theme_tray_menu()
        except Exception:
            pass

    def _theme_tray_menu(self, theme=None):
        """给托盘右键菜单换肤。

        ## 为什么要单独处理

        独立 `QMenu`（由托盘图标弹出、无父 widget）**不继承 app 的全局
        QSS**，所以主题切换后它仍是系统默认的白底黑字——与整体风格脱节。
        创建时虽然涂过一次色，但那个样式是**快照**，切主题后不会自己更新，
        必须由 ThemeController 的广播重新推一次。

        ## 支持单独配置（surface="menu"）

        菜单很小，有时主窗口用深色、菜单反而保持浅色更好认。所以这里
        不再直接复用主主题，而是按 `menu` 表面解析：

            主配置 ← menu 表面的覆盖层（用户在外观页为托盘菜单单独设的）

        没单独设过就沿用主配置，行为和以前一致。
        """
        menu = getattr(self, "menu", None)
        if menu is None:
            return
        try:
            t = self._menu_surface_theme(theme)
            # 自绘玻璃：刷新 composer（读 menu 表面配置）+ 清缓存重绘。
            # QSS 只负责菜单项的文字/选中色，背景由 GlassMenu 自绘。
            if hasattr(menu, "refresh_material"):
                menu.refresh_material()
            # 样式表重贴前先清空一次。
            #
            # Qt 对"同一个 widget 反复 setStyleSheet"有内部复用/增量处理，
            # 常驻的 QMenu 在两次弹出之间重贴同一个串时，偶尔不会触发完整
            # 的 repolish，表现为"第二次打开观感变了"。
            # 先置空再设置，强制走一次完整的样式解析。
            menu.setStyleSheet("")
            menu.setStyleSheet(t.menu_style(
                glass=bool(getattr(menu, "material_enabled", lambda: False)())))
            try:
                menu.update()
            except Exception:
                pass
        except Exception as e:
            append_log("warn", "theme", "托盘菜单换肤失败：%r" % (e,))

    def _menu_surface_theme(self, fallback=None):
        """按 `menu` 表面解析出托盘菜单该用的主题。

        ## 两种来源

        * 用户在「外观 → 托盘菜单 → 独立配置」里设过 → 用那份
        * 没设过 → 用主主题（`fallback`，缺省取 theme_obj）

        ## 为什么要重新 build 而不是改 fallback

        `fallback` 是**主主题对象**，直接改它会污染其它窗口。
        单界面覆盖只影响这一个菜单，所以必须按解析结果重建一个新主题。
        """
        base = fallback if fallback is not None else getattr(
            self, "theme_obj", None)

        try:
            from core.theme_profile import has_override, resolve

            if has_override(self.config, "menu"):
                params = resolve(self.config, "menu")
                from ui.theme_manager import build_theme

                return build_theme(
                    {"theme_mode": params.get("theme_mode", "light"),
                     "theme_preset": params.get("theme_preset", "classic")})
        except Exception:
            pass

        if base is not None:
            return base
        from ui.theme_manager import build_theme

        return build_theme(self.config)

    # ------------------------------------------------------------------
    # 注入链路
    # ------------------------------------------------------------------
    def on_selected(self, text, ctx=None):
        """候选/库页/搜索页选中颜文字后的统一上屏入口。"""
        method = self.config.get("input_method", "clipboard")
        ctx = dict(ctx or {})
        # 插件输出转换：上屏前的文本改写（priority 小者先执行；
        # 单个插件异常已在 run_transforms 内部隔离，不会阻断注入）
        text = self.plugins.run_transforms(text, ctx)
        # 先告知监听器「这段文本是我们自己送进去的」：进入静默期 + 后续采样时剔除，
        # 否则颜文字里的 "?"「哇」等字符会被当成用户新输入，导致上屏后又弹一次
        self.monitor.notify_injected(text)
        self.bus.log("注入", "主程序", "注入颜文字：%s（方式=%s）" % (text, method))
        self.plugins.emit("before_insert", text, ctx)

        # 记进「注入历史」：与 usage（累计次数）不同，这是一条按时间排的
        # 流水，用来支持「刚才那个再来一次」。
        try:
            self.state.add_history(text, source=ctx.get("source") or "")
        except Exception as e:
            append_log("warn", "inject", "记录注入历史失败：%r" % (e,))

        # 教推荐网络：这次在「这些候选」里选了「这条」。
        # 只在从候选条里选的时候学——库页浏览、Ctrl+R 重复这类
        # 不代表「在当前情境下的偏好」，喂进去反而是噪声。
        #
        # 用户可在设置里关闭学习（`rank_learning`）。关闭后**只是不再学**，
        # 已经学到的不受影响——和情绪学习那个开关的行为保持一致。
        try:
            shown = ctx.get("_shown")
            if (shown and ctx.get("source") in (None, "", "picker")
                    and bool(self.config.get("rank_learning", True))):
                self.state.learn_selection(text, shown)
        except Exception as e:
            append_log("warn", "rank", "推荐网络学习失败：%r" % (e,))

        trigger_word = ctx.get("trigger_word") or ""
        if ctx.get("delete_trigger") and trigger_word:
            self._apply_trigger_with_delete(text, method, trigger_word)
        else:
            # 延迟一拍，确保面板隐藏、焦点已回到原窗口后再注入文本
            QTimer.singleShot(
                0, lambda: self.injector.inject(text, method))
        self.plugins.emit("after_insert", text, ctx)
        # 使用统计（任何来源的插入都在此汇聚）：放到注入调度之后并兜底捕获异常，
        # 确保统计逻辑的任何意外都不会阻断注入（曾导致「剪贴板模式失效」）
        try:
            self.state.record_usage(text)
        except Exception:
            pass
        # 在线学习：用户选了某情绪下的颜文字 = 给了一次"情绪判断正确"的反馈。
        # 用这一次样本对网络做一次 SGD 更新（约 0.3ms），逐渐贴合这个用户的表达习惯。
        self._learn_emotion(text, ctx)

    def _on_emotion_detected(self, emotion, source_text=""):
        """情绪命中：受 `emotion_suggest` 开关控制，并记录"已展示待确认"。

        记录是为了支持"用户看到了但没选"的弱反馈（见 `_learn_emotion_ignored`）。
        """
        if not self._emotion_suggest_enabled():
            return
        self._pending_emotion = (emotion, source_text)
        self.window.show_for_emotion(emotion, source_text)

    def _learn_emotion_ignored(self):
        """面板被关掉时，如果情绪推荐没被采用，给一次很弱的负反馈。

        只在"弹了、没选、又关掉了"这三件事都成立时触发，
        且学习率极低（见 `EmotionClassifier.learn_ignored`）——
        用户可能只是没找到合适的，不该被当成"判错了"重罚。
        """
        pending = getattr(self, "_pending_emotion", None)
        if not pending:
            return
        self._pending_emotion = None
        try:
            from core import emotion_classifier
            clf = emotion_classifier.shared()
            if clf.learning_enabled:
                clf.learn_ignored(pending[1], pending[0])
                clf.maybe_autosave(every=20)
        except Exception:
            pass

    def install_update_from_package(self, package_path, version=""):
        """安装**指定路径**的更新包（关于页手动下载后用）。

        ## 为什么需要它

        自动更新开关关掉后，用户仍可能在「关于」页手动检查更新。
        以前那条路径只把 zip 保存下来、提示用户自己去解压替换——
        对普通用户来说等于"没更新成功"。

        现在手动下载完也走同一套安装器：解压 → 启动替换脚本 → 重启。

        :return: 是否成功启动了安装流程
        """
        try:
            from core import updater_install

            if not updater_install.can_self_update():
                append_log("warn", "update",
                           "当前形态无法自动安装：%s"
                           % updater_install.install_dir())
                return False

            staging, _exe = updater_install.prepare(package_path, append_log)
            try:
                updater_install.write_pending(version or "")
                updater_install.launch_installer(staging, append_log)
            except Exception:
                # 启动失败：清掉暂存目录和标记，不能留下半成品
                import shutil
                shutil.rmtree(staging, ignore_errors=True)
                updater_install.clear_pending()
                raise

            append_log("info", "update",
                       "已启动安装程序，即将退出并替换为新版本")
            QTimer.singleShot(200, self.app.quit)
            return True
        except Exception as e:
            append_log("error", "update", "安装失败：%r" % (e,))
            return False

    def _on_auto_update_switched(self):
        """用户在设置里切换「自动检查更新」后的即时反应。

        * 打开：不必等到下次启动，**立刻**排一次检查（30 秒后）。
        * 关闭：把已排的检查取消，避免用户关了还偷偷检查。
        """
        from core import updater

        enabled = bool(self.config.get("auto_update", True))
        if not enabled:
            t = getattr(self, "_auto_update_timer", None)
            if t is not None:
                try:
                    t.stop()
                except Exception:
                    pass
            append_log("info", "update", "已关闭自动检查更新")
            return

        if getattr(self, "updater", None) is None:
            if not updater.is_supported():
                return
            self.updater = updater.AutoUpdater(self.config)
            self.updater.update_available.connect(self._on_update_available)
            self.updater.up_to_date.connect(
                lambda v: append_log("info", "update", "已是最新版本 %s" % v))
            self.updater.error.connect(
                lambda m: append_log("warn", "update", m))
            self.updater.progress.connect(self._on_update_progress)
            self.updater.ready_to_install.connect(self._on_update_ready)
            self.updater.installing.connect(self._on_installing)

        append_log("info", "update", "已开启自动检查更新，稍后开始检查")
        QTimer.singleShot(3000, self._check_update_quietly)

    def _apply_emotion_config(self):
        """把情绪推荐相关配置同步到分类器与监听器。

        三个键各管一件事：
          * `emotion_suggest`     —— 关掉后完全不按情绪推荐（热键唤起作用照旧）
          * `emotion_sensitivity` —— 0~100，换算成置信度阈值
          * `emotion_learning`    —— 关掉后不再根据用户选择调整模型
        """
        try:
            from core import emotion_classifier
            clf = emotion_classifier.shared()
            clf.configure(
                sensitivity=self.config.get("emotion_sensitivity", 50),
                learning_enabled=bool(self.config.get("emotion_learning", True)),
                ai_enabled=bool(self.config.get("emotion_use_ai", True)),
            )
        except Exception as e:
            append_log("warn", "emotion", "同步情绪配置失败：%r" % (e,))

    def _emotion_suggest_enabled(self):
        return bool(self.config.get("emotion_suggest", True))

    def _learn_emotion(self, text, ctx):
        """把「用户选了这张颜文字」当作情绪反馈，增量更新网络。

        **什么算有效反馈**：候选条是因为某个情绪弹出的（`ctx["emotion"]`），
        用户从中选了一张——说明那一刻他确实想表达这个情绪。这是最强的信号。

        其它来源（手动唤起、搜索页、库页）不带情绪上下文，不能当作情绪标签，
        否则会把噪声教给网络。

        学完每 20 次落盘一次；应用退出时再 flush 一次。
        """
        try:
            emotion = (ctx or {}).get("emotion")
            if not emotion:
                return
            sample = (ctx or {}).get("source_text") or ""
            if not sample:
                return
            from core import emotion_classifier
            clf = emotion_classifier.shared()
            if clf.learn_from_choice(sample, emotion):
                clf.maybe_autosave(every=20)
                # 用户采用了这次推荐：清掉"待确认"，避免被当成忽略
                self._pending_emotion = None
        except Exception as e:
            append_log("warn", "emotion", "在线学习失败：%r" % (e,))

    def _flush_emotion_model(self):
        """退出前把增量学到的权重落盘。"""
        try:
            from core import emotion_classifier
            clf = emotion_classifier.shared()
            if clf.save_user_model():
                append_log("info", "emotion", "已保存情绪模型的个性化学习结果")
        except Exception:
            pass

    def _cursor_tail_equals(self, word):
        """最佳努力确认光标左侧「恰好是触发词」，避免误删其它内容。

        原生编辑框走 WM_GETTEXT（亚毫秒）；浏览器 / Electron 走 UI Automation（带超时）。
        任一读取失败或结尾不匹配都返回 False —— 此时保守地不删除、只注入，
        宁可保留触发词，也绝不误删用户已写下的其它文字。
        """
        if not word:
            return False
        n = len(word)
        try:
            text = win_utils.get_focused_text(n)
            if text and text[-n:] == word:
                return True
        except Exception:
            pass
        if uia_text is not None:
            try:
                text = uia_text.get_focused_text(n, timeout=0.15)
                if text and text[-n:] == word:
                    return True
            except Exception:
                pass
        return False

    def extract_from_clipboard(self):
        """从剪贴板提取颜文字，弹窗供一键收藏。

        ## 为什么用剪贴板

        试过用 UIA 遍历聊天窗口的 UI 树，结论是不该走那条路：
        微信/QQ 大量自绘控件，UIA 树经常是空的；还要处理"读哪个窗口"
        "权限够不够"等问题。

        剪贴板方案则是**用户已经明确表达了意图**——他手动选中了、
        手动复制了。我们只负责从中挑出颜文字，兼容一切软件。

        :return: 收藏的条数（0 表示没提取到或用户取消）
        """
        from ui.extract_dialog import ExtractDialog, read_clipboard_items

        # 已知条目：用于在弹窗里标注"已在库中"，默认不重复勾选。
        #
        # ⚠ 这里**只算「我的颜文字」**，不要把内置库和收藏夹算进来。
        #
        # 原来的写法把三种来源混在一起，导致一个真实的 bug：
        # 用户从聊天里提取到一条**内置库里已有的**颜文字
        # （比如 `(◕‿◕)`），勾选后却只进了"收藏夹"，
        # 「我的颜文字」里看不到——但用户的本意就是"把它收进我的列表"。
        #
        # 内置库是只读素材，「我的颜文字」才是用户自己的收藏。
        # 两者不该混为一谈。
        try:
            known = set(self.user_kao.get_all()) if self.user_kao else set()
        except Exception:
            known = set()
        #: 内置库里的条目。只用于弹窗里的"内置库已有"标注——
        #: **不阻止**用户把它收进「我的颜文字」。
        try:
            builtin = set(self.data.get_items())
        except Exception:
            builtin = set()

        items, raw = read_clipboard_items()
        if not items:
            append_log("info", "extract",
                       "剪贴板里没找到颜文字（内容长度 %d）" % len(raw or ""))
            # 明确告知，而不是弹一个空窗口让人困惑
            self.tray.showMessage(
                "没找到颜文字",
                ("剪贴板里没有可识别的颜文字。\n"
                 "请先在聊天里选中含颜文字的文字并复制。")
                if not raw else
                ("剪贴板内容里没识别出颜文字。\n"
                 "（已读取 %d 个字符）" % len(raw)),
                QSystemTrayIcon.MessageIcon.Information, 4000)
            return 0

        dlg = ExtractDialog(items, theme=build_theme(self.config),
            parent=self.unified if self.unified.isVisible() else None,
            preexisting=known,
            in_builtin=builtin)
        if dlg.exec() != dlg.DialogCode.Accepted:
            return 0

        chosen = dlg.selected()
        if not chosen:
            return 0
        added = 0
        for text in chosen:
            try:
                if self.user_kao is None:
                    continue
                # 统一加进「我的颜文字」——这就是用户勾选时的心智模型。
                #
                # 不再区分"是否已在内置库/收藏夹"：
                # 用户点了收藏，东西就该出现在他自己的列表里。
                # 已在「我的颜文字」里的会被 UserKaomoji 自己去重。
                before = set(self.user_kao.get_all())
                self.user_kao.add_item(text, "收藏", "")
                if text not in before:
                    added += 1
                # 顺便标记为收藏，让它排在候选条前面
                try:
                    if text not in self.state.favorites:
                        self.state.toggle_favorite(text)
                except Exception:
                    pass
            except Exception as e:
                append_log("warn", "extract", "收藏失败：%r" % (e,))
        append_log("info", "extract", "从剪贴板收藏了 %d 条颜文字" % added)
        if added:
            self.tray.showMessage(
                "已收藏",
                "从剪贴板收下了 %d 条颜文字，可在「我的颜文字」里查看"
                % added,
                QSystemTrayIcon.MessageIcon.Information, 3000)
        return added

    def repeat_last_injected(self):
        """把上一条注入的颜文字再插一次（候选条里 Ctrl+R）。

        设计取舍：**只取上一条，不做"上一条历史"面板**。
        实景是"刚发完一句，下一句还想用同一个"——一次按键就够。
        翻更早的历史属于低频操作，不值得占一个热键。

        跳过最近一条是因为历史里第一条就是"上一次注入"，
        而用户此刻正在候选条里想复用**那个**。
        """
        text = ""
        try:
            text = self.state.last_injected(0)
        except Exception:
            text = ""
        if not text:
            append_log("info", "inject", "没有可重复的颜文字（历史为空）")
            return False
        # 走统一注入入口，保证监听器静默期、插件转换、历史记录都一致
        self.on_selected(text, {"source": "repeat"})
        return True

    def _apply_trigger_with_delete(self, text, method, trigger_word):
        """先安全删掉触发词，再注入颜文字；任何不确定都只注入不删除。"""
        n = len(trigger_word)

        def _do():
            if self._cursor_tail_equals(trigger_word):
                # 必须在「注入颜文字之前」删除：删完后光标回到触发词起点，
                # 再注入颜文字，最终只留下颜文字本身。反过来先注入再退格，
                # 退格会吃掉颜文字尾部字符，造成乱码。
                self.injector.delete_chars(n)
                QTimer.singleShot(
                    max(80, n * 12),
                    lambda: self.injector.inject(text, method))
            else:
                # 结尾已变化 / 无法确认：保守只注入，不删除
                self.injector.inject(text, method)

        QTimer.singleShot(0, _do)     # 等面板完全隐藏、焦点回到原窗口

    # ------------------------------------------------------------------
    # 窗口开关
    # ------------------------------------------------------------------
    def open_unified(self, page_key=None):
        """打开统一主面板（可指定页面）。

        **不动全局热键**。旧实现这里调 pause_global_hooks() 无条件 hotkey.stop()，
        而恢复只挂在 unified.finished（窗口 close 才发）上——用户只是打开设置页、
        再关掉（hide）时恢复永远不触发，热键就此永久失效，必须重启程序才能用。
        正确语义是：热键全程可用；只有「录制热键」期间临时停用（见
        _on_hotkey_capture），因为录制时按下的正是热键本身。
        """
        if self.window.isVisible():
            # 用 hide_now 而不是 dismiss：这里要求隐藏“同步完成”，
            # 因为紧跟其后的 monitor.pause() 依赖 hide 触发的 resume 已经跑完。
            self.window.hide_now()
        # 注意：hide_now() 会经 isVisibleChanged(False) → monitor.resume() 把监听
        # 重新打开，因此 monitor.pause() 必须放在 hide 之后，否则暂停会被刚才的
        # resume 抵消（仅在候选条当时正显示时触发），导致面板打开期间监听仍在跑。
        self.monitor.pause()
        if page_key:
            self.unified._set_page(page_key)
        self.unified.show()
        self.unified.raise_()
        self.unified.activateWindow()

    def _on_hotkey_capture(self, active):
        """设置页录制热键期间临时停用/恢复全局热键。

        录制时用户按下的就是即将绑定的组合键，热键若仍注册着，每按一次都会把
        候选条弹出来盖住设置页，同时也更容易和 pynput 抢同一组按键。
        """
        if active:
            self.hotkey.stop()
        else:
            self.hotkey.start(self.config.get("hotkey", HOTKEY_DEFAULT))

    def resume_global_hooks(self):
        """统一窗口关闭后恢复自动弹出监听。

        热键在打开窗口期间从未停用（见 open_unified），这里只管监听；
        若此时正好还在录制热键，则保持停用状态等录制流程收尾。
        """
        if self.config.get("auto_popup", True) and not getattr(
                self.unified.settings_page, "_capturing", False):
            self.monitor.resume()

    def _on_unified_output(self, text):
        """统一窗口内的搜索/库页选中颜文字：隐藏窗口、注入文本。"""
        self.unified.hide()
        # 先通知监听器注入，再恢复监听，避免把注入内容误判为用户输入
        self.on_selected(text)
        self.resume_global_hooks()

    def open_log_viewer(self):
        """打开（或复用）日志窗口。"""
        name = resolved_mode_of(self.config)
        # 用完整主题对象，而不是明暗名——只有它能带上配色预设
        theme = getattr(self, "theme_obj", None)
        if theme is None:
            from ui.theme_manager import build_theme

            theme = build_theme(self.config)
        w = self._log_viewer
        # 关闭时窗口自带 WA_DeleteOnClose，destroyed 会把引用置空；这里再兜一层
        # 有效性判断，防止极端时序下拿到已销毁的 C++ 对象。
        if not (w is not None and shiboken_is_valid(w)):
            w = show_log_viewer(LOG_BUFFER, parent=self.unified,
                                theme_name=name, theme=theme)
            self._log_viewer = w
            w.destroyed.connect(self._forget_log_viewer)
        else:
            w.set_theme(theme_name=name, theme=theme)
        w.show()
        w.raise_()
        w.activateWindow()
        return w

    def _forget_log_viewer(self):
        self._log_viewer = None

    def _maybe_show_update(self):
        try:
            from ui.update_dialog import UpdateDialog
            UpdateDialog.maybe_show(
                parent=self.unified,
                theme_name=resolved_mode_of(self.config))
        except Exception as e:
            append_log("warn", "update", "更新弹窗失败：%s" % e)

