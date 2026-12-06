"""`--diag` 自检：把图标字体与颜文字字体链的加载情况写到 diag.txt。

为什么放在 ui/ 而不是 core/：判定「字形是否真的可用」只能靠**真画一遍比对像素**
（`QRawFont.supportsCharacter` 在 Windows 上对印度语系字符会返回假阳性），
因此这里必然依赖 QPainter。主程序打包成窗口程序后没有控制台，
自检结果必须落盘，用户才能拿 diag.txt 反馈问题。
"""
import os
import sys

from PySide6.QtCore import Qt
from PySide6.QtGui import (
    QColor, QFont, QFontDatabase, QFontInfo, QImage, QPainter,
)

from core import runtime
from core.applog import MUTED_LOG_COUNT
from ui.fluent_icons import FONT_FILE, GLYPHS, char, font_status
from ui.win11_theme import kaomoji_font


def _render_glyph(font, ch, size):
    """把一个字符画到白底图片上，返回 (像素字节, 墨迹像素数)。

    豆腐块/缺字形的表现有两种：一片空白，或所有字符画出来一模一样。
    比 supportsCharacter 可靠。
    """
    img = QImage(size, size, QImage.Format_ARGB32)
    img.fill(QColor(255, 255, 255))
    p = QPainter(img)
    p.setFont(font)
    p.setPen(QColor(0, 0, 0))
    p.drawText(img.rect(), Qt.AlignCenter, ch)
    p.end()
    ink = sum(1 for y in range(size) for x in range(size)
              if img.pixelColor(x, y).lightness() < 200)
    return img.constBits().tobytes(), ink


