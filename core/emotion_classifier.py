"""情绪判定统一入口：神经网络优先，关键词兜底。

## 为什么要两层

单靠关键词做不到"整体理解"：

    今天一点都不开心   →  关键词看到"开心"，判成开心（人知道是不开心）
    我不开心           →  同上
    虽然很累但是很开心  →  关键词命中两个，靠位置蒙到一个

单靠网络也不行：

  * 冷启动时模型还没训练好（或模型文件丢失）；
  * 网络可能对某个很明确的词过度自信地判错。

所以做成**分层**：

    1. 网络给出结果且置信度够（≥0.45）→ 用网络
    2. 否则回退关键词匹配
    3. 关键词也没有 → 不触发

实测网络在否定/转折场景 7/7 正确，关键词 1/7；而纯关键词在某些
直白表达上更稳。两层互补比任何单层都好。

## 持续适应（在线学习）

用户每选一次颜文字，就等于给了一次「当前情绪判断是对的」的反馈。
`learn_from_choice()` 用这一次样本对网络做一次 SGD 更新——
网络会逐渐贴合**这个用户**的说话方式。

这不需要 GPU、不需要重新训练、不联网：一次 `train_one` 约 0.3ms，
在用户选字的瞬间就完成了。
"""
import os
import threading
from functools import lru_cache

from core import emotion_net as en
from core.emotion import detect_last as keyword_detect

#: 置信度阈值：低于此值认为网络"没把握"，交给关键词兜底
#:
#: 会被配置项 `emotion_sensitivity`（0~100）调整：
#: 灵敏度低 → 阈值高 → 更保守；灵敏度高 → 阈值低 → 更容易触发。
CONFIDENCE_THRESHOLD = 0.45

#: 灵敏度换算区间：灵敏度 0 时阈值 0.65（保守），100 时 0.25（灵敏）
_THRESHOLD_MAX = 0.65
_THRESHOLD_MIN = 0.25


def threshold_for_sensitivity(sensitivity):
    """把 0~100 的灵敏度换算成置信度阈值。

    线性插值：灵敏度 0 → 0.65，50 → 0.45，100 → 0.25。

    为什么要暴露这个：不同人对"打扰"的容忍度差别很大。有人希望
    多推荐几次（宁可错杀），有人只想要极准的那几次。给滑块比替用户决定好。
    """
    try:
        s = float(sensitivity)
    except (TypeError, ValueError):
        s = 50.0
    s = max(0.0, min(100.0, s))
    return _THRESHOLD_MAX - (_THRESHOLD_MAX - _THRESHOLD_MIN) * (s / 100.0)


#: 在线学习的步长。太小几乎学不动，太大一个样本就能把权重带偏。
LEARN_RATE = 0.03

#: 含"不/没"但**不表示否定**的固定搭配。
#:
#: 「今天天气不错」里的"不"是肯定；「不好意思」「差不多」同理。
#: 用它们做否定判定会把普通闲聊误判成否定句，进而让网络乱判。
_FALSE_NEGATIONS = (
    "不错", "不好意思", "差不多", "不少", "不久", "不断", "不仅", "不但",
    "不得不", "不管", "不论", "无论", "说不定", "了不起", "巴不得",
    "没过多久", "没准", "开玩笑", "没关系",
)

#: 转折词：出现时后半句通常主导整体情绪。
#:
#: 与 `emotion_net._TURN_CUT_WORDS` 是同一组词，但语义不同：
#: 那边用于**切分特征**，这里用于**选择信谁**。
_TURN_WORDS = ("但是", "不过", "然而", "可是", "结果", "然后",
               "归", "但", "却")

#: 「假转折」：含"但/不过"字样，但**不是在转折**。
#:
#:   不但快而且稳    → "不但…而且"是递进，不是转折
#:   不过如此        → 整体是感叹，没有前后对比
#:
#: 实测「不但快而且稳」被当成转折句后判成生气（误报）。
_FALSE_TURNS = ("不但", "不仅", "不过如此", "不过分", "不过瘾")

#: 用于识别"否认情绪"的否定词
_DENY_NEGATIONS = ("没有", "没", "不", "才不", "并不")

#: 跟在否定词后面、表示"在否认这个情绪"的词
_EMOTION_WORDS_FOR_DENY = (
    "生气", "难过", "伤心", "开心", "高兴", "喜欢", "失望", "委屈",
    "累", "困", "紧张", "害怕", "担心", "着急", "介意",
)

#: 「不 + X」本身就是一个**情绪词**的组合，不能当成否认。
#:
#: 「我不开心」= 在表达伤心（要弹）；
#: 「我没生气」= 在否认生气（不弹）。
#: 两者前半截长得一样，区别在于"不开心"已经是个固定的负面表达。
_NEGATED_IS_AN_EMOTION = (
    "不开心", "不高兴", "不舒服", "不痛快", "不爽", "不满意",
)

#: 「都…不…」这类**程度补语**，里面的"不"不是否定。
#:
#: 「整个人都不太好了」= 状态很差（伤心）；
#: 「眼睛都睁不开了」= 非常困（疲惫）。
#: 当成否定句处理会让网络走错分支——实测分别被判成思考 0.98 / 0.66。
_DEGREE_BU_STRUCTURES = (
    "都不太", "都睁不开", "都站不住", "都说不出", "都不想动",
    "都睡不着", "都吃不下了", "都笑不出来", "都快不行了",
)

#: 削弱语气词：只是弱化说法，不构成否定分支。
#:
#: 「不太确定」「不太清楚」——用户在表达不确定，不是在否定某个情绪。
_SOFTENING_NEGATIONS = (
    "不太确定", "不太清楚", "不太懂", "不太好说", "不太方便",
    "好像不", "感觉不",
)

#: 否定字。用于判断"命中的关键词本身是否含否定字"。
#:
#: 含否定字但整体是情绪词的例子：
#:     不可能吧   → 惊讶
#:     累得不行   → 疲惫
#:     笑不活了   → 开心
NEGATION_WORD_CHARS = ("不", "没", "别", "无", "非", "未")

