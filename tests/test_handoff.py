"""新旧程序交接协议 + 更新器自替换。

## 这两个能力解决什么

### 交接（handoff）

更新是**两个进程接力**：老程序准备 → 批处理替换 → 新程序接管。
中间有几个"半完成"状态。原来只有一个 `update_pending.txt`，
能回答"上次更新成没成"，但回答不了：

    从哪个版本到哪个版本？
    数据格式变了吗？新程序该不该跑迁移？
    现在卡在哪个阶段？

`handoff.json` 补上这些信息。它放在 **%TEMP%**（不在数据目录），
因为它必须独立于数据存在——"还原数据"不该把交接状态一起回滚。

### 自替换（packaged installer）

替换逻辑原来由老程序现场生成，等于冻结在用户当前版本里。
想改安装目录结构、想换解压方式，都要等用户先升到某个中间版本。

现在新包可以带一份 `_installer.bat`。老程序优先用它，
找不到才退回内置脚本——所以老包仍能升级。
"""
import os

import pytest

from core import handoff


@pytest.fixture
def hdir(tmp_path, monkeypatch):
    """把交接文件目录指到临时位置（不碰真实 %TEMP%）。"""
    d = tmp_path / "update_dir"
    d.mkdir()
    monkeypatch.setattr(handoff, "handoff_dir", lambda: str(d))
    return str(d)


# ---------------------------------------------------------------- 基本读写
def test_write_and_read(hdir):
    ok = handoff.write(from_version="1.0", to_version="2.0",
                       from_schema=1, to_schema=2, needs_migration=True)
    assert ok
    data = handoff.read()
    assert data["from_version"] == "1.0"
    assert data["to_version"] == "2.0"
    assert data["phase"] == handoff.PHASE_PREPARED
    assert data["needs_migration"] is True
    assert data["attempt"] == 1


def test_read_missing_returns_empty(hdir):
    assert handoff.read() == {}


def test_read_corrupt_returns_empty(hdir):
    with open(os.path.join(hdir, "handoff.json"), "w", encoding="utf-8") as f:
        f.write("{ not json")
    assert handoff.read() == {}


def test_update_phase_keeps_other_fields(hdir):
    handoff.write(from_version="1.0", to_version="2.0", needs_migration=True)
    handoff.update_phase(handoff.PHASE_REPLACING)
    data = handoff.read()
    assert data["phase"] == handoff.PHASE_REPLACING
    assert data["from_version"] == "1.0"      # 其它字段没丢
    assert data["needs_migration"] is True


def test_clear_removes_file(hdir):
    handoff.write(from_version="1.0", to_version="2.0")
    assert handoff.clear()
    assert handoff.read() == {}


# ---------------------------------------------------------------- 认领
def test_adopt_when_new_program_arrives(hdir):
    """新程序（版本匹配）来认领：应判定为"我是被更新拉起来的"。"""
    handoff.write(from_version="1.0", to_version="2.0", needs_migration=True)
    handoff.update_phase(handoff.PHASE_LAUNCHED)

    r = handoff.adopt(current_version="2.0", current_schema=2)
    assert r["is_adoption"] is True
    assert r["needs_migration"] is True
    assert r["from_version"] == "1.0"


def test_adopt_refuses_wrong_version(hdir):
    """用户点了旧版快捷方式 → 不能认领（否则按新规则读旧数据）。

    交接里写着"目标是 2.0"，当前跑的是 1.0。这时认领会让 1.0
    以为自己是更新后的版本，拿可能已被替换一半的数据去读。
    """
    handoff.write(from_version="1.0", to_version="2.0", needs_migration=True)
    handoff.update_phase(handoff.PHASE_LAUNCHED)

    r = handoff.adopt(current_version="1.0", current_schema=1)
    assert r["is_adoption"] is False
    assert "不是这次更新的目标版本" in r["note"]


def test_adopt_no_handoff(hdir):
    r = handoff.adopt(current_version="2.0")
    assert r["is_adoption"] is False
    assert "没有进行中" in r["note"]


def test_adopt_already_adopted(hdir):
    """已经认领过的不能重复认领（否则每次启动都以为在更新）。"""
    handoff.write(from_version="1.0", to_version="2.0")
    handoff.update_phase(handoff.PHASE_ADOPTED)
    r = handoff.adopt(current_version="2.0")
    assert r["is_adoption"] is False
    assert "已经完成" in r["note"]


def test_adopt_infers_migration_from_schema(hdir):
    """交接里没写 needs_migration 时，按 schema 差异推断（兼容老版本写的交接）。"""
    handoff.write(from_version="1.0", to_version="2.0",
                  from_schema=1, to_schema=2)
    handoff.update_phase(handoff.PHASE_LAUNCHED)
    r = handoff.adopt(current_version="2.0", current_schema=2)
    assert r["needs_migration"] is True


# ---------------------------------------------------------------- 过期
def test_stale_detection(hdir):
    handoff.write(from_version="1.0", to_version="2.0",
                  started_at=0)   # 远古时间
    assert handoff.is_stale() is True


def test_not_stale_when_adopted(hdir):
    """已完成的交接永远不算过期（否则每次启动都报"更新中断"）。"""
    import time

    handoff.write(from_version="1.0", to_version="2.0", started_at=0)
    handoff.update_phase(handoff.PHASE_ADOPTED)
    assert handoff.is_stale() is False
    assert time.time() > 0


def test_fresh_handoff_is_not_stale(hdir):
    handoff.write(from_version="1.0", to_version="2.0")
    assert handoff.is_stale() is False


# ---------------------------------------------------------------- 描述
def test_describe_states(hdir):
    assert "没有" in handoff.describe()
    handoff.write(from_version="1.0", to_version="2.0")
    assert "正在更新" in handoff.describe()
    handoff.update_phase(handoff.PHASE_ADOPTED)
    assert "已从" in handoff.describe()
    handoff.update_phase(handoff.PHASE_FAILED, reason="磁盘满")
    assert "磁盘满" in handoff.describe()


# ---------------------------------------------------------------- 包内安装器
def test_find_packaged_installer(tmp_path):
    from core import updater_install as UI

    assert UI.find_packaged_installer(str(tmp_path)) is None
    assert UI.find_packaged_installer("") is None
    assert UI.find_packaged_installer(str(tmp_path / "nope")) is None

    (tmp_path / UI.PACKAGED_INSTALLER).write_text("@echo off",
                                                  encoding="utf-8")
    got = UI.find_packaged_installer(str(tmp_path))
    assert got and os.path.basename(got) == UI.PACKAGED_INSTALLER


def test_packaged_installer_template_exists():
    """安装器模板必须在仓库里，否则打包出来没有它。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    p = os.path.join(root, "installer", "_installer.bat")
    assert os.path.isfile(p), "缺少 installer/_installer.bat"
    with open(p, "r", encoding="utf-8") as f:
        text = f.read()
    # 必须读调用方注入的环境变量（而不是自己猜路径）
    for var in ("KAOMOJI_INSTALL_DIR", "KAOMOJI_STAGING_DIR",
                "KAOMOJI_EXE_NAME"):
        assert var in text, "安装器没有使用 %s" % var
    # 必须有回滚
    assert "rollback" in text.lower()
