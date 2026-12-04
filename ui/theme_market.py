"""主题市场：管理、预览、导入导出所有主题包。

## 这个界面解决什么

原来用户只能有**一套**自定义主题，而且导入导出藏在「编辑…」对话框
里——想收集几套喜欢的主题、分享给朋友，都做不到。

现在是一页独立界面：

    左：主题列表（缩略图 + 名称 + 作者）
    右：详情（大预览 + 描述 + 色板 + 操作按钮）

## 为什么不做成"在线市场"

在线市场需要服务器、要处理失效链接、还要防别人上传奇怪内容。
而主题本身就是个小 JSON —— **文件分享就够了**：发微信、传网盘、
丢进群，对方导入即可。没有服务器也就没有单点故障。

## 操作

    新建     打开主题编辑器，基于当前色板调一套新的
    导入     选一个或多个 .json 主题包
    导出     把选中的主题存成文件（可以一次导多套）
    应用     切到这套主题
    重命名   改名字
    删除     从库里移除（会确认）
"""
import os

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFileDialog, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMessageBox, QPushButton, QVBoxLayout,
    QWidget,
)

from core import theme_library as TL
from core.theme_presets import CORE_KEYS, load_presets, resolve_palette
from ui.pages._scaffold import (
    body_text, caption, card, card_layout, page_layout, page_title,
)
from ui.widgets.theme_thumbnail import ThemeSwatchRow, ThemeThumbnail

#: 库里主题在 QListWidget 里的 UserRole（存 theme id）
ROLE_ID = Qt.UserRole + 1