#: **事务性沟通**标记词：出现即说明这句在办事，不是表达情绪。
#:
#: 「你那边方便吗」「这个我不太确定」——网络对这些会给出中等置信的
#: 误判（实测 伤心 0.49 / 思考 0.87）。这类句子在聊天里占比很高，
#: 值得单独拦截。
_ROUTINE_MARKERS = (
    "方便吗", "方便的话", "不太确定", "不确定", "确认一下", "看一下",
    "问一下", "麻烦", "收到", "稍等", "等我", "回头", "晚点",
    "有没有空", "什么时候", "在哪", "几个", "怎么弄", "能不能",
)

#: 「否定 + 动作/结果」的组合：否定词修饰的是**动作**，不是情绪。
#:
#: 「为什么我的代码跑不起来」——用户在问原因（思考），不是在否定情绪。
#: 以前这类句子会走否定分支，被网络判成 NONE 而漏掉。
_ACTION_NEGATIONS = (
    "跑不起来", "不起来", "用不了", "打不开", "连不上", "装不上",
    "找不到", "看不到", "听不到", "弄不好", "搞不定", "对不上",
    "行不通", "来不及", "记不住", "抽不开", "走不开", "睡不好",
    "吃不下", "放不下", "管不了", "做不完", "写不出",
    # 泛化测试补：理解类 / 完成度类 / 熟悉度类
    "没弄明白", "没搞懂", "没想通", "没看明白", "没理解",
    "没做好", "没弄好", "没写完", "没改完", "没做完",
    "不熟悉", "不熟练", "不会用", "没学过", "不了解",
)


def model_path():
    """模型文件路径（跟随运行时路径规则：源码态/打包态各自定位）。"""
    try:
        from core import runtime
        return runtime.resource_path("data", "emotion_model.json")
    except Exception:
        return os.path.join("data", "emotion_model.json")


def user_model_path():
    """用户侧增量训练的模型（优先于随包模型）。

    随包模型是只读资源，打包后位于 `_internal/`；用户学习出来的权重
    必须写到可写目录，否则装在 Program Files 下会写失败。
    """
    try:
        from core import runtime
        return os.path.join(runtime.app_data_dir(), "emotion_model_user.json")
    except Exception:
        return "emotion_model_user.json"


class _Hit:
    """规则结论。

    ## 为什么不能直接用元组或 None

    规则表需要区分**三种**状态：

        返回 None        → 这条规则不管，交给下一条
        返回 _Hit(None)  → "我管，结论是**不弹**"，终止判定
        返回 _Hit(emo)   → "我管，结论是 emo"，终止判定

    旧实现把三元组直接当返回值，于是 `("不弹", "", 0)` 和
    "交给下一条" 在类型上无法区分——`_rule_action_negation` 想让
    关键词为空时**明确不弹**，却只能返回 `kw_hit`（恰好是 None），
    结果被当成"继续走"，一路掉进否定分支交给网络，
    判出 `思考 0.87`。

    这个 bug 只有"动作否定 + 关键词无词"的组合才会触发
    （「这个我不熟悉」），而当时那条规则在直线 if-else 里是
    `return kw_hit` 直接返回函数——**重构成规则表时才暴露出来**。
    用显式类型把"无结论"和"结论是不弹"分开，这类错误就不会再出现。
    """

    __slots__ = ("emotion", "keyword", "pos")

    def __init__(self, emotion, keyword="", pos=0):
        self.emotion = emotion
        self.keyword = keyword
        self.pos = pos

    def as_tuple(self):
        """转成与 `emotion.detect_last` 同形的三元组。"""
        return (self.emotion, self.keyword, self.pos)

    def __repr__(self):
        return "_Hit(%r, %r, %r)" % (self.emotion, self.keyword, self.pos)


#: 规则表里表示"明确不弹"的单例
_NO_HIT = _Hit(None)


def _hit(emotion, kw="", pos=0):
    """把一个情绪结论包成 `_Hit`。"""
    return _Hit(emotion, kw, pos)


class _DetectContext:
    """一次判定所需的全部输入，供规则表共享。

    做成对象而不是一堆局部变量，是为了让规则能被**单独取出来测**：

        ctx = clf._context("今天一点都不开心")
        assert _rule_negation(ctx) == ("伤心", "", 0)

    否则规则只能内联在 `detect()` 体内，想验证某一条就得构造整句。
    """

    __slots__ = ("clf", "text", "kw_hit", "net_emo", "net_conf")

    def __init__(self, clf, text, kw_hit, net_emo, net_conf):
        self.clf = clf
        self.text = text
        self.kw_hit = kw_hit
        self.net_emo = net_emo
        self.net_conf = net_conf


