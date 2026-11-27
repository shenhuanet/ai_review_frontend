"""全局配置的存储与解析：Redis 优先，字段缺失时回落到环境变量。

为什么 `effective()` 故意不加缓存：API 与 worker 是两个独立进程，改完配置要让两边都
立刻看到，只能每次现读 Redis。一次 webhook / 一次审查多花一个 GET，可以忽略。
反过来，任何在这里加 `lru_cache` 的改动都会让「改完不重启不生效」这个老问题回来。

只读 Redis、不做写校验；写入口是 `update_global()` / `reset_keys()`，由管理后台调用。
"""

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from redis.exceptions import WatchError

from app.core.config import settings
from app.core.redis import get_redis

logger = logging.getLogger(__name__)

_KEY = "review:settings:global"

_MASK = "••••"
_MASK_EDGE = 4  # 掩码前后各保留几个字符
_MUTATE_RETRIES = 5  # 并发写冲突时的重试次数

# 可被管理后台编辑、且需要向页面展示的字段路径。
# 逗号分隔的路径指向嵌套文档，例如 "llm.api_key" → doc["llm"]["api_key"]。
EDITABLE_PATHS: tuple[str, ...] = (
    "llm.api_key",
    "llm.base_url",
    "llm.model",
    "dingtalk.webhook",
    "dingtalk.secret",
    "gitlab_webhook_secret",
    "public_base_url",
    "push_comment_enabled",
)

# 这些字段在 GET 里必须掩码；gitlab_webhook_secret 除外 —— 它就是要拿去填 GitLab 的
SECRET_PATHS: frozenset[str] = frozenset(
    {"llm.api_key", "dingtalk.secret"}
)


def _env_defaults() -> dict:
    """环境变量提供的兜底值，结构同全局文档。"""
    return {
        "llm": {
            "api_key": settings.deepseek_api_key,
            "base_url": settings.deepseek_base_url,
            "model": settings.deepseek_model,
        },
        "dingtalk": {
            "webhook": settings.dingtalk_webhook,
            "secret": settings.dingtalk_secret,
        },
        "gitlab_webhook_secret": settings.gitlab_webhook_secret,
        "public_base_url": settings.public_base_url,
        "push_comment_enabled": settings.push_comment_enabled,
    }


# --------------------------------------------------------------------------- 读写


def get_raw() -> dict:
    """Redis 里存的那份文档；读不到或出错返回 {}（调用方负责回落）。"""
    try:
        raw = get_redis().get(_KEY)
    except Exception:
        logger.exception("全局配置读取失败，回落到环境变量")
        return {}
    return _decode(raw)


def _decode(raw) -> dict:
    if not raw:
        return {}
    try:
        doc = json.loads(raw)
    except ValueError:
        logger.exception("全局配置不是合法 JSON，回落到环境变量")
        return {}
    return doc if isinstance(doc, dict) else {}


def get_global() -> dict:
    """Redis 覆盖环境变量后的完整文档。字段「存在即生效」，空串也算显式覆盖。"""
    return _merge(_env_defaults(), get_raw())


def update_global(patch: dict) -> dict:
    """把 patch 深合并进 Redis 文档并落盘，返回合并后的 raw。"""
    return _mutate(lambda raw: _merge(raw, patch))


def reset_keys(paths: list[str]) -> dict:
    """把指定字段从 Redis 文档里删掉，使其重新回落到环境变量。"""

    def _strip(raw: dict) -> dict:
        out = dict(raw)
        for path in paths:
            _delete_path(out, path)
        return out

    return _mutate(_strip)


def _mutate(transform) -> dict:
    """在 WATCH 保护下做读-改-写。

    直接 `set(get_raw() | patch)` 是读-改-写三步，两个管理员同时保存不同字段会互相
    覆盖（后写的那份基于旧快照，把对方的改动抹掉）。WATCH 让并发写退化成重试。
    写入失败照旧往上抛：配置写入是管理操作，不能静默。
    """
    client = get_redis()
    for _ in range(_MUTATE_RETRIES):
        with client.pipeline() as pipe:
            try:
                pipe.watch(_KEY)
                out = transform(_decode(pipe.get(_KEY)))
                out["updated_at"] = _now()
                pipe.multi()
                pipe.set(_KEY, json.dumps(out, ensure_ascii=False))
                pipe.execute()
                return out
            except WatchError:
                # 别人抢先改了，重新读一遍再来
                continue
    raise RuntimeError("全局配置并发更新冲突，请重试")


# --------------------------------------------------------------------------- 解析


