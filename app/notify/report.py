"""把 LLM 的完整审查报告解析成结构化摘要，再渲染成钉钉卡片。

分两步，便于分别测试：
- summarize()            Markdown 报告 → ReviewSummary（评分 / 赞同点 / 建议点 / 分级问题）
- render_notification()  ReviewSummary → 钉钉 markdown

钉钉 markdown 只支持有限语法（标题、粗体、引用、无序列表、行内代码），
不支持表格，所以「亮点 / 建议」用引用式列表（`> * `）逐行配对表达，而不是真表格。

卡片版式（render_notification）：标题 → 项目信息 → 亮点/建议 → 一句话总结 → 评分 → commit 链接。
一句话总结直接复用评分理由，不额外让模型生成。
"""

import re
from dataclasses import dataclass, field

MAX_POINTS = 3  # 赞同点/建议点各最多几条
MAX_TOTAL_POINTS = 5  # 两类加起来最多几条
MAX_ITEM_CHARS = 60
MAX_REASON_CHARS = 40
MAX_CHARS = 1200

# 段落关键词 → 归到哪个分组。按顺序匹配，"建议" 必须先于 info 判断
_SECTION_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("praise", ("赞同", "优点", "亮点", "值得肯定", "做得好", "praise")),
    ("suggestion", ("建议点", "改进建议", "改进点", "建议", "suggestion", "recommend")),
    ("score", ("评分", "得分", "总分", "score")),
    ("critical", ("critical", "blocker", "fatal", "严重", "阻断")),
    ("warning", ("warning", "warn", "major", "警告", "注意")),
    ("info", ("info", "minor", "note", "提示")),
)
_VERDICTS = (
    (90, "✅", "优秀"),
    (80, "✅", "良好"),
    (70, "🟡", "合格"),
    (60, "🟠", "待改进"),
    (0, "🔴", "不合格"),
)
# LLM 不给评分时的兜底权重（很粗糙，仅保证卡片上一定有分）
_SCORE_WEIGHTS = {"critical": 10, "warning": 3, "info": 1}

_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s*(.+?)\s*#*\s*$")
_BOLD_RE = re.compile(r"^\s*\*\*(.+?)\*\*[:：]?\s*$")
_BULLET_RE = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+(.*)$")
_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_FENCE_MARKER_RE = re.compile(r"^\s*```[^\n]*$", re.MULTILINE)
_BLANK_RE = re.compile(r"\n{3,}")
_SCORE_RE = re.compile(r"(\d{1,3})\s*[/／]\s*100")
_NUMBER_RE = re.compile(r"(\d{1,3})")
# 「评分细节/评分标准」是评分维度的铺陈，不是评分理由，摘一句话总结时要跳过
_DETAIL_RE = re.compile(r"^\s*评分(?:细节|标准)")
_PLACEHOLDER = {"暂无", "无", "none", "n/a", "na", "-", "—"}

# 卡片里不要路径和代码，这几条负责把它们从摘要文本里剥掉
_INLINE_CODE_RE = re.compile(r"`[^`]*`")
_FILE_REF_RE = re.compile(
    r"[\w./-]*[\w-]+\.(?:kts|kt|java|py|js|tsx?|jsx|go|rb|php|cs|swift|xml|gradle"
    r"|json|ya?ml|md|sh|txt|properties|dart|html|css)(?::\d+(?:-\d+)?)?",
    re.IGNORECASE,
)
_PATH_RE = re.compile(r"(?:[\w.-]+/){2,}[\w.-]+")
# 剥掉代码/路径后留下的语法空洞，例如「将、Bugly…」「补齐了 规则」，这类整条丢弃。
# 只在确实剥掉了东西时才检查，避免误伤 LLM 自己的正常行文。
_HOLE_RE = re.compile(
    r"(?:^|[\s，、；:：])[，、；:：]"  # 空格/标点后紧跟标点
    r"|(?:将|把|用|到|在|了|与|和|或)\s*[，、；:：]"  # 「将、」
    r"|(?:将|把|用|到|在|了|与|和|或)\s+\S"  # 「了 规则」
    r"|[一-鿿]\s+[一-鿿]"  # 中文之间冒出空格 = 挖空了
    r"|(?:^|[\s，、；:：])\s*/\s*"  # 孤立的 /
)
# 剥掉一半以上内容说明这条基本只剩代码，没有摘要价值
_MIN_KEEP_RATIO = 0.5


