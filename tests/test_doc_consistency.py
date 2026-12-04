"""文档数字守卫：**确保文档里写的规模和代码真实规模一致**。

## 为什么需要这个测试

本项目的文档里长期挂着过时的数字：

    README            「约 4500 参数」        → 实际 9256
    README            「单次判定 1ms」        → 实测 2.4ms
    README            「530 个用例」          → 实际 698
    README            「出厂模型学过 5191 句」 → 实际 6096
    PROJECT_ARCH      「app_runtime 649 行」  → 实际 2446
    PROJECT_ARCH      「unified_window 559 行」→ 实际 1491

这些不是笔误，是**每一轮功能都在改代码、但没人回头改文档**的必然结果。
人不会主动去数行数，所以让机器数。

## 这里校验什么

只校验**能被程序算出来**的事实（文件数、行数、参数量、用例数、
训练样本数）。不校验叙述性内容——那种只能靠 code review。

⚠ 用例数是**扫描出来的**，不是跑出来的。跑一遍要 2.5 分钟，
而且不同机器上跳过数不同（Windows-only 的用例在别的平台会 skip），
所以这里只数 `def test_` 的个数。
"""
import io
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def _read(rel):
    with io.open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _count_lines(rel):
    with io.open(os.path.join(ROOT, rel), encoding="utf-8",
                 errors="replace") as f:
        return sum(1 for _ in f)


def _walk_py(root):
    """返回 (文件数, 总行数)。"""
    count = 0
    lines = 0
    for dirpath, dirnames, filenames in os.walk(os.path.join(ROOT, root)):
        if "__pycache__" in dirpath:
            continue
        for fn in filenames:
            if not fn.endswith(".py"):
                continue
            count += 1
            with io.open(os.path.join(dirpath, fn), encoding="utf-8",
                         errors="replace") as f:
                lines += sum(1 for _ in f)
    return count, lines


def _model_params():
    with io.open(os.path.join(ROOT, "data", "emotion_model.json"),
                 encoding="utf-8") as f:
        m = json.load(f)
    total = 0
    for key in ("w1", "b1", "w2", "b2"):
        v = m[key]
        total += sum(len(row) for row in v) if isinstance(v[0], list) else len(v)
    return total, int(m.get("trained") or 0)


def _count_tests():
    """数 `def test_` 的个数（不跑测试）。

    ⚠ 这是**函数个数**，不是 pytest 收集数。参数化会展开：
    一个 `@pytest.mark.parametrize` 带 8 组参数 = 8 个用例。
    当前约 611 个函数 → 701 个收集用例（展开比约 1.15）。
    """
    n = 0
    tests_dir = os.path.join(ROOT, "tests")
    for fn in os.listdir(tests_dir):
        if not (fn.startswith("test_") and fn.endswith(".py")):
            continue
        with io.open(os.path.join(tests_dir, fn), encoding="utf-8") as f:
            n += len(re.findall(r"^\s*def test_", f.read(), re.M))
    return n


#: 参数化展开比。多个 `<N> 个用例` 的写法要能容忍这个差距。
_PARAM_EXPANSION = 1.15


# ---------------------------------------------------------------- 用例
def test_readme_model_params_match_code():
    """README 写的模型参数量必须和权重文件一致（允许"约 N"的百位取整）。"""
    params, _ = _model_params()
    text = _read("README.md")
    found = re.findall(r"约\s*(\d+)\s*参数", text)
    assert found, "README 里找不到参数量描述"
    for raw in found:
        claimed = int(raw)
        assert abs(claimed - params) <= 150, (
            "README 写的是约 %d 参数，实际模型是 %d 参数。\n"
            "改了模型结构（HIDDEN / 特征维度）后记得同步 README。"
            % (claimed, params))


def test_readme_training_samples_match_code():
    """README 里的"学过 N 句"必须等于模型的 trained_samples。"""
    _, trained = _model_params()
    text = _read("README.md")
    found = re.findall(r"学过\s*(\d+)\s*句", text)
    assert found, "README 里找不到训练句数"
    for raw in found:
        assert int(raw) == trained, (
            "README 写的是 %s 句，模型实际训练了 %d 句。" % (raw, trained))