class EmotionClassifier:
    """两层判定 + 在线学习。线程安全（采样线程与主线程都会用到）。"""

    def __init__(self, load_model=True):
        self._lock = threading.RLock()
        self.net = None
        self._dirty = 0
        self.last_source = ""      # 最近一次判定来自 "net" / "keyword" / ""
        self.last_conf = 0.0
        #: 触发阈值（由 `emotion_sensitivity` 配置调整，见 threshold_for_sensitivity）
        self.threshold = CONFIDENCE_THRESHOLD
        #: 是否启用个性化学习（配置项 emotion_learning）
        self.learning_enabled = True
        #: 是否使用 AI（神经网络）。
        #:
        #: 关掉后**完全走纯算法**（关键词匹配）：不加载模型、不推理、不学习。
        #: 这不是"把权重调低"，而是彻底不碰网络——想用纯规则的用户可以放心，
        #: 也不会有任何模型文件被读写。
        self.ai_enabled = True
        #: 是否启用「按情绪推荐」总开关（配置项 emotion_suggest）。
        #:
        #: ⚠ 旧实现把它存成 `_suggest_enabled` 且**从未读取**，
        #: 等于设置页那个总开关在分类器层空转。现在它在 `detect()` 里生效。
        self.suggest_enabled = True
        if load_model:
            self.load()

    def configure(self, sensitivity=None, learning_enabled=None,
                  suggest_enabled=None, ai_enabled=None):
        """应用用户配置：灵敏度 / 是否学习 / 是否启用情绪推荐 / 是否用 AI。

        由 AppRuntime.apply_settings 调用，保证设置页改动实时生效。

        ## ⚠ `suggest_enabled` 现在是真的有用了

        旧实现里它只是被赋值给 `self._suggest_enabled`——全模块 989 行里
        **这个属性只出现过一次（就是赋值那行）**，从没被读过。
        换句话说：设置页的「按情绪推荐颜文字」总开关，在分类器这一层
        是空转的，真正生效的是 `AppRuntime._emotion_suggest_enabled()`
        在信号出口拦的那一下。

        两处各判一半的风险是：以后有人只改一边，就会出现
        「关了开关还在推荐」或者「开着开关不推荐」。现在分类器自己也认这个开关：
        关闭时 `detect()` 直接返回 None（不推理、不弹），
        与宿主的拦截形成双保险，且语义一致。
        """
        if ai_enabled is not None:
            new_ai = bool(ai_enabled)
            if new_ai != self.ai_enabled:
                self.ai_enabled = new_ai
                if new_ai:
                    # 重新打开 AI：把模型读回来
                    self.load()
                else:
                    # 关闭 AI：把模型从内存卸掉，确保不再有任何推理路径
                    with self._lock:
                        self.net = None
                    self.last_source = ""
        if sensitivity is not None:
            self.threshold = threshold_for_sensitivity(sensitivity)
        if learning_enabled is not None:
            self.learning_enabled = bool(learning_enabled)
        if suggest_enabled is not None:
            self.suggest_enabled = bool(suggest_enabled)

    # ---------- 加载 / 保存 ----------
    def load(self):
        """优先加载用户模型，其次随包模型。"""
        for p in (user_model_path(), model_path()):
            try:
                net = en.EmotionNet.load(p)
                if net is not None:
                    with self._lock:
                        self.net = net
                    return True
            except Exception:
                continue
        with self._lock:
            self.net = None
        return False

    def save_user_model(self):
        """把当前权重存为用户模型（增量学习结果）。"""
        with self._lock:
            net = self.net
            dirty = self._dirty
        if net is None or not dirty:
            return False
        ok = net.save(user_model_path())
        if ok:
            with self._lock:
                self._dirty = 0
        return ok

    @property
    def has_net(self):
        return self.net is not None

    # ---------- 判定 ----------
    def detect(self, text):
        """返回 (emotion, keyword, pos) 或 None。语义与 `emotion.detect_last` 一致。

        ## 这是一个**规则表**，不是一串 if

        重构前这里是 190 行直线 if-else，规则散落在函数体内，
        每条都只能靠跑整句来验证。现在拆成 `_RULES` 里的独立条目：
        每条规则有名字、有判定函数、有理由，可以单独测、单独看。

        | 顺序 | 规则 | 谁说了算 |
        |------|------|----------|
        | 1 | 转折句尾段有情绪词 | 关键词（尾段） |
        | 2 | 转折句 + 网络非常确定 | 网络 |
        | 3 | 在否认情绪（我没生气） | 不弹 |
        | 4 | 事务性套话（方便吗/收到） | 不弹 |
        | 5 | 关键词本身含否定字（累得不行） | 关键词 |
        | 6 | 否定紧贴情绪词（不讨厌） | 不弹 |
        | 7 | 否定修饰动作（跑不起来） | 关键词 |
        | 8 | 否定句（核心） | 网络 |
        | 9 | 假否定固定搭配（不好意思） | 不弹 |
        | 10 | 隐式情绪（戳我） | 关键词（隐式表） |
        | 11 | 关键词命中 | 关键词 |
        | 12 | 网络命中 | 网络 |
        | 13 | 模糊地带（程度副词 + 短句） | 兜底猜测 |

        ## 顺序是有理由的，改之前看注释

        转折必须先于否定（「不过」里含"不"），否认必须先于否定分支
        （否则"我没生气"会走进网络被judge成开心）——这些顺序问题
        在 `PITFALLS.md` 和 `docs/emotion_lab_log.md` 里都记着实测数据。
        """
        if not text:
            self.last_source = ""
            return None

        # ---------- 总开关 ----------
        # 「按情绪推荐颜文字」关掉后完全不判定：不推理、不返回情绪。
        # 宿主 `AppRuntime._emotion_suggest_enabled()` 在信号出口也拦一次，
        # 两处语义一致——关掉就是关掉，不会出现"某一层还活着"。
        if not self.suggest_enabled:
            self.last_source = ""
            return None

        # ---------- 纯算法模式 ----------
        # 用户关闭 AI 后，这里直接返回关键词层结论：不推理、不学习、
        # 也不做任何"模糊地带"的猜测。行为完全可预测——这正是选这个
        # 开关的人想要的。
        if not self.ai_enabled:
            try:
                hit = keyword_detect(text)
            except Exception:
                hit = None
            self.last_source = "keyword(纯算法)" if hit else ""
            self.last_conf = 0.0
            return hit

        ctx = self._context(text)
        for rule in _RULES:
            result = rule(ctx)
            if result is not None:
                if result.emotion is None:
                    # 「明确不弹」。必须归一成 None——
                    # 调用方（emotion_monitor / 各评测脚本 / 测试）都按
                    # `hit is None` 判断"这次不弹"，返回 (None, "", 0)
                    # 会被当成"弹了一个叫 None 的情绪"。
                    return None
                return result.as_tuple()
        return None

    def _context(self, text):
        """把一次判定需要的全部输入算一次，供各规则共享。

        ## 为什么集中算

        旧版在函数开头算 `kw_hit` / `net_emo` / `net_conf`，然后十几条
        规则各自引用局部变量。改成规则表后，这些值必须显式传进去——
        否则规则就只能定义在函数体内、没法单独取出来测。
        """
        with self._lock:
            net = self.net

        try:
            kw_hit = keyword_detect(text)
        except Exception:
            kw_hit = None

        net_emo, net_conf = None, 0.0
        if net is not None:
            try:
                net_emo, net_conf = net.predict(text)
            except Exception:
                net_emo, net_conf = None, 0.0

        return _DetectContext(
            clf=self, text=text, kw_hit=kw_hit,
            net_emo=net_emo, net_conf=net_conf,
        )

    #: 模糊地带里，"看起来像在夸"的字，用来判断要不要冒险推荐
    _PRAISE_HINTS = ("好", "太", "真", "超", "特别", "非常", "巨", "贼")

    def _ambiguous(self, text, net_conf):
        """两层都没出手时的兜底判断。

        ## 为什么需要它

        规则走到这里说明：关键词没有情绪词，网络也判了"无情绪"。
        听起来该不弹——但实测有一批句子会被误伤：

            好萌 / 好帅 / 太赞了 / 好可爱 / 这也太香了

        这些是**网络训练时没见过的口语表达**，它诚实地说了 NONE；
        关键词表里也没收这些词。结果用户打了很常见的夸奖，
        却什么都看不到。

        ## 判断依据

        用**结构线索**而不是词表：程度副词 + 形容词，且句子很短。
        聊天里「好X」「太X了」这类结构几乎总是表达情绪，
        而「好的」「差不多」这类虽然也短，但不在这个结构里
        （`好的` 后面没有形容词位）。

        风险控制：
          * 只对**很短**的句子生效（≤8 字），长句子更可能是陈述；
          * **只有"温和的 NONE"才算模糊地带**（见下）；
          * 命中后标记 `last_source="heuristic"` 便于观察与统计。

        ## ⚠ 这里原来有一条恒真的短路，导致整段是死代码

        旧代码第二道闸是：

            if net_conf >= 0.75:
                return None          # "网络非常确定没情绪时不冒险"

        但本方法排在 `detect()` 最后，只会在"网络给出 None"时被调用。
        而网络给 None 只有两种情况：

            判 __NONE__   → 返回 (None, conf)，这个 conf 就是 **NONE 类的概率**
            类别置信度低  → conf < 0.45

        也就是说 `net_conf` 要么是 NONE 的强概率（常是 1.00），
        要么 < 0.45，**永远落不进 [0, 0.75) 这个"温和区间"**。
        于是 `>= 0.75` 恒成立，整个方法 100% 直接返回。

        实测：文档里写了两大段「救回好萌/好帅/太赞了」，
        真实运行时一次都没发生过（`好萌` → None，不弹）。

        ## 修正后的判据

        不再拿孤立置信度比常量，而是看 **NONE 与最强真实情绪谁占上风**：

            p_best（除 NONE 外最高概率）  vs  p_none

        * `p_best < 0.05` → 网络确实认为"哪个情绪都不像"，不冒险；
        * `p_none > p_best * 10` → 网络很确定"没情绪"，不冒险；
        * 否则 → 处于拿不准的中间态，结构又像夸奖，才猜一次。

        这样「好帅」「太赞了」这类 NONE 拿满、其余全 0 的句子仍然不弹
        （它们本该由关键词层负责），而网络给出"有点喜欢但更倾向无情绪"
        这种真实模糊句才有机会被救回来。
        """
        s = str(text or "").strip()
        if not s or len(s) > 8:
            self.last_source = ""
            self.last_conf = net_conf
            return None
        # 含**假否定**固定搭配（不好意思 / 不得不 / 差不多…）时不冒险：
        # 这些词恰好以"不"开头，会被下面的程度副词规则误判成"很X"
        for w in _FALSE_NEGATIONS:
            if w in s:
                self.last_source = ""
                self.last_conf = net_conf
                return None
        # 需要"程度副词 + 后面还有内容"的结构
        for hint in self._PRAISE_HINTS:
            idx = s.find(hint)
            if idx < 0:
                continue
            rest = s[idx + len(hint):].strip("了呀啊呢吧的了！!~～ 的")
            if len(rest) >= 1:
                # 先问网络"无视 NONE 的话最像哪个情绪"，并拿到竞争关系
                guess, best_p, none_p = self._top_non_none(s)
                if guess is None:
                    continue
                if best_p < 0.05:
                    continue                  # 什么都不像，别硬猜
                if none_p > best_p * 10.0:
                    continue                  # 网络很确定没情绪
                self.last_source = "heuristic"
                self.last_conf = best_p
                return (guess, "", 0)
        self.last_source = ""
        self.last_conf = net_conf
        return None

    def _top_non_none(self, text):
        """取除 NONE 外概率最高的情绪（用于模糊地带的猜测）。"""
        with self._lock:
            net = self.net
        if net is None:
            return None
        try:
            from core import emotion_net as _en
            probs, _ = net.forward(_en.vectorize(text))
            best_k, best_p = -1, -1.0
            for k in range(len(_en.CLASSES)):
                if probs[k] > best_p:
                    best_k, best_p = k, probs[k]
            none_p = float(probs[_en.NONE_INDEX])
            if best_k < 0:
                return None, 0.0, none_p
            return _en.CLASSES[best_k], best_p, none_p
        except Exception:
            return None, 0.0, 0.0

    @staticmethod
    def _as_hit(text, emotion, kw_hit):
        """把网络结论包装成与 detect_last 同形的 (emotion, kw, pos)。"""
        pos = kw_hit[2] if kw_hit else 0
        kw = kw_hit[1] if kw_hit else ""
        return emotion, kw, pos

    @staticmethod
    def _is_denying_emotion(text):
        """是否在**否认某个情绪**（"我没生气"/"我不难过"/"没有不高兴"）。

        与"否定句"的区别：
          * 「今天一点都不开心」→ 在陈述**相反**的情绪（伤心），该弹；
          * 「我没生气」→ 只是**否认**生气，没有表达别的情绪，不该弹。

        判据：否定词紧跟情绪词，且整句很短（否认句通常就几个字）。
        长句里出现"不生气"更可能是叙事（"他让我不生气了"），交给网络。
        """
        s = str(text or "").strip()
        if not s or len(s) > 10:
            return False
        # 「不开心」「不高兴」这类**本身就是情绪词**，不是否认
        for neg_emo in _NEGATED_IS_AN_EMOTION:
            if neg_emo in s:
                return False
        # 去掉开头的自称，避免"我"干扰
        core = s
        for p in ("我", "他", "她", "我们", "你", "其实", "真的"):
            if core.startswith(p):
                core = core[len(p):]
        for neg in _DENY_NEGATIONS:
            if not core.startswith(neg):
                continue
            rest = core[len(neg):].strip()
            if not rest:
                continue
            # 否定词后面紧跟情绪词 -> 是在否认这个情绪
            for emo_words in _EMOTION_WORDS_FOR_DENY:
                if rest.startswith(emo_words):
                    return True
        return False

    @staticmethod
    def _is_routine_message(text):
        """是否是纯事务性的日常沟通（不表达情绪）。

        「你那边方便吗」「这个我不太确定」「收到，我看一下」——
        这些在聊天里占比极高，但都是办事，不该弹表情。

        判据：**短句** + 含事务标记词。长句交给网络，
        因为长句里的事务词更可能只是叙述背景。
        """
        s = str(text or "").strip()
        if not s or len(s) > 12:
            return False
        return any(w in s for w in _ROUTINE_MARKERS)

    @staticmethod
    def _directly_negates(text, keyword):
        """否定词是否**紧贴**在情绪词前面（"不讨厌"/"没生气"）。

        ⚠ **只看紧邻的 1 个字**。放宽到 2~3 字会误伤：
        「我没有不高兴」「一点也不觉得累」这类句子里否定词离情绪词
        仍有间隔，它们要么是双重否定、要么在表达相反情绪，
        都不能简单判成"否认"。实测放宽后 negation 类从 83% 掉到 50%。

        同时要排除「不开心」这种**已经是一个情绪词**的组合
        （见 `_NEGATED_IS_AN_EMOTION`）——那是在表达负面情绪，不是否认。
        """
        s = str(text or "")
        kw = str(keyword or "")
        if not s or not kw:
            return False
        pos = s.rfind(kw)
        if pos <= 0:
            return False
        prev = s[pos - 1]
        if prev not in NEGATION_WORD_CHARS:
            return False
        # 「不开心」「不高兴」整体是情绪词，不是否认
        combo = prev + kw
        for neg_emo in _NEGATED_IS_AN_EMOTION:
            if combo.startswith(neg_emo) or neg_emo.startswith(combo):
                return False
        return True

    @staticmethod
    def _negates_action(text):
        """否定词修饰的是**动作/结果**，而不是情绪。

        例：
            为什么我的代码跑不起来   → "不起来"修饰"跑"，不是否定情绪
            这功能用不了              → 修饰"用"
            我不开心                  → 否定的是情绪，返回 False

        判据：否定词后面紧跟动词/结果补语，且整句里有明确的动作词。
        """
        s = str(text or "")
        if not s:
            return False
        # 动作被否定的常见组合
        for act in _ACTION_NEGATIONS:
            if act in s:
                return True
        return False

    @staticmethod
    def _implicit_emotion(text):
        """整句里有没有**隐式**情绪表达（"戳我"/"办成了"/"白费了"…）。

        与 `_turn_tail_emotion` 共用 `IMPLICIT_KEYWORDS` 词典，
        区别是这里扫**整句**，用于普通句（非转折句）。
        """
        try:
            from core.emotion import IMPLICIT_KEYWORDS
        except Exception:
            return None
        s = str(text or "")
        if not s:
            return None
        best = None   # (pos, emotion)
        for emo, words in IMPLICIT_KEYWORDS.items():
            for w in words:
                pos = s.rfind(w)
                if pos >= 0 and (best is None or pos > best[0]):
                    best = (pos, emo)
        return best[1] if best else None

    @staticmethod
    def _turn_tail_emotion(text):
        """取转折词**之后**那段的情绪；没有线索返回 None。

        这是解决转折句的核心。实测转折类长期是最大短板（33%~58%），
        原因是关键词只看"整句最靠右的情绪词"，而转折句的正确情绪
        在前半句（"本来挺高兴的，结果被气到了"里的"高兴"更靠右）。

        尾段里既查**显式**情绪词（开心/难过…），也查**隐式**表达
        （值得/办成了/成就感…）——后者在转折句里特别常见：
            「虽然辛苦但很值得」尾段是"很值得"，一个字面情绪词都没有。
        """
        s = str(text or "")
        if not s:
            return None

        # 先剔除"假转折"固定搭配：「不但…而且」「不但不…反而」里的"但"
        # 不是转折，而是"不仅"的意思。实测「不但快而且稳」因此被判成生气。
        for w in _FALSE_TURNS:
            s = s.replace(w, "")

        # 找最靠右的转折词，切出尾段
        cut = -1
        for tw in _TURN_WORDS:
            idx = s.rfind(tw)
            if idx >= 0:
                end = idx + len(tw)
                if end > cut:
                    cut = end
        if cut < 0 or cut >= len(s):
            return None
        tail = s[cut:].strip()
        if not tail:
            return None

        try:
            from core.emotion import EMOTION_KEYWORDS, IMPLICIT_KEYWORDS
        except Exception:
            return None

        # 1) 尾段里的显式情绪词：取最靠右的
        best = None   # (pos, priority, emotion)
        for prio, table in ((2, EMOTION_KEYWORDS), (1, IMPLICIT_KEYWORDS)):
            for emo, words in table.items():
                for w in words:
                    pos = tail.rfind(w)
                    if pos < 0:
                        continue
                    # 位置优先；同位置时**显式**词优先于隐式词
                    key = (pos, prio)
                    if best is None or key > best[0]:
                        best = (key, emo)
        if best is not None:
            return best[1]
        return None

    @staticmethod
    def _has_turn(text):
        """句子里是否有转折词。

        转折词之后的部分通常才决定整体情绪：
            本来挺高兴的，结果被气到了  →  生气（不是开心）

        这是关键词层**结构性的盲区**：它只能看到"高兴"这个字，
        不知道后面还有个"结果"。
        """
        s = str(text or "")
        # 「不但…而且」是递进不是转折，先剔除
        for w in _FALSE_TURNS:
            s = s.replace(w, "")
        return any(w in s for w in _TURN_WORDS)

    @staticmethod
    def _has_false_negation(text):
        """句子里是否含"看起来像否定、其实不是"的固定搭配。

        与 `_has_negation` 的分工：
          * `_has_negation` 用来决定"要不要走网络否定分支"，它先剔除假否定；
          * 本方法用来**主动拦截**：只要句子里有这类搭配，就当作无情绪。

        「不好意思，我迟到了」——网络会判惊讶 0.57，关键词没词，
        不拦就是一个活生生的误报。
        """
        s = str(text or "")
        return any(w in s for w in _FALSE_NEGATIONS)

    @staticmethod
    def _has_negation(text):
        """句子里是否有**真正表示否定**的词。

        ⚠ 不能简单地"含'不'就算否定"。踩过三次坑：

        1. **固定搭配**：「不错」「不好意思」「差不多」里的"不"不是否定；
        2. **程度补语**：「整个人都不太好了」「眼睛都睁不开了」是
           "都…不…"结构，描述状态到了极点，**不是在否定**；
        3. **削弱语气**：「不太确定」「不太清楚」是在弱化，不是否定情绪。

        这些句子走网络否定分支会得到离谱的结果（实测「眼睛都睁不开了」
        被判思考 0.66、「整个人都不太好了」被判思考 0.98，本该是疲惫/伤心）。
        """
        s = str(text or "")
        # 1) 去掉"不错"类固定搭配（它们整体表示肯定）
        for w in _FALSE_NEGATIONS:
            s = s.replace(w, "")
        # 2) 去掉"都…不…"程度补语里的"不"
        #    「整个人都不太好了」「眼睛都睁不开了」——这里的"不"是
        #    "到了极点"的意思，不是在否定。
        for w in _DEGREE_BU_STRUCTURES:
            s = s.replace(w, "")
        # 3) 去掉削弱语气（不是否定情绪）
        for w in _SOFTENING_NEGATIONS:
            s = s.replace(w, "")
        try:
            from core.emotion_net import NEGATION_WORDS
        except Exception:
            return False
        return any(w in s for w in NEGATION_WORDS)

    # ---------- 在线学习 ----------
    # ---------- 在线学习 ----------
    def learn_from_choice(self, text, emotion, strength=1.0):
        """用户选了某情绪分类下的颜文字 → 强化该分类。

        ## 学到的是什么

        `text` 是**触发那次弹窗的原句**，`emotion` 是用户认可的类别。
        一次 `train_one` 就是一次 SGD，权重朝"这句话属于这个情绪"移动。

        :param strength: 学习强度倍数（0~2）。用于区分信号强弱：
            * 1.0 = 用户主动从该情绪候选里选了一张（强信号）
            * 0.5 = 间接确认（例如手动唤起初次就选，弱信号）

        ⚠ 只应在**有情绪上下文**时调用，否则会把噪声教给网络。
        """
        if not text or not emotion:
            return False
        if not self.learning_enabled or not self.ai_enabled:
            return False          # 关了个性化学习，或干脆没在用 AI
        idx = en.class_index(emotion)
        if idx is None:
            return False
        with self._lock:
            net = self.net
        if net is None:
            return False
        try:
            lr = LEARN_RATE * max(0.1, min(2.0, float(strength)))
            net.train_one(text, idx, lr=lr)
            with self._lock:
                self._dirty += 1
                self._dirty_total = getattr(self, "_dirty_total", 0) + 1
            return True
        except Exception:
            return False

    def learn_ignored(self, text, emotion):
        """用户**看到了**某情绪的推荐，但没选就走了 → 弱化该判断。

        ## 为什么"忽略"也是有用的信号

        弹出「开心」候选，用户看了一眼，然后继续打字、换别的词——
        这通常意味着判断错了，或者时机不对。

        但我们不能把"忽略"当成强信号：用户可能只是找不到合适的、
        或者不小心关掉了。所以用**很小的学习率**慢慢修正，而不是
        一次就否定——错一次不至于把正确的判断带偏。

        好处是：网络会逐渐学会"我在这类句子上判得不准"，
        长期看减少了打扰。
        """
        if not text or not emotion:
            return False
        if not self.learning_enabled or not self.ai_enabled:
            return False
        idx = en.class_index(emotion)
        if idx is None:
            return False
        with self._lock:
            net = self.net
        if net is None:
            return False
        try:
            # 极小步长：只把该类的概率往下压一点点
            net.train_one(text, en.NONE_INDEX, lr=LEARN_RATE * 0.25)
            with self._lock:
                self._dirty += 1
                self._dirty_total = getattr(self, "_dirty_total", 0) + 1
            return True
        except Exception:
            return False

    def maybe_autosave(self, every=20):
        """每积累 N 次学习就落盘一次，避免频繁写盘。"""
        with self._lock:
            n = getattr(self, "_dirty_total", 0)
        if n and n % every == 0:
            return self.save_user_model()
        return False

    # ---------- 学习状态（给 UI 展示） ----------
    def learning_stats(self):
        """返回个性化学习的统计，供主界面展示"越用越顺手"的证据。"""
        with self._lock:
            total = getattr(self, "_dirty_total", 0)
            net = self.net
        base = 0
        try:
            base = int(getattr(net, "trained_samples", 0) or 0) if net else 0
        except Exception:
            pass
        return {
            "personal_updates": total,      # 本次会话学了多少次
            "base_samples": base,           # 随包模型的训练样本量
            "has_personal_model": os.path.exists(user_model_path()),
            "model_ready": net is not None,
        }

    def reset_personal_model(self):
        """清掉个性化学习结果，回到随包模型。

        用户可能觉得"越学越偏"，需要一个一键还原的出口。
        """
        try:
            p = user_model_path()
            if os.path.exists(p):
                os.remove(p)
        except Exception:
            pass
        with self._lock:
            self._dirty = 0
            self._dirty_total = 0
        return self.load()