@dataclass(frozen=True)
class EffectiveSettings:
    """一次调用期间生效的配置快照。字段固定，避免各模块各读各的。"""

    deepseek_api_key: str
    deepseek_base_url: str
    deepseek_model: str
    review_max_tokens: int
    review_disable_thinking: bool
    review_max_diff_chars: int
    llm_timeout: float
    dingtalk_webhook: str
    dingtalk_secret: str
    gitlab_webhook_secret: str
    public_base_url: str
    push_comment_enabled: bool


def effective() -> EffectiveSettings:
    """当前生效配置。**不要加缓存** —— 见模块 docstring。"""
    doc = get_global()
    llm = doc.get("llm") or {}
    dingtalk = doc.get("dingtalk") or {}
    return EffectiveSettings(
        deepseek_api_key=llm.get("api_key", ""),
        deepseek_base_url=llm.get("base_url", settings.deepseek_base_url),
        deepseek_model=llm.get("model", settings.deepseek_model),
        # 以下几项不进管理后台，仍以环境变量为准
        review_max_tokens=settings.review_max_tokens,
        review_disable_thinking=settings.review_disable_thinking,
        review_max_diff_chars=settings.review_max_diff_chars,
        llm_timeout=settings.llm_timeout,
        dingtalk_webhook=dingtalk.get("webhook", ""),
        dingtalk_secret=dingtalk.get("secret", ""),
        gitlab_webhook_secret=doc.get("gitlab_webhook_secret", ""),
        public_base_url=doc.get("public_base_url", ""),
        push_comment_enabled=bool(
            doc.get("push_comment_enabled", settings.push_comment_enabled)
        ),
    )


def resolve_dingtalk(project: dict | None) -> tuple[str, str]:
    """钉钉目标：项目覆盖优先，否则用全局。返回 (webhook, secret)。"""
    override = (project or {}).get("dingtalk") or {}
    if override.get("webhook"):
        return override["webhook"], override.get("secret", "")
    eff = effective()
    return eff.dingtalk_webhook, eff.dingtalk_secret


# --------------------------------------------------------------------------- 展示


def mask(value: str) -> str:
    """把密钥变成 `sk-a••••0062` 形式；太短就整体掩掉。"""
    if not value:
        return ""
    if len(value) <= _MASK_EDGE * 2:
        return _MASK
    return f"{value[:_MASK_EDGE]}{_MASK}{value[-_MASK_EDGE:]}"


def is_mask(value: str) -> bool:
    """判断一个值是不是掩码 —— 前端误把掩码回传时用它拦下。"""
    return _MASK in (value or "")


def field_sources() -> dict[str, str]:
    """每个字段当前值来自 redis 还是 env，供页面打标。"""
    raw = get_raw()
    sources: dict[str, str] = {}
    for path in EDITABLE_PATHS:
        sources[path] = "redis" if _has_path(raw, path) else "env"
    return sources


def public_view() -> dict:
    """GET /admin/api/settings 的响应体：掩码后的值 + 来源。"""
    doc = get_global()
    sources = field_sources()
    view: dict = {"llm": {}, "dingtalk": {}}
    for path in EDITABLE_PATHS:
        # 只有 None 才落成空串 —— 布尔项要为 False，不能塌成 ""
        value = _get_path(doc, path)
        if value is None:
            value = ""
        head, _, tail = path.partition(".")
        bucket = view[head] if tail else view
        key = tail or head
        if path in SECRET_PATHS:
            bucket[key] = {"value": mask(value), "set": bool(value)}
        else:
            bucket[key] = {"value": value, "set": bool(value)}
        bucket[key]["source"] = sources[path]
    return view


# --------------------------------------------------------------------------- 内部


def _merge(base: dict, patch: dict) -> dict:
    """深合并：patch 里出现的键（含空串、False、0）一律覆盖 base。"""
    out = dict(base)
    for key, value in (patch or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _path_parts(path: str) -> list[str]:
    return [part for part in path.split(".") if part]


def _get_path(doc: dict, path: str):
    node = doc
    for part in _path_parts(path):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _has_path(doc: dict, path: str) -> bool:
    node = doc
    for part in _path_parts(path):
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return True


def _delete_path(doc: dict, path: str) -> None:
    parts = _path_parts(path)
    if not parts:
        return
    node = doc
    for part in parts[:-1]:
        if not isinstance(node, dict) or part not in node:
            return
        node = node[part]
    if isinstance(node, dict):
        node.pop(parts[-1], None)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


__all__ = [
    "EDITABLE_PATHS",
    "SECRET_PATHS",
    "EffectiveSettings",
    "effective",
    "field_sources",
    "get_global",
    "get_raw",
    "is_mask",
    "mask",
    "public_view",
    "reset_keys",
    "resolve_dingtalk",
    "update_global",
]