def test_test_count_documented_matches_actual():
    """README / 架构文档写的用例数必须和 tests/ 里的实际规模一致。

    ## 两个口径都要容忍

    文档里写的通常是**用户跑 `pytest -q` 时看到的总数**（含参数化展开），
    而这里只能静态数 `def test_`。两者差一个展开比（约 1.15）。

    所以判据是：文档数字要落在
    `[函数数 × 0.95, 函数数 × 1.35]` 这个区间里。
    这个区间足以抓出「写 530、实际 700」这种量级错误，
    又不会因为多加几个参数化用例就误报。
    """
    actual = _count_tests()
    low = actual * 0.95
    high = actual * _PARAM_EXPANSION * 1.2
    for doc in ("README.md", "docs/ARCHITECTURE.md", "PROJECT_ARCHITECTURE.md"):
        text = _read(doc)
        found = re.findall(r"(\d+)\s*个用例", text)
        assert found, "%s 里找不到用例数" % doc
        for raw in found:
            claimed = int(raw)
            assert low <= claimed <= high, (
                "%s 写的是 %s 个用例，实际有 %d 个 def test_"
                "（参数化展开后约 %d 个收集用例）。\n"
                "合理区间是 %d ~ %d。\n"
                "加了测试就顺手把文档里的数字改掉——"
                "否则下一个人会以为覆盖范围是旧的那份。"
                % (doc, raw, actual, int(actual * _PARAM_EXPANSION),
                   int(low), int(high)))


def test_doc_line_counts_match_actual():
    """架构文档里标注的关键文件行数必须和实际一致。

    这些数字曾经长期过时（app_runtime 写 649 行实际 2446 行）。
    允许 ±15% 误差——注释增删会小幅变动，但数量级必须对。
    """
    pairs = [
        ("app_runtime.py", "app_runtime.py"),
        ("ui/unified_window.py", "ui/unified_window.py"),
        ("ui/picker_window.py", "ui/picker_window.py"),
        ("ui/win11_theme.py", "ui/win11_theme.py"),
        ("core/plugins.py", "core/plugins.py"),
        ("main.py", "main.py"),
    ]
    text = _read("PROJECT_ARCHITECTURE.md")
    for rel, _ in pairs:
        actual = _count_lines(rel)
        # 在文档里找 "<文件名> ... （NNN 行）" 形式的标注
        base = os.path.basename(rel)
        found = re.findall(
            re.escape(base) + r"[^\n]*?（(\d+) 行）", text)
        if not found:
            continue          # 该文件在文档里没标注行数，不强制
        for raw in found:
            claimed = int(raw)
            assert abs(claimed - actual) <= max(50, actual * 0.15), (
                "文档里 %s 标的是 %d 行，实际 %d 行。\n"
                "行数硬编码在文档里必然过时——改完代码顺手更新，"
                "或者干脆写成「见源码」不写数字。" % (rel, claimed, actual))


def test_no_stale_numbers_in_docs():
    """几个已经确认错误的数字不该再以"事实陈述"的形式出现。"""
    stale = [
        ("README.md", "约 4500 参数"),
        ("README.md", "约 9000 参数"),
        ("README.md", "单次判定 1ms"),
        ("README.md", "5191 句"),
        ("PROJECT_ARCHITECTURE.md", "649 行"),
        ("PROJECT_ARCHITECTURE.md", "559 行"),
    ]
    problems = []
    for doc, needle in stale:
        text = _read(doc)
        idx = text.find(needle)
        if idx < 0:
            continue
        # 允许出现在"已更正"说明里
        para_start = text.rfind("\n\n", 0, idx)
        para = text[para_start:idx + len(needle) + 300]
        if any(mk in para for mk in ("早期版本", "曾经", "已按实测更正",
                                     "已经落后", "写的是")):
            continue
        problems.append("%s 里仍把 %r 当作事实陈述" % (doc, needle))
    assert not problems, "\n".join(problems)


def test_docs_do_not_claim_core_is_qt_free():
    """架构文档不能再说「core 只少量碰 Qt」——实测 20+ 文件 import PySide6。

    这条守卫是给未来的自己看的：那句话是理想，不是现状。
    如果有人真的把 Qt 从 core 里清干净了，那就把这条测试删掉并更新文档，
    而不是偷偷把文档改回去。
    """
    text = _read("docs/ARCHITECTURE.md")
    if "只少量碰 Qt" in text:
        assert "并非" in text or "不成立" in text, (
            "docs/ARCHITECTURE.md 里出现了「core 只少量碰 Qt」这个说法，"
            "但没有标注它不成立。请在旁边写明真实情况。")