# ---------------------------------------------------------------- 规则表
#
# 每条规则是一个 `(ctx) -> _Hit | None` 的可调用对象。
# 返回 None = 这条不管，交给下一条；返回 _Hit = 就是它了
# （`_Hit(None)` 表示"明确决定不弹"，同样是终止）。
#
# ⚠ 顺序即优先级，改顺序前先看 `detect()` 的表格和实测结论。

def _rule_turn_tail(ctx):
    """转折句：尾段里有情绪词就用它。

    转折词之后才是真情绪：「本来挺高兴的，结果被气到了」。
    关键词层只看"整句最靠右的情绪词"，对这类句子结构性无能。
    """
    clf, text = ctx.clf, ctx.text
    if not clf._has_turn(text):
        return None
    tail_emo = clf._turn_tail_emotion(text)
    if tail_emo is None:
        return None
    clf.last_source = "turn-tail"
    clf.last_conf = 1.0
    return _hit(tail_emo)


def _rule_turn_net(ctx):
    """转折句但尾段没词：只有网络**非常确定**才信它。

    实测网络在转折类上并不稳（曾把 turn 类从 50% 拖到 33%），
    所以门槛定到 0.90，而且相同结论时以关键词为准。
    """
    clf, text = ctx.clf, ctx.text
    if not clf._has_turn(text):
        return None
    if ctx.net_emo is None or ctx.net_conf < 0.90:
        return None
    if ctx.kw_hit is not None and ctx.kw_hit[0] == ctx.net_emo:
        return None
    clf.last_source = "net(turn)"
    clf.last_conf = ctx.net_conf
    return _hit(ctx.net_emo)


