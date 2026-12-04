"""「背景图存在但不会显示」的提示：确保用户不会被静默地搞懵。

## 这个文件守护的是什么

背景图是**独立文件**（`%APPDATA%/KaomojiAssistant/background.png`），
而「启用背景材质」是配置里的一个布尔值。两者没有联动：

    图在磁盘上    → 但 material_enabled=False
    MaterialComposer.enabled() → 第一道闸就 return False
    界面           → 纯色面板，图完全消失
    用户           → "我的背景图不见了"

实际发生过一次：配置重置把 `material_enabled` 打回 false，
背景图文件明明还在（实测 1032 KB），界面却像被清空，
而且**没有任何提示**。

这里钉三条不变量：

    A. 有图 + 开关关  → 必须给提示
    B. 有图 + 开关开  → 不给提示
    C. 没图 + 开关关  → 不给提示（本来就没图，说"图不生效"是误导）

外加一条时序不变量：
    D. 用户当场点掉开关，提示必须**当帧**出现，不能等下次刷新
"""
import pytest


@pytest.fixture
def make_page(qapp, tmp_path, monkeypatch):
    """造一个外观页，并把「背景图是否存在」变成可控的开关。"""
    import ui.window_material as wm

    state = {"has_image": True, "path": str(tmp_path / "background.png")}

    def _fake_background_path(slot=wm.SLOT_MAIN):
        return state["path"] if state["has_image"] else None

    monkeypatch.setattr(wm, "background_path", _fake_background_path)

    from core.config_store import DEFAULT_CONFIG
    from core.theme_profile import set_profile
    from ui.appearance import AppearanceController
    from ui.pages.appearance_page import AppearancePage
    from ui.theme_manager import build_theme

    def _make(enabled=True, material_type="blur"):
        cfg = dict(DEFAULT_CONFIG)
        cfg["theme_profile"] = None
        cfg["surface_overrides"] = None
        set_profile(cfg, {
            "material_enabled": bool(enabled),
            "material_type": material_type,
        })
        page = AppearancePage(AppearanceController(cfg), build_theme(cfg))
        page._refresh_image_label()
        return page

    _make.state = state
    return _make


def _shown(page):
    """提示行**逻辑上**是否显示。

    ⚠ 不能用 `isVisible()`：父窗口没 show 时它恒为 False，离屏测试永远是"没显示"。
    """
    return bool(getattr(page._material_hint, "_hint_shown", False))


def test_hint_shown_when_image_exists_but_material_off(make_page):
    """不变量 A：有图 + 开关关 → 必须提示，且指出文件还在、怎么恢复。"""
    page = make_page(enabled=False, material_type="none")
    assert _shown(page), "背景图存在但材质关闭时必须提示，否则用户以为图丢了"
    text = page._material_hint.text()
    assert "背景图" in text
    assert "关闭" in text
    assert "还在" in text, "要说明文件没丢，否则用户会去重新找图"
    assert "启用背景材质" in text, "要指出该开哪个开关"


def test_no_hint_when_material_on(make_page):
    """不变量 B：有图 + 开关开 → 一切正常，不该打扰。"""
    page = make_page(enabled=True, material_type="blur")
    assert not _shown(page), "材质正常开着时不该显示提示"
    assert page._material_hint.text() == ""


def test_no_hint_when_no_image(make_page):
    """不变量 C：没设过图 → 不该提「图不生效」（本来就没有图）。"""
    make_page.state["has_image"] = False
    page = make_page(enabled=False, material_type="none")
    assert not _shown(page)


def test_hint_appears_immediately_on_toggle(make_page):
    """不变量 D：用户当场点掉开关，提示要**当帧**出现。

    ## 为什么这条最重要

    `_push()` 写的是配置的**副本**，真正的落盘由宿主异步完成。
    如果提示只读 `ctrl.config()`，那么点掉开关的这一刻读到的是旧值，
    提示要等下一次整页刷新才出现——用户看到的是"图没了，界面一直不说话"，
    于是又来问一遍。

    所以 `_image_inactive_reason()` 优先读**控件当前状态**。
    这条测试就是钉住那个行为，防止有人"顺手优化"成只读配置。

    ⚠ 必须走 `setChecked()`（真实点击路径），不能直接调槽函数：
    槽是在状态更新过程中被调用的，直接调会拿到旧状态。
    """
    page = make_page(enabled=True, material_type="blur")
    assert not _shown(page)

    page.material_check.setChecked(False)
    assert _shown(page), (
        "点掉开关后提示必须立刻出现。\n"
        "如果你改成了只读 ctrl.config()，这里会失败——"
        "因为 _push() 写的是副本，宿主异步落盘后才看得到新值。")
    assert "关闭" in page._material_hint.text()

    page.material_check.setChecked(True)
    assert not _shown(page), "开关重新打开后提示应消失"


def test_hint_text_mentions_real_path(make_page):
    """提示里要带上真实文件路径——用户能据此确认"文件确实还在"。"""
    make_page.state["path"] = r"C:\Users\x\AppData\Roaming\KaomojiAssistant\background.png"
    page = make_page(enabled=False, material_type="none")
    assert "background.png" in page._material_hint.text()