class ThemeMarketDialog(QWidget):
    """主题市场（作为独立窗口/页面使用）。

    :param config: 主配置（用于"应用"时写回 theme_preset）
    :param theme: 当前主题对象（给控件做样式）
    :param on_apply: 应用主题的回调 `fn(preset_id)`；None 时只改配置不重绘
    """

    #: 用户要求应用某个主题（宿主连这个信号）
    apply_requested = Signal(str)
    #: 主题库发生变化（宿主可据此刷新外观页的预设下拉）
    library_changed = Signal()

    def __init__(self, config=None, theme=None, on_apply=None, parent=None):
        super().__init__(parent)
        self._config = config if isinstance(config, dict) else {}
        self._theme = theme
        self._on_apply = on_apply
        self._lib = TL.load_library()
        self._mode = "light"       # 预览哪种明暗
        self._build()
        self._reload_list()

    # ------------------------------------------------------------ 构建
    def _build(self):
        root = page_layout(self)
        root.addWidget(page_title("主题市场"))
        root.addWidget(caption(
            "主题是普通的 JSON 文件，可以直接发给别人——对方在这页"
            "点「导入主题包」就能用。"))

        row = QHBoxLayout()
        row.setSpacing(14)

        # ---- 左：列表 ----
        left = QVBoxLayout()
        left.setSpacing(8)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索主题名称 / 作者…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(lambda *_a: self._reload_list())
        left.addWidget(self.search)

        self.list_w = QListWidget()
        self.list_w.setMinimumWidth(300)
        self.list_w.currentItemChanged.connect(
            lambda *_a: self._refresh_detail())
        left.addWidget(self.list_w, 1)

        left_card = card()
        lc = card_layout(left_card, margins=(12, 12, 12, 12), spacing=8)
        lc.addWidget(self.search)
        lc.addWidget(self.list_w, 1)

        btn_row = QHBoxLayout()
        self.btn_new = QPushButton("新建")
        self.btn_new.clicked.connect(self._on_new)
        self.btn_import = QPushButton("导入主题包…")
        self.btn_import.clicked.connect(self._on_import)
        self.btn_export = QPushButton("导出…")
        self.btn_export.clicked.connect(self._on_export)
        for b in (self.btn_new, self.btn_import, self.btn_export):
            btn_row.addWidget(b)
        btn_row.addStretch(1)
        lc.addLayout(btn_row)
        row.addWidget(left_card, 3)

        # ---- 右：详情 ----
        right_card = card()
        rc = card_layout(right_card, margins=(18, 16, 18, 16), spacing=10)

        self.preview_big = ThemeThumbnail(width=280, height=170, radius=10)
        rc.addWidget(self.preview_big, 0, Qt.AlignHCenter)

        mode_row = QHBoxLayout()
        mode_row.addStretch(1)
        self.btn_light = QPushButton("浅色")
        self.btn_light.setCheckable(True)
        self.btn_light.setChecked(True)
        self.btn_dark = QPushButton("深色")
        self.btn_dark.setCheckable(True)
        self.btn_light.clicked.connect(lambda: self._set_mode("light"))
        self.btn_dark.clicked.connect(lambda: self._set_mode("dark"))
        mode_row.addWidget(self.btn_light)
        mode_row.addWidget(self.btn_dark)
        mode_row.addStretch(1)
        rc.addLayout(mode_row)

        self.name_label = QLabel("")
        self.name_label.setObjectName("SectionTitle")
        self.name_label.setWordWrap(True)
        rc.addWidget(self.name_label)

        self.meta_label = QLabel("")
        self.meta_label.setObjectName("Caption")
        self.meta_label.setWordWrap(True)
        rc.addWidget(self.meta_label)

        self.desc_label = body_text("")
        self.desc_label.setWordWrap(True)
        rc.addWidget(self.desc_label)

        self.swatches = ThemeSwatchRow()
        rc.addWidget(self.swatches)

        act = QHBoxLayout()
        self.btn_apply = QPushButton("应用")
        self.btn_apply.setObjectName("AccentButton")
        self.btn_apply.clicked.connect(self._on_apply_clicked)
        self.btn_rename = QPushButton("重命名")
        self.btn_rename.clicked.connect(self._on_rename)
        self.btn_delete = QPushButton("删除")
        self.btn_delete.setObjectName("DangerButton")
        self.btn_delete.clicked.connect(self._on_delete)
        for b in (self.btn_apply, self.btn_rename, self.btn_delete):
            act.addWidget(b)
        act.addStretch(1)
        rc.addLayout(act)
        rc.addStretch(1)

        row.addWidget(right_card, 4)
        root.addLayout(row, 1)

    # ------------------------------------------------------------ 列表
    def _all_entries(self):
        """库里的主题 + 内置预设，统一成一个列表（内置的不可删改）。

        内置预设也列出来，是因为用户可能想"导出一份内置主题作为
        改色的起点"——那比从零调 8 个颜色容易得多。
        """
        out = []
        try:
            presets = load_presets()
        except Exception:
            presets = {}
        for pid, p in presets.items():
            if not isinstance(p, dict):
                continue
            out.append({
                "id": "builtin:" + pid,
                "builtin": True,
                "preset": pid,
                "name": p.get("name") or pid,
                "description": p.get("description") or "",
                "author": "内置",
            })
        for t in self._lib.get("themes", []):
            item = dict(t)
            item["builtin"] = False
            out.append(item)
        return out

    def _reload_list(self):
        """按搜索词重建列表。"""
        keep = self._current_id()
        kw = (self.search.text() or "").strip().lower()
        self.list_w.blockSignals(True)
        self.list_w.clear()
        for e in self._all_entries():
            if kw:
                hay = ("%s %s %s" % (e.get("name", ""), e.get("author", ""),
                                     e.get("description", ""))).lower()
                if kw not in hay:
                    continue
            it = QListWidgetItem()
            it.setData(ROLE_ID, e["id"])
            bits = [e.get("name") or "未命名"]
            if e.get("builtin"):
                bits.append("（内置）")
            elif e.get("author"):
                bits.append("· " + str(e["author"]))
            it.setText("  ".join(bits))
            it.setToolTip(e.get("description") or "")
            self.list_w.addItem(it)
        self.list_w.blockSignals(False)

        # 尽量选回原来的
        if keep:
            for i in range(self.list_w.count()):
                if self.list_w.item(i).data(ROLE_ID) == keep:
                    self.list_w.setCurrentRow(i)
                    return
        if self.list_w.count():
            self.list_w.setCurrentRow(0)
        self._refresh_detail()

    def _current_id(self):
        it = self.list_w.currentItem()
        return it.data(ROLE_ID) if it is not None else None

    def _current_entry(self):
        tid = self._current_id()
        if tid is None:
            return None
        for e in self._all_entries():
            if e["id"] == tid:
                return e
        return None

    def _palette_of(self, entry, mode=None):
        """取某条目的色板（统一从这里出，内置和自定义走同一条路）。"""
        mode = mode or self._mode
        if entry is None:
            return {}
        if entry.get("builtin"):
            try:
                return resolve_palette(entry["preset"], mode)
            except Exception:
                return {}
        src = entry.get(mode) or entry.get("light") or entry.get("dark") or {}
        if not isinstance(src, dict):
            return {}
        # 用 preset 派生链补齐其余颜色，保证和真正应用时一致
        try:
            presets = load_presets()
            merged = dict(presets.get("classic", {}) or {})
            base = merged.get(mode) or {}
            full = dict(base)
            full.update({k: v for k, v in src.items() if k in CORE_KEYS})
            from core.theme_presets import _derive  # 内部派生函数

            return _derive(full, mode == "dark")
        except Exception:
            return dict(src)

    # ------------------------------------------------------------ 详情
    def _set_mode(self, mode):
        self._mode = mode
        self.btn_light.setChecked(mode == "light")
        self.btn_dark.setChecked(mode == "dark")
        self._refresh_detail()

    def _refresh_detail(self):
        e = self._current_entry()
        has = e is not None
        for b in (self.btn_apply, self.btn_export):
            b.setEnabled(has)
        # 内置主题不能改名/删除，但可以导出（当作改色起点）
        editable = bool(has and not e.get("builtin"))
        self.btn_rename.setEnabled(editable)
        self.btn_delete.setEnabled(editable)

        if not has:
            self.name_label.setText("未选择主题")
            self.meta_label.setText("")
            self.desc_label.setText("")
            self.preview_big.set_palette({})
            self.swatches.set_palette({})
            return

        pal = self._palette_of(e)
        self.preview_big.set_palette(pal)
        self.swatches.set_palette(pal)
        self.name_label.setText(str(e.get("name") or "未命名主题"))
        bits = []
        if e.get("builtin"):
            bits.append("内置主题")
        else:
            if e.get("author"):
                bits.append("作者：" + str(e["author"]))
            if e.get("version"):
                bits.append("版本：" + str(e["version"]))
        self.meta_label.setText("　".join(bits))
        desc = str(e.get("description") or "").strip()
        self.desc_label.setText(desc if desc else "（这套主题没有写介绍）")

    # ------------------------------------------------------------ 操作
    def _on_new(self):
        """新建：打开主题编辑器，从当前预设起步。"""
        try:
            from ui.theme_editor import ThemeEditorDialog
        except Exception:
            return
        dlg = ThemeEditorDialog(self._config, parent=self.window())
        if dlg.exec() != dlg.DialogCode.Accepted:
            return
        ok, msg, t = TL.add_theme(self._lib, dlg.result_data())
        if not ok:
            QMessageBox.warning(self, "新建主题", msg)
            return
        ok2, msg2 = TL.save_library(self._lib)
        if not ok2:
            QMessageBox.warning(self, "新建主题", msg2)
            return
        self._reload_list()
        self.library_changed.emit()
        self._select(t["id"])

    def _select(self, theme_id):
        for i in range(self.list_w.count()):
            if self.list_w.item(i).data(ROLE_ID) == theme_id:
                self.list_w.setCurrentRow(i)
                return

    def _on_import(self):
        """导入一个或多个主题包。

        ## 颜色不全的文件不直接拒绝，而是**打开编辑器让用户补**

        别人的包可能只写了一部分颜色，或者颜色值写错。直接拒绝等于
        "这文件没救了"，但用户其实只是少了一项。

        所以：解析出能用的部分 → 打开编辑器预填 → 缺的地方会**橙色
        高亮**，用户补完保存即可。这比"导入失败"有用得多。
        """
        paths, _ = QFileDialog.getOpenFileNames(
            self, "导入主题包", "",
            "主题包 (*.json);;所有文件 (*.*)")
        if not paths:
            return

        added, failed, needs_fix = [], [], []
        for path in paths:
            ok, data = TL.read_package_file(path)
            if not ok:
                failed.append("%s：%s" % (os.path.basename(path), data))
                continue
            ok2, msg, t = TL.import_package(data, self._lib)
            if ok2:
                added.append(t.get("name") or "未命名")
                continue
            # 失败：看看能不能当"待修补"处理
            if isinstance(data, dict) and self._can_repair(data):
                needs_fix.append((os.path.basename(path), data))
            else:
                failed.append("%s：%s" % (os.path.basename(path), msg))

        if added:
            ok3, msg3 = TL.save_library(self._lib)
            if not ok3:
                QMessageBox.warning(self, "导入主题", msg3)
                return
            self._reload_list()
            self.library_changed.emit()

        # 有"色不全"的包：逐个打开编辑器让用户补齐
        repaired = []
        for fname, data in needs_fix:
            if self._repair_package(fname, data):
                repaired.append(fname)

        if added or repaired:
            TL.save_library(self._lib)
            self._reload_list()
            self.library_changed.emit()

        lines = []
        if added:
            lines.append("已导入 %d 套：\n  %s" % (len(added), "、".join(added)))
        if repaired:
            lines.append("补齐后导入 %d 套：\n  %s"
                         % (len(repaired), "\n  ".join(repaired)))
        if failed:
            lines.append("有 %d 个文件没能导入：\n  %s"
                         % (len(failed), "\n  ".join(failed)))
        text = "\n\n".join(lines) or "没有可导入的文件"
        if failed and not (added or repaired):
            QMessageBox.warning(self, "导入主题", text)
        else:
            QMessageBox.information(self, "导入主题", text)

    def _can_repair(self, data):
        """判断一个不合法的包是否"打开编辑器就能补好"。

        只要求它有至少一份像样的色板；完全是垃圾文件就别折腾用户了。
        """
        for mode in ("light", "dark"):
            src = data.get(mode)
            if isinstance(src, dict) and len(src) >= 3:
                return True
        return False

    def _repair_package(self, fname, data):
        """打开编辑器预填这个包，让用户补齐缺失的颜色。

        :return: 是否成功导入
        """
        try:
            from ui.theme_editor import ThemeEditorDialog
        except Exception:
            return False

        box = QMessageBox(self)
        box.setWindowTitle("导入主题")
        box.setIcon(QMessageBox.Information)
        box.setText("「%s」的颜色不完整" % fname)
        box.setInformativeText(
            "缺的地方会用**橙色高亮**标出来，补完点确定即可导入。\n\n"
            "要现在补齐吗？")
        yes = box.addButton("补齐", QMessageBox.AcceptRole)
        box.addButton("跳过", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is not yes:
            return False

        dlg = ThemeEditorDialog(self._config, parent=self.window())
        try:
            dlg.load_package(data)
        except Exception:
            pass
        # 编辑器自己会校验并高亮；这里只在它通过后收下
        if dlg.exec() != dlg.DialogCode.Accepted:
            return False
        ok, msg, _t = TL.add_theme(self._lib, dlg.result_data())
        if not ok:
            QMessageBox.warning(self, "导入主题", msg)
            return False
        return True

    def _on_export(self):
        """导出选中主题（支持多选时逐个导出到同一目录）。"""
        e = self._current_entry()
        if e is None:
            return
        ok, pkg = TL.export_package(e["id"], self._lib) \
            if not e.get("builtin") else (False, None)
        if not ok:
            # 内置主题：直接从色板现拼一个包，方便当作改色起点
            pkg = self._package_from_entry(e)
            if pkg is None:
                QMessageBox.warning(self, "导出主题", "这套主题没有可导出的颜色")
                return

        default = "%s.json" % _safe_filename(pkg.get("name", "theme"))
        path, _ = QFileDialog.getSaveFileName(
            self, "导出主题包", default, "主题包 (*.json);;所有文件 (*.*)")
        if not path:
            return
        if not path.lower().endswith(".json"):
            path += ".json"
        ok2, msg = TL.write_package_file(path, pkg)
        if ok2:
            QMessageBox.information(
                self, "导出主题",
                "已导出到：\n%s\n\n把这个文件发给别人，"
                "对方在「主题市场 → 导入主题包」就能用。" % path)
        else:
            QMessageBox.warning(self, "导出主题", msg)

    def _package_from_entry(self, entry):
        """把任意条目（含内置）拼成可分享的主题包。"""
        try:
            pkg = {"format": "kaomoji-theme",
                   "format_version": TL.PACKAGE_VERSION,
                   "name": str(entry.get("name") or "主题")}
            if entry.get("description"):
                pkg["description"] = str(entry["description"])
            if entry.get("author") and not entry.get("builtin"):
                pkg["author"] = str(entry["author"])
            for mode in ("light", "dark"):
                pal = self._palette_of(entry, mode)
                colors = {k: pal[k] for k in TL.REQUIRED_KEYS if k in pal}
                if len(colors) == len(TL.REQUIRED_KEYS):
                    pkg[mode] = colors
            if "light" not in pkg and "dark" not in pkg:
                return None
            return pkg
        except Exception:
            return None

    def _on_apply_clicked(self):
        """应用选中主题。"""
        e = self._current_entry()
        if e is None:
            return
        preset = e.get("preset") if e.get("builtin") else None
        if not preset:
            # 自定义主题要先让它成为"当前 custom 色板"，再切 preset
            ok, msg, _t = TL.add_theme(self._lib, e)
            if ok:
                TL.save_library(self._lib)
            preset = "custom"
        if self._on_apply is not None:
            try:
                self._on_apply(preset)
                return
            except Exception:
                pass
        # 退化：只改内存配置（宿主会自己落盘）
        try:
            self._config["theme_preset"] = preset
        except Exception:
            pass
        self.apply_requested.emit(preset)

    def _on_rename(self):
        e = self._current_entry()
        if e is None or e.get("builtin"):
            return
        name, ok = QInputDialog.getText(
            self, "重命名主题", "新名称：", QLineEdit.Normal,
            str(e.get("name") or ""))
        if not ok:
            return
        if TL.rename_theme(self._lib, e["id"], name):
            TL.save_library(self._lib)
            self._reload_list()
            self.library_changed.emit()

    def _on_delete(self):
        e = self._current_entry()
        if e is None or e.get("builtin"):
            return
        box = QMessageBox(self)
        box.setWindowTitle("删除主题")
        box.setIcon(QMessageBox.Warning)
        box.setText("要删除「%s」吗？" % (e.get("name") or "未命名"))
        box.setInformativeText(
            "只从本机移除，不影响已分享出去的文件。\n"
            "如果它正在被使用，界面会回落到默认主题。")
        yes = box.addButton("删除", QMessageBox.AcceptRole)
        box.addButton("取消", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is not yes:
            return
        if TL.remove_theme(self._lib, e["id"]):
            TL.save_library(self._lib)
            self._reload_list()
            self.library_changed.emit()


def _safe_filename(name):
    """把主题名变成安全的文件名。"""
    bad = '<>:"/\\|?*\n\r\t'
    s = "".join("_" if c in bad else c for c in str(name or "theme")).strip()
    return (s or "theme")[:60]


class ThemeMarketPage(QWidget):
    """主题市场页（嵌进主窗口的版本，复用同一个对话框内容）。"""

    def __init__(self, config=None, theme=None, on_apply=None, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self._inner = ThemeMarketDialog(config, theme, on_apply)
        lay.addWidget(self._inner)
        # 转发信号
        self.apply_requested = self._inner.apply_requested
        self.library_changed = self._inner.library_changed

    def refresh(self):
        self._inner._reload_list()