def _rule_deny(ctx):
    """在否认情绪（「我没生气」）→ 不弹。

    必须放在否定分支**之前**：否则会走进"听网络的"，而网络对这类句子
    容易判成"开心"（"没生气"≈平静），实测就是一个误报。
    """
    clf = ctx.clf
    if not clf._is_denying_emotion(ctx.text):
        return None
    clf.last_source = ""
    clf.last_conf = ctx.net_conf
    return _NO_HIT


def _rule_routine(ctx):
    """事务性套话（「你那边方便吗」「收到，我看一下」）→ 不弹。

    网络会给出中等置信的误判（实测 伤心 0.49 / 思考 0.87），
    但这些都是办事，没有情绪。
    """
    clf = ctx.clf
    if not clf._is_routine_message(ctx.text):
        return None
    clf.last_source = ""
    clf.last_conf = ctx.net_conf
    return _NO_HIT


def _rule_kw_has_negation_char(ctx):
    """关键词命中的词**本身含否定字**（累得不行 / 笑不活了）→ 信关键词。

    这些是完整的情绪短语，不是否定结构。不在这里拦下，会掉进否定分支
    被网络接管而漏判。
    """
    clf = ctx.clf
    if ctx.kw_hit is None:
        return None
    kw = str(ctx.kw_hit[1] or "")
    if not any(w in kw for w in NEGATION_WORD_CHARS):
        return None
    clf.last_source = "keyword"
    clf.last_conf = ctx.net_conf
    return _hit(*ctx.kw_hit)