@dataclass
class ReviewSummary:
    score: int | None = None
    score_reason: str = ""
    score_derived: bool = False
    praise: list[str] = field(default_factory=list)
    suggestions: list[str] = field(default_factory=list)
    issues: dict[str, list[str]] = field(default_factory=dict)
    fallback: str = ""  # 完全解析不出结构时的原文兜底

    @property
    def total_issues(self) -> int:
        return sum(len(v) for v in self.issues.values())

    @property
    def is_empty(self) -> bool:
        return not (self.praise or self.suggestions or self.total_issues or self.fallback)


# --------------------------------------------------------------------------- 解析


def _section_match(text: str) -> tuple[str, str] | None:
    """返回 (分组, 命中的关键词)，用于把标题里剩余的正文剥出来。"""
    lowered = text.lower()
    for key, keywords in _SECTION_KEYWORDS:
        for keyword in keywords:
            if keyword in lowered:
                return key, keyword
    return None


def _section_of(text: str) -> str | None:
    match = _section_match(text)
    return match[0] if match else None


def _residual_after_keyword(text: str, keyword: str) -> str:
    """剥掉标题里的关键词和装饰符号，返回剩余正文。

    例：`评分：76/100 存在兼容性问题` + `评分` → `76/100 存在兼容性问题`
    纯标题（`🔴 Critical`、`💡 建议点`）会剥成空串或 1-2 个残字，按空处理。
    """
    lowered = text.lower()
    idx = lowered.find(keyword)
    rest = text[:idx] + text[idx + len(keyword):]
    rest = re.sub(r"^[\W_]+|[\W_]+$", "", rest, flags=re.UNICODE)
    return rest if len(rest) >= 3 else ""


def _push(items: list[str], text: str, nested: bool) -> None:
    # 嵌套子条目：上一行若只是「会导致：」这类无信息量的引导句，直接用子条目覆盖
    if nested and items and items[-1].rstrip().endswith(("：", ":")):
        items[-1] = text
        return
    items.append(text)


def _sections(markdown: str) -> dict[str, list[str]]:
    """按段落抽取内容行。代码块整体丢弃。"""
    buckets: dict[str, list[str]] = {}
    current = "other"

    for raw_line in markdown.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        heading = _HEADING_RE.match(line) or _BOLD_RE.match(line)
        if heading:
            match = _section_match(heading.group(1))
            if match:
                current, keyword = match
                # 标题里可能顺带写了内容，如 `### 评分：76/100 说明…`
                residual = _residual_after_keyword(heading.group(1), keyword)
                if residual:
                    _push(buckets.setdefault(current, []), residual, nested=False)
                else:
                    buckets.setdefault(current, [])
                continue
            # 粗体但不是段落标题（例如评分值 `**78 / 100**`）→ 当内容收下
            if _BOLD_RE.match(line):
                _push(buckets.setdefault(current, []), heading.group(1), nested=False)
            # 其它 # 标题只切换上下文，不收集内容
            continue

        # 只收要点行；注意用未 strip 的 raw_line，否则拿不到缩进、判定不出嵌套
        bullet = _BULLET_RE.match(raw_line)
        if bullet:
            _push(buckets.setdefault(current, []), bullet.group(2), nested=bool(bullet.group(1)))
            continue

        # 形如 `Critical: xxx` 的行，兼作分节与要点。
        # 仅在 head 是一个独立短词时才认，避免把「注意：…」这类正文误判成段落
        head, sep, tail = line.partition(":") if ":" in line else line.partition("：")
        head = head.strip()
        if sep and tail.strip() and " " not in head and len(head) <= 8:
            key = _section_of(head)
            if key:
                current = key
                _push(buckets.setdefault(current, []), tail.strip(), nested=False)
            continue

        # 评分段落里数字和理由是散行，没有列表符号，整行收下
        if current == "score":
            _push(buckets.setdefault(current, []), line, nested=False)

    return buckets


