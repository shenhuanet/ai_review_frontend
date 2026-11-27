import logging
from functools import lru_cache

from openai import OpenAI

from app.core.settings_store import EffectiveSettings, effective

logger = logging.getLogger(__name__)


@lru_cache(maxsize=8)
def _client(api_key: str, base_url: str, timeout: float) -> OpenAI:
    """按 (key, base_url, timeout) 缓存 client。

    必须按参数缓存而不是模块级单例：后台改完 key 后 worker 不重启也要用新值，
    新 key 就是新缓存键；maxsize 兜住旧的 key，不至于无限堆积。
    timeout 也一并进键，否则改完配置要等进程重启才生效。

    显式传 timeout：openai SDK 默认 600s，配 `--pool=solo` 的 worker 时，
    一个卡死的请求会把整条审查队列堵住。
    """
    return OpenAI(api_key=api_key, base_url=base_url, timeout=timeout)

SYSTEM_PROMPT = """
你是一名移动端组组长，擅长架构分析、逻辑优化、代码细节把控，并且你有资深代码审查经验。请对以下 Git diff 进行审查。

重点关注：潜在的 Bug 和逻辑错误、安全漏洞（注入/越权/敏感信息泄露）、性能问题、可维护性和代码风格。

请用中文输出 Markdown，**严格按以下顺序和标题**组织内容，不要增删标题：

#### ✅ 亮点
- 2-4 条。只写做得好的地方，口语化结论，每条不超过 40 字。用架构师口吻，可稍微解释原因。
- **不要出现文件路径、包名、代码片段、行号。**

#### 💡 建议
- 2-4 条。只写需要改进的地方，口语化结论，每条不超过 40 字。用架构师口吻，可稍微解释原因。
- **不要出现文件路径、包名、代码片段、行号。**

#### 🐞 主要问题与改进
- **表格形式，列标题：问题简述、严重等级（严重|一般|建议）、所属文件**

#### 🎯 分文件详述
- **按问题文件严重程度排序，建议前6个，没有也行**
1、文件名（文件路径）
```
具体文件问题代码块
```
问题描述和建议。

#### 📊 评分
**NN / 100**
一句话说明评分理由（不超过 60 字）

评分细节：功能正确性与健壮性 (45分)、安全性与潜在风险 (25分)、是否符合最佳实践 (20分)、性能与资源利用效率 (5分)、提交信息清晰性 (5分)
评分标准：90+ 优秀，80-89 良好，70-79 合格，60-69 待改进，60 以下不合格。

评分原则（重要）：
- 只评估本次改动本身的质量与风险，与改动大小、是否新增功能无关。
- 清理注释、补类型、格式化、小重构等不引入风险的改动，只要正确，就应给 90 分以上。
- 不要因为「改动太小」「没有实质性逻辑改进」而扣分；每一分扣减都必须对应具体的缺陷或隐患。
- 各维度只在该维度确有明确问题时才扣分，不要为了压低总分而找理由扣分。
- 提交信息按 commit message 本身判断，规范清晰即可满分，不要臆测。
某一段没有内容就写 `- 暂无`，但标题必须保留。"""


def _thinking_kwargs(cfg: EffectiveSettings) -> dict:
    """推理型模型先产出 reasoning_content 再产出 content。

    reasoning 会先耗尽 max_tokens，导致 content 为空（审查结果就是空的）。
    代码审查只需要结论，所以默认关掉推理链。
    """
    if not cfg.review_disable_thinking:
        return {}
    return {"extra_body": {"thinking": {"type": "disabled"}}}


def _cap_diff(diff_text: str, limit: int) -> tuple[str, bool]:
    """超长 diff 截断到 limit，返回 (文本, 是否截断)。

    不截断的话，巨型 push / 大重构会把几 MB 的 diff 直接送上去：模型超上下文报错，
    拿不到结果还白烧 token，重试三次还是错。截断至少能审到前一部分，并在报告里写明。
    按整行切，避免把某一行 diff 拦腰截断。
    """
    if limit <= 0 or len(diff_text) <= limit:
        return diff_text, False
    return diff_text[:limit].rsplit("\n", 1)[0] + "\n", True


def review_diff(diff_text: str) -> str:
    """调用 LLM 审查 diff，返回 Markdown 格式的完整报告；失败返回空串。

    模型/key 每次从配置库现取，后台改完无需重启 worker。
    """
    cfg = effective()
    diff_text, truncated = _cap_diff(diff_text, cfg.review_max_diff_chars)
    logger.info("送审 diff 长度: %d 字符%s", len(diff_text), "（已截断）" if truncated else "")

    response = _client(
        cfg.deepseek_api_key, cfg.deepseek_base_url, cfg.llm_timeout
    ).chat.completions.create(
        model=cfg.deepseek_model,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"```diff\n{diff_text}\n```"},
        ],
        temperature=0.2,
        max_tokens=cfg.review_max_tokens,
        **_thinking_kwargs(cfg),
    )

    choice = response.choices[0]
    report = (choice.message.content or "").strip()

    if not report:
        # 推理型模型（如 deepseek-flash）在 max_tokens 被 reasoning 耗尽时
        # 会返回 finish_reason=length 且 content 为空，reasoning_content 里才是思考过程，
        # 不能当审查结论用，所以直接判为失败。
        reasoning = getattr(choice.message, "reasoning_content", None) or ""
        logger.warning(
            "LLM 未返回审查内容: finish_reason=%s, reasoning_chars=%d, max_tokens=%d",
            choice.finish_reason,
            len(reasoning),
            cfg.review_max_tokens,
        )
        return ""

    if choice.finish_reason == "length":
        report += "\n\n> ⚠️ 输出被 max_tokens 截断，可能不完整"
    if truncated:
        report += "\n\n> ⚠️ diff 超出长度上限，仅审查了前一部分改动"

    return report