def _rule_direct_negation(ctx):
    """否定词**紧贴**情绪词（「不讨厌这个设计」）→ 不弹。

    ⚠ 只处理 1 个字的紧贴。放宽到 2~3 字实测会把
    「我没有不高兴」「一点也不觉得累」误伤，negation 类掉 33 个点。
    """
    clf = ctx.clf
    if ctx.kw_hit is None:
        return None
    if not clf._directly_negates(ctx.text, ctx.kw_hit[1]):
        return None
    clf.last_source = ""
    clf.last_conf = ctx.net_conf
    return _NO_HIT


def _rule_action_negation(ctx):
    """否定修饰的是**动作**（「跑不起来」「用不了」）→ 沿用关键词结论。

    这类句子里"不"否定的是动作不是情绪，交给网络会乱判
    （实测「这个我不熟悉」被判成 思考 0.87）。

    ⚠ 关键词层可能**没有词**（`kw_hit is None`），那时结论是
    **明确不弹**，而不是"交给下一条"。这个区别是重构时踩出来的：
    早先这里 `return kw_hit`，在规则表里等同于返回 None（= 继续走），
    于是一路掉进否定分支把决定权交给网络。见 `_Hit` 的说明。
    """
    clf = ctx.clf
    if not clf._has_negation(ctx.text):
        return None
    if not clf._negates_action(ctx.text):
        return None
    if ctx.kw_hit is None:
        clf.last_source = ""
        clf.last_conf = ctx.net_conf
        return _NO_HIT
    clf.last_source = "keyword(action)"
    clf.last_conf = ctx.net_conf
    return _hit(*ctx.kw_hit)