def _clean(text: str, max_chars: int) -> str:
    original = text
    stripped = _INLINE_CODE_RE.sub("", text)  # 行内代码整段丢弃，只留说明文字
    stripped = _FILE_REF_RE.sub("", stripped)  # 文件:行号
    stripped = _PATH_RE.sub("", stripped)  # 目录路径
    removed = len(stripped) != len(text)

    text = stripped
    if removed and len(text) < len(original) * _MIN_KEEP_RATIO:
        return ""
    text = text.replace("**", "").replace("`", "")
    text = re.sub(r"（\s*）|\(\s*\)", "", text)  # 删完留下的空括号
    text = re.sub(r"[，、；:：]\s*(?=[，、；。:：])", "", text)  # 叠标点
    text = re.sub(r"^[\s,，。；、:：\-—*_]+|[\s,，。；、:：\-—*_]+$", "", text)
    text = re.sub(r"\s+([，。；、])", r"\1", text)
    text = re.sub(r"\s+", " ", text)

    # 剥代码剥剩的半句话读不通，宁可不要这条
    if removed and _HOLE_RE.search(text):
        return ""

    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text


def _items(values: list[str], max_chars: int) -> list[str]:
    """清洗 + 丢掉「暂无」这类占位。"""
    out = []
    for value in values:
        cleaned = _clean(value, max_chars)
        if cleaned and cleaned.lower() not in _PLACEHOLDER:
            out.append(cleaned)
    return out


def _is_score_line(text: str) -> bool:
    return bool(_SCORE_RE.search(text.replace(" ", ""))) or bool(_NUMBER_RE.fullmatch(text))


def _parse_score(lines: list[str]) -> tuple[int | None, str]:
    """返回 (分数, 理由)。理由优先取评分同一行后面的文字，其次取下一行。

    逐行处理而不是先 join：join 会把「评分细节/评分标准」这些铺陈并进理由里，
    卡片上的一句话总结就被污染了。
    """
    for index, line in enumerate(lines):
        match = _SCORE_RE.search(line)
        if not match and _NUMBER_RE.fullmatch(line.strip()):
            match = _NUMBER_RE.search(line)
        if not match:
            continue

        score = max(0, min(100, int(match.group(1))))

        inline = _clean(line[match.end():], MAX_REASON_CHARS)
        if inline:
            return score, inline

        # 评分单独一行时，理由在后面的行里
        for later in lines[index + 1:]:
            if _DETAIL_RE.match(later):
                continue
            cleaned = _clean(later, MAX_REASON_CHARS)
            if cleaned and not _is_score_line(cleaned):
                return score, cleaned
        return score, ""

    # 兜底：通篇没有 `NN / 100` 的规范写法时，取第一个数字当分，理由留空
    loose = _NUMBER_RE.search(" ".join(lines))
    if loose:
        return max(0, min(100, int(loose.group(1)))), ""
    return None, ""


def _derive_score(issues: dict[str, list[str]]) -> int:
    penalty = sum(_SCORE_WEIGHTS.get(key, 0) * len(items) for key, items in issues.items())
    return max(0, min(100, 100 - penalty))


def summarize(markdown: str, max_item_chars: int = MAX_ITEM_CHARS) -> ReviewSummary:
    """解析完整报告；完全解析不出结构时把原文放进 fallback。"""
    summary = ReviewSummary()
    if not (markdown or "").strip():
        return summary

    sections = _sections(_FENCE_RE.sub("", markdown))

    summary.praise = _items(sections.get("praise", []), max_item_chars)
    summary.suggestions = _items(sections.get("suggestion", []), max_item_chars)
    summary.issues = {
        key: _items(values, max_item_chars)
        for key, values in sections.items()
        if key not in ("praise", "suggestion", "score")
    }
    summary.issues = {k: v for k, v in summary.issues.items() if v}

    # 什么都没解析出来 → 退化到原文，并且不硬编一个满分
    if not (summary.praise or summary.suggestions or summary.total_issues):
        summary.fallback = _fallback(markdown)

    summary.score, summary.score_reason = _parse_score(sections.get("score", []))
    if summary.score is None and not summary.fallback:
        summary.score = _derive_score(summary.issues)
        summary.score_derived = True

    return summary