def write_diag():
    """执行自检并将结果写入 diag.txt（打包态写 exe 同目录，源码态写项目根）。"""
    family, err = font_status()
    path = runtime.resource_path("ui", "fonts", FONT_FILE)
    lines = [
        "frozen        = %s" % runtime.is_frozen(),
        "font path     = %s" % path,
        "  isfile      = %s" % os.path.isfile(path),
        "  isdir       = %s" % os.path.isdir(path),
        "registered    = %r" % family,
        "error         = %r" % err,
    ]

    icon_font = QFont(family)
    icon_font.setPixelSize(24)
    lines.append("resolved      = %r" % QFontInfo(icon_font).family())

    # 逐个图标真画一遍：缺字形时要么空白，要么全部长一样
    shapes, blank = {}, []
    for name in GLYPHS:
        data, ink = _render_glyph(icon_font, char(name), 32)
        if ink < 6:
            blank.append(name)
        shapes.setdefault(data, []).append(name)
    identical = [v for v in shapes.values() if len(v) > 1]

    lines.append("blank glyphs  = %s" % (blank or "none"))
    lines.append("identical sets= %s" % (identical or "none"))

    # 颜文字字体链：库里混着印度语系字符，实测它们能不能真的画出字形
    kao_font = kaomoji_font(14)
    kao_font.setPixelSize(24)
    installed = set(QFontDatabase.families())
    lines.append("")
    lines.append("kaomoji font chain:")
    # 无头/offscreen 环境枚举不到系统字体，此时该项无意义，跳过判定。
    # 注意不能用 len(installed)==0 判断：ensure_icon_font() 已注册内置图标字体，
    # 字体库永远至少有 1 个。改判「回退链里一个系统字体都没装上」。
    degenerate = not any(fam in installed for fam in kao_font.families())
    if degenerate:
        lines.append("  (枚举不到任何系统字体——offscreen/无头环境，跳过此项检查)")
    lines.append("  families    = %s" % ", ".join(kao_font.families()))

    missing_kao = []
    if not degenerate:
        tofu, _ = _render_glyph(kao_font, "\uffff", 48)   # 一定是 .notdef 豆腐块，作参照
        # 标签只用 ASCII：诊断结果要往 stdout 打，Windows 控制台是 GBK 代码页，
        # 直接把 ಠ/દ 写进去会 UnicodeEncodeError。
        for label, ch in (("Kannada  U+0CA0", "\u0ca0"),
                          ("Gujarati U+0AA6", "\u0aa6")):
            data, ink = _render_glyph(kao_font, ch, 48)
            if data == tofu:
                state = "TOFU 豆腐块"
            elif ink < 6:
                state = "BLANK 空白"
            else:
                state = "OK"
            lines.append("  %-16s ink=%-5d %s" % (label, ink, state))
            if state != "OK":
                missing_kao.append(label)

    lines.append("  噪声告警过滤    = 已拦下 %d 条 qt.text.font.db"
                 % MUTED_LOG_COUNT["n"])

    # ---- 进程完整性级别 / 托盘可用性 ----
    #
    # ## 为什么要诊断这一项
    #
    # `Shell_NotifyIcon(NIM_ADD)` 返回 `ACCESS_DENIED`（错误码 5）时，
    # 托盘图标**完全不出现**，而 Qt 和本程序都不会报任何错——
    # 用户看到的是"程序在跑、热键能用、就是没有托盘"。
    #
    # 根因通常是：本进程完整性级别 **低于** 任务栏（explorer）。
    # Windows 的 UIPI 禁止低完整性进程向高完整性进程发窗口消息，
    # 而托盘注册正是"向任务栏发消息"。
    #
    # 正常情况两者都是 Medium。若本进程是 Low，就说明它被降权了
    # （父进程是低完整性、或经由受限令牌启动）。
    lines.append("")
    lines.append("integrity / tray:")
    try:
        from core import native_tray

        me = native_tray.integrity_level()
        lines.append("  this process = %s" % me)
        lines.append("  taskbar      = %s" % (native_tray.taskbar_integrity() or "?"))
        ok_tray, code = native_tray.probe_register()
        lines.append("  Shell_NotifyIcon = %s（%s）"
                     % ("OK" if ok_tray else "FAILED",
                        native_tray.explain_error(code)))
    except Exception as e:
        lines.append("  (检测失败：%r)" % (e,))

    ok = (not blank) and (not identical) and not err and not missing_kao
    lines.append("")
    lines.append("RESULT        = %s" % ("OK" if ok else "FAIL"))

    base = (os.path.dirname(sys.executable) if runtime.is_frozen()
            else runtime.source_base_dir())
    out = os.path.join(base, "diag.txt")
    text = "\n".join(lines) + "\n"
    try:
        with open(out, "w", encoding="utf-8") as fp:
            fp.write(text)
    except OSError:
        pass

    # 回显到控制台（可能不存在）
    #
    # ## 为什么必须判 None
    #
    # `--windowed` 打包后**没有控制台**，`sys.stdout` / `sys.stderr`
    # 在 PyInstaller 下就是 **None**，不是"有对象但写失败"。
    # 原来的写法：
    #
    #     try:
    #         sys.stdout.write(text)          # ← AttributeError
    #     except UnicodeEncodeError:          # ← 捕不到
    #         ...
    #
    # 结果：`--diag` 自检在**打包态下必然抛异常**，而它恰恰是用来
    # 排查打包问题的工具——工具自己坏了，而且只在需要它的时候坏。
    #
    # 更隐蔽的是：diag.txt 其实已经写好了（上面那段），
    # 所以用户看文件是成功的，只是控制台多一段 traceback。
    # 排查时很容易以为"自检失败了"。
    stream = sys.stdout
    if stream is None:
        return          # 无控制台：diag.txt 已写，到此为止
    try:
        stream.write(text)
    except UnicodeEncodeError:
        enc = getattr(stream, "encoding", "utf-8") or "utf-8"
        try:
            stream.write(text.encode(enc, "replace").decode(enc, "replace"))
        except Exception:
            pass
    except Exception:
        # 管道断开 / 句柄失效等：自检不该因此失败
        pass