def _rule_negation(ctx):
    """否定句 → 听网络的（关键词在这里必然判反）。

    「今天一点都不开心」：关键词只看到"开心"。
    网络也没把握时**宁可不弹**——判反比不判更糟。
    """
    clf = ctx.clf
    if not clf._has_negation(ctx.text):
        return None
    if ctx.net_emo is not None and ctx.net_conf >= max(0.5, clf.threshold):
        clf.last_source = "net(negation)"
        clf.last_conf = ctx.net_conf
        return _hit(ctx.net_emo)
    clf.last_source = ""
    clf.last_conf = ctx.net_conf
    return _NO_HIT


def _rule_false_negation(ctx):
    """假否定固定搭配（不好意思 / 不得不 / 差不多）→ 不弹。

    这些词里的"不"不表否定。网络会给中等置信的误判
    （实测 惊讶 0.57 / 疲惫 0.81）。
    """
    clf = ctx.clf
    if not clf._has_false_negation(ctx.text):
        return None
    clf.last_source = ""
    clf.last_conf = ctx.net_conf
    return _NO_HIT


def _rule_implicit(ctx):
    """隐式情绪表达（「真戳我」「事情办成了」）→ 信隐式词表。

    只在关键词层**完全没命中**时才用，避免把普通陈述当情绪。
    """
    clf = ctx.clf
    if ctx.kw_hit is not None:
        return None
    implicit = clf._implicit_emotion(ctx.text)
    if implicit is None:
        return None
    clf.last_source = "implicit"
    clf.last_conf = 1.0
    return _hit(implicit)