def _fallback(markdown: str) -> str:
    # 只去掉 ``` 标记本身、保留内容——报告整体被包进代码块时不能整段丢掉
    text = _FENCE_MARKER_RE.sub("", markdown or "").strip()
    return _BLANK_RE.sub("\n\n", text)


# --------------------------------------------------------------------------- 渲染


def _verdict(score: int | None) -> tuple[str, str]:
    if score is None:
        return "⚪", "未评分"
    for threshold, emoji, text in _VERDICTS:
        if score >= threshold:
            return emoji, text
    return "🔴", "不合格"


def _limit_points(
    praise: list[str], suggestions: list[str]
) -> tuple[list[str], list[str]]:
    """两类要点合计不超过 MAX_TOTAL_POINTS 条，优先保留亮点。"""
    praise = praise[:MAX_POINTS]
    suggestions = suggestions[:MAX_POINTS]
    overflow = len(praise) + len(suggestions) - MAX_TOTAL_POINTS
    if overflow > 0:
        suggestions = suggestions[: max(0, len(suggestions) - overflow)]
    return praise, suggestions


def _paired_bullets(praise: list[str], suggestions: list[str]) -> list[str]:
    """亮点/建议逐行配对，模仿两列表格的行；某一列空了补占位行。

    用 `> * ` 引用式列表，让整块要点在卡片里成段落缩进显示。
    """
    rows: list[str] = []
    for index in range(max(len(praise), len(suggestions))):
        if index < len(praise):
            rows.append(f"> * {praise[index]}")
        if index < len(suggestions):
            rows.append(f"> * {suggestions[index]}")

    # 占位放在对应一边的边界上，别插到真实条目前面打乱配对
    if not praise:
        rows.insert(0, "> * 本次变更未发现明显亮点")
    if not suggestions:
        rows.append("> * 暂无")
    return rows


def render_notification(
    summary: ReviewSummary,
    meta: list[str],
    commit_url: str = "",
    max_chars: int = MAX_CHARS,
) -> str:
    """渲染成钉钉 markdown 卡片。

    meta 是项目/分支/提交等信息行；commit_url 为空时不渲染链接行。
    """
    emoji, verdict = _verdict(summary.score)
    score = "—" if summary.score is None else str(summary.score)

    lines = [f"### 🛡️ AI 代码审查报告 · {emoji} {verdict}", "", *meta, ""]

    # 亮点 / 建议：问题明细含大量路径和代码，不上卡片，只留这两类结论
    praise, suggestions = _limit_points(summary.praise, summary.suggestions)
    lines.append("**亮点 / 建议**")
    lines += _paired_bullets(praise, suggestions)

    # 一句话总结直接用评分理由，不再额外生成
    if summary.score_reason:
        lines += ["", f"{summary.score_reason}"]

    lines += ["", f"**评分**：**{score} / 100**"]

    if summary.fallback:
        lines += ["", "#### 📄 报告原文", _truncate(summary.fallback, 600)]

    if commit_url:
        lines += ["", f"🔗 [查看本次提交以及完整报告]({commit_url})"]

    return _truncate("\n".join(lines), max_chars)


def build_notification(markdown: str, meta: list[str], commit_url: str = "") -> str:
    """便捷入口：报告 → 钉钉卡片文本。"""
    return render_notification(summarize(markdown), meta, commit_url=commit_url)


def _truncate(text: str, max_chars: int) -> str:
    """按整行截断，避免把标题/列表项切成半句。"""
    if len(text) <= max_chars:
        return text

    marker = "\n> …内容过长，已截断"
    budget = max_chars - len(marker)
    kept: list[str] = []
    used = 0
    for line in text.splitlines():
        if used + len(line) + 1 > budget:
            break
        kept.append(line)
        used += len(line) + 1
    return "\n".join(kept).rstrip() + marker


__all__ = [
    "ReviewSummary",
    "summarize",
    "render_notification",
    "build_notification",
]