def _rule_keyword(ctx):
    """关键词命中 → 以它为准（它零误报，最可信）。"""
    clf = ctx.clf
    if ctx.kw_hit is None:
        return None
    if ctx.net_emo is not None and ctx.net_emo == ctx.kw_hit[0]:
        clf.last_source = "net+keyword"      # 两层一致，最可信
    else:
        clf.last_source = "keyword"          # 冲突时信关键词
    clf.last_conf = ctx.net_conf
    return _hit(*ctx.kw_hit)


def _rule_net(ctx):
    """网络给出情绪且置信够 → 用网络。"""
    clf = ctx.clf
    if ctx.net_emo is None or ctx.net_conf < clf.threshold:
        return None
    clf.last_source = "net"
    clf.last_conf = ctx.net_conf
    return _hit(ctx.net_emo)


def _rule_ambiguous(ctx):
    """最后一档：模糊地带（程度副词 + 短句）的兜底猜测。"""
    result = ctx.clf._ambiguous(ctx.text, ctx.net_conf)
    if result is None:
        return None
    return _hit(*result)


#: 规则表：**顺序即优先级**。返回 None 的规则把决定权交给下一条。
_RULES = (
    _rule_turn_tail,
    _rule_turn_net,
    _rule_deny,
    _rule_routine,
    _rule_kw_has_negation_char,
    _rule_direct_negation,
    _rule_action_negation,
    _rule_negation,
    _rule_false_negation,
    _rule_implicit,
    _rule_keyword,
    _rule_net,
    _rule_ambiguous,
)

#: 规则名表（供诊断/测试按名字定位某一条）
RULE_NAMES = tuple(r.__name__ for r in _RULES)

#: 进程级单例（采样线程与 UI 共用同一份权重，学习才能累积）
_shared = None
_shared_lock = threading.Lock()


def shared():
    """取全局分类器（惰性创建，只加载一次模型）。"""
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = EmotionClassifier()
        return _shared


# ---------------------------------------------------------------- 标签归类
#: 「我的颜文字」的标签是**短文本**，不是聊天句子。实测把标签直接丢给
#: `detect()` 时，网络会给很高置信但语义明显不对的结论（随包模型，源码态）::
#:
#:     加油   → 疲惫 0.64     打气   → 生气 1.00     猫猫 → 疲惫 0.99
#:     摸鱼   → 伤心 1.00     摸摸头 → 思考 0.90     早安 → 喜欢 1.00
#:
#: 原因是网络是用整句训练的，对两三个字的自由标签属于外推。`last_source`
#: 本来就是给可解释性用的，正好拿它把「纯网络外推 / 启发式猜测」筛掉，
#: 只留下关键词、网络+关键词一致、否定/转折、隐式情绪这些可信来源。
_UNRELIABLE_TAG_SOURCES = frozenset({"net", "net(turn)", "heuristic"})


@lru_cache(maxsize=512)
def _emotion_for_tag_cached(tag, use_net):
    """标签 → 情绪分类名；判不了返回 None。按 (文本, 是否用网络) 缓存。"""
    if not use_net:
        # 用户关了「用 AI 判断情绪」：纯关键词层，不推理、不加载模型。
        # 与 detect() 的纯算法模式行为一致（「不开心」会判成开心）。
        hit = keyword_detect(tag)
        return hit[0] if hit else None

    clf = _shared
    if clf is None or not clf.has_net:
        hit = keyword_detect(tag)
        return hit[0] if hit else None

    with clf._lock:                       # RLock 可重入，detect() 内部也会取它
        prev = (clf.last_source, clf.last_conf, clf.threshold)
        # 标签是用户写下的明确意图，不该被「推荐灵敏度」左右。
        clf.threshold = CONFIDENCE_THRESHOLD
        try:
            hit = clf.detect(tag)
            source = clf.last_source
        finally:
            # detect() 会改写诊断字段；这里还原，免得开发者页/统计看到
            # 一次「标签归类」冒充成「打字判定」。
            clf.last_source, clf.last_conf, clf.threshold = prev
    if hit is None or source in _UNRELIABLE_TAG_SOURCES:
        return None
    return hit[0]


def emotion_for_tag(tag):
    """把「我的颜文字」的标签归类到情绪分类名，归不了返回 ``None``。

    ## 为什么是「部分复用」

    这套「关键词 + 神经网络 + 否定/转折/隐式情绪」的分层判定本来就是给
    聊天句子用的。标签要复用它，但只取它**擅长的那部分**：

    * 采纳 ``keyword`` / ``net+keyword``：零误报的直白情绪词与同义词；
    * 采纳 ``net(negation)`` / ``turn-tail``：「不开心」→ 伤心、
      「虽然很累但是很开心」→ 开心，这正是关键词层必然判反的地方，
      也是网络最值钱的能力；
    * 采纳 ``implicit``：「戳我」这类字面没有情绪字的隐式表达；
    * **不采纳** ``net`` / ``heuristic``：对短标签是外推，实测误判见上。

    这样「加油」「猫猫」这类纯描述性标签仍然只参与搜索，不会因为网络
    一句高置信的胡猜，就在用户打字时到处乱弹。

    另外：不为标签归类主动创建分类器（用户可能关了 AI），缓存结果，
    并且不改动主单例的诊断状态与灵敏度配置。
    """
    s = str(tag or "").strip().lower()
    if not s:
        return None
    clf = _shared
    use_net = bool(clf is not None and clf.ai_enabled and clf.has_net)
    return _emotion_for_tag_cached(s, use_net)


def clear_tag_emotion_cache():
    """清掉标签归类缓存（切换 AI 开关、重置模型、测试隔离时用）。"""
    _emotion_for_tag_cached.cache_clear()
