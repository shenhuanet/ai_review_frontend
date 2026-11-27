"""管理后台 JSON API：项目注册表、webhook 注册、全局配置。

全部路由都挂在 `require_admin` 下（login/logout 在 auth.py 里，单独一组）。
handler 一律用同步 `def`，让 python-gitlab 的阻塞调用走 FastAPI 线程池。
"""

import logging
import urllib.parse
from datetime import datetime, timezone

import gitlab

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from app.api.auth import require_admin
from app.core.config import settings
from app.core.project_store import (
    delete_project,
    find_by_path,
    get_project,
    list_projects,
    new_record,
    upsert_project,
)
from app.core.settings_store import (
    EDITABLE_PATHS,
    effective,
    is_mask,
    public_view,
    reset_keys,
    update_global,
)
from app.services.gitlab import GitLabClient

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/api", tags=["admin"], dependencies=[Depends(require_admin)])

# 推荐在 GitLab 侧勾选的事件
RECOMMENDED_EVENTS = ("Push events", "Merge request events")


# --------------------------------------------------------------------------- 模型


class ProjectIn(BaseModel):
    path_with_namespace: str
    enabled: bool = True
    # 项目级钉钉覆盖；为空表示继承全局
    dingtalk: dict | None = None
    # 添加时顺带把 webhook 写进 GitLab
    register_hook: bool = True


class ProjectPatch(BaseModel):
    enabled: bool | None = None
    name: str | None = None
    dingtalk: dict | None = None


class SettingsPatch(BaseModel):
    """部分更新；`reset` 里的路径会被删除，从而回落到环境变量。"""

    llm: dict | None = None
    dingtalk: dict | None = None
    gitlab_webhook_secret: str | None = None
    public_base_url: str | None = None
    push_comment_enabled: bool | None = None
    reset: list[str] | None = None


# --------------------------------------------------------------------------- 项目


@router.get("/projects")
def get_projects() -> dict:
    return {"status": "ok", "projects": list_projects()}


@router.get("/projects/{project_id}")
def get_project_detail(project_id: int) -> dict:
    record = get_project(project_id)
    if record is None:
        raise HTTPException(status_code=404, detail="项目未注册")
    return {"status": "ok", "project": record}


@router.post("/projects")
def create_project(body: ProjectIn, request: Request) -> dict:
    path = body.path_with_namespace.strip().strip("/")
    if not path or "/" not in path:
        raise HTTPException(status_code=400, detail="请填写 group/project 形式的完整路径")
    if find_by_path(path) is not None:
        raise HTTPException(status_code=409, detail="该项目已注册")

    try:
        info = GitLabClient().resolve_project(path)
    except gitlab.exceptions.GitlabGetError:
        raise HTTPException(status_code=400, detail="GitLab 上找不到该项目，或令牌无权访问")
    except gitlab.exceptions.GitlabError as exc:
        raise HTTPException(status_code=502, detail=f"GitLab 请求失败: {_safe(exc)}")

    if get_project(info["id"]) is not None:
        raise HTTPException(status_code=409, detail="该项目已注册")

    record = new_record(info["id"], info["path_with_namespace"], info["name"], body.enabled)
    if body.dingtalk is not None:
        record["dingtalk"] = _clean_dingtalk(body.dingtalk)
    record = upsert_project(record)

    # webhook 注册失败不阻断创建 —— 项目已在库里，页面上可单独重试
    hook_error = ""
    if body.register_hook:
        hook_error = _try_register_hook(record, request)

    logger.info("注册项目: %s (id=%s)", record["path_with_namespace"], record["id"])
    return {"status": "ok", "project": record, "hook_error": hook_error}


@router.get("/gitlab/projects")
def search_gitlab_projects(q: str = Query("", max_length=100)) -> dict:
    """按关键字搜索 GitLab 项目，供「添加项目」弹窗选择。

    `q` 为空返回最近活跃的项目，当作默认建议列表。已在库的项目打 `registered` 标，
    前端据此禁用，避免用户选了才报 409。
    """
    try:
        found = GitLabClient().search_projects(q.strip())
    except gitlab.exceptions.GitlabGetError:
        raise HTTPException(status_code=400, detail="GitLab 拒绝了搜索请求，请检查令牌权限")
    except gitlab.exceptions.GitlabError as exc:
        raise HTTPException(status_code=502, detail=f"GitLab 请求失败: {_safe(exc)}")

    for item in found:
        item["registered"] = find_by_path(item["path_with_namespace"]) is not None
    return {"status": "ok", "projects": found}


@router.put("/projects/{project_id}")
def update_project(project_id: int, body: ProjectPatch) -> dict:
    record = get_project(project_id)
    if record is None:
        raise HTTPException(status_code=404, detail="项目未注册")

    if body.enabled is not None:
        record["enabled"] = body.enabled
    if body.name is not None:
        record["name"] = body.name.strip()
    if body.dingtalk is not None:
        record["dingtalk"] = _clean_dingtalk(body.dingtalk, record.get("dingtalk"))

    return {"status": "ok", "project": upsert_project(record)}


@router.delete("/projects/{project_id}")
def remove_project(project_id: int, request: Request, delete_hook: bool = False) -> dict:
    record = delete_project(project_id)
    if record is None:
        raise HTTPException(status_code=404, detail="项目未注册")

    removed_hook = None
    if delete_hook:
        removed_hook = _try_delete_hook(project_id, _webhook_url(request))

    logger.info("删除项目: id=%s hook=%s", project_id, removed_hook)
    return {"status": "ok", "hook_removed": removed_hook}


@router.post("/projects/{project_id}/hook")
def register_hook(project_id: int, request: Request) -> dict:
    record = get_project(project_id)
    if record is None:
        raise HTTPException(status_code=404, detail="项目未注册")

    hook = _do_register_hook(record, request)
    logger.info(
        "项目 %s webhook 已%s: %s",
        project_id,
        "更新" if hook["updated"] else "创建",
        record["hook"]["url"],
    )
    return {"status": "ok", "hook": hook}


@router.delete("/projects/{project_id}/hook")
def unregister_hook(project_id: int, request: Request) -> dict:
    record = get_project(project_id)
    if record is None:
        raise HTTPException(status_code=404, detail="项目未注册")

    try:
        removed = GitLabClient().delete_project_hook(project_id, _webhook_url(request))
    except gitlab.exceptions.GitlabError as exc:
        raise HTTPException(status_code=502, detail=f"GitLab 请求失败: {_safe(exc)}")

    record["hook"] = {}
    upsert_project(record)
    return {"status": "ok", "hook_removed": removed}


# --------------------------------------------------------------------------- 配置


@router.get("/settings")
def get_settings() -> dict:
    """页面用的配置视图；`env` 是只能在 .env 里改的只读项（不回显任何 token）。"""
    return {"status": "ok", "settings": public_view(), "env": _env_info()}


@router.put("/settings")
def put_settings(body: SettingsPatch, request: Request) -> dict:
    patch: dict = {}
    for key in ("llm", "dingtalk"):
        value = getattr(body, key)
        if value:
            cleaned = {k: v for k, v in value.items() if v is not None}
            if cleaned:
                patch[key] = cleaned
    # 直通字段：None 表示不改，False / "" 都是显式覆盖，所以用 is not None 判断
    for key in ("gitlab_webhook_secret", "push_comment_enabled"):
        value = getattr(body, key)
        if value is not None:
            patch[key] = value
    # 服务地址额外做校验：不校验格式、也不拦空串的话，空串会以「显式覆盖」写进 Redis，
    # 把 .env 的 PUBLIC_BASE_URL 永久盖掉，同时触发一轮全量 webhook 迁移到内网地址
    if body.public_base_url is not None:
        patch["public_base_url"] = _clean_public_base_url(body.public_base_url)

    _reject_masked(patch)
    if patch:
        update_global(patch)
    if body.reset:
        # reset 是用户可控的字符串列表，不设白名单就能删掉配置视图之外的键 ——
        # 比如 admin_password_hash，删了之后只能靠 .env 引导密码进来
        unknown = [path for path in body.reset if path not in EDITABLE_PATHS]
        if unknown:
            raise HTTPException(
                status_code=400, detail=f"不可重置的字段: {', '.join(unknown)}"
            )
        reset_keys(body.reset)

    # 点「服务地址」的保存 = 全量同步一次 webhook：地址变了要迁，没注册上的也顺带补。
    # 已经指向新地址的项目会被跳过，不产生 GitLab 调用。
    hook_sync = None
    if body.public_base_url is not None:
        hook_sync = _reroute_hooks(_webhook_url(request))

    return {"status": "ok", "settings": public_view(), "hook_sync": hook_sync}


@router.get("/webhook-info")
def webhook_info(request: Request) -> dict:
    """给页面展示：把这段贴到 GitLab，或用「注册 Webhook」自动写。"""
    return {
        "status": "ok",
        "url": _webhook_url(request),
        "secret": effective().gitlab_webhook_secret,
        "events": list(RECOMMENDED_EVENTS),
    }


# --------------------------------------------------------------------------- 内部


def _env_info() -> dict:
    """改这些要动 .env 并重启容器，页面只展示，不给改。"""
    return {
        "gitlab_url": settings.gitlab_url,
        "repo_base_dir": settings.repo_base_dir,
        "review_max_tokens": settings.review_max_tokens,
        "review_max_diff_chars": settings.review_max_diff_chars,
        "llm_timeout": settings.llm_timeout,
    }


def _webhook_url(request: Request) -> str:
    base = effective().public_base_url.strip() or str(request.base_url).rstrip("/")
    return f"{base.rstrip('/')}/webhook"


def _clean_public_base_url(raw: str) -> str:
    """校验并归一化服务地址，非法输入抛 400。

    空串必须挡下：`_merge` 的规则是「空串也算显式覆盖」，一个空保存就会把
    `.env` 的 PUBLIC_BASE_URL 永久盖掉，页面上还看不出原因（来源标注变 redis、
    值却是空）。想回到环境变量得走 `reset`。

    只允许 http(s) 且必须带主机名。路径前缀是允许的（反代挂在子路径下的场景），
    但结尾的 `/webhook` 要拦 —— `_webhook_url()` 会自己拼上，配置里带了就双写。
    """
    value = (raw or "").strip().rstrip("/")
    if not value:
        raise HTTPException(status_code=400, detail="服务地址不能为空")

    parts = urllib.parse.urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise HTTPException(
            status_code=400,
            detail="服务地址要以 http:// 或 https:// 开头，例如 http://<主机IP>:5107",
        )
    if parts.path.rstrip("/").endswith("/webhook"):
        raise HTTPException(
            status_code=400, detail="服务地址不要带 /webhook 后缀，代码会自动拼上"
        )
    return value


def _clean_dingtalk(raw: dict, existing: dict | None = None) -> dict:
    """项目级钉钉覆盖：只留 webhook/secret，空 webhook 表示继承全局。

    `raw` 里没带 `secret` 键时沿用 `existing` 的值 —— 页面上的 secret 是掩码，
    回传不了原文，不这么处理的话「只改 webhook」会把已存的 secret 抹掉。
    显式传 `"secret": ""` 才是清除。
    """
    webhook = str(raw.get("webhook") or "").strip()
    if raw.get("secret") is None:
        secret = str((existing or {}).get("secret") or "")
    else:
        secret = str(raw["secret"]).strip()

    values = {"webhook": webhook, "secret": secret}
    _reject_masked({"dingtalk": values})
    return values


def _reject_masked(patch: dict) -> None:
    """挡掉把掩码原样回传的提交，否则会把真密钥覆盖成 `sk-a••••1234`。"""
    for path, value in _walk(patch):
        if is_mask(str(value)):
            raise HTTPException(
                status_code=400, detail=f"{path} 提交的是掩码，请填写真实值或留空"
            )


def _walk(node, prefix: str = ""):
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _walk(value, f"{prefix}{key}.")
    else:
        yield prefix.rstrip("."), node


def _do_register_hook(record: dict, request: Request) -> dict:
    """注册/更新 GitLab webhook 并把结果写回项目记录；失败抛 HTTPException。"""
    token = effective().gitlab_webhook_secret
    if not token:
        raise HTTPException(status_code=400, detail="尚未配置 gitlab_webhook_secret")

    url = _webhook_url(request)
    try:
        hook = GitLabClient().ensure_project_hook(record["id"], url, token)
    except gitlab.exceptions.GitlabGetError:
        raise HTTPException(status_code=400, detail="GitLab 上找不到该项目，或令牌无权访问")
    except gitlab.exceptions.GitlabError as exc:
        raise HTTPException(status_code=502, detail=f"GitLab 请求失败: {_safe(exc)}")

    record["hook"] = {"id": hook["id"], "url": hook["url"], "configured_at": _now()}
    upsert_project(record)
    return hook


def _reroute_hooks(new_url: str) -> dict:
    """服务地址变了，把**所有**已登记项目的 GitLab webhook 同步到新回调地址。

    这是全站唯一的 webhook 注册入口（卡片上的按钮已去掉），所以没注册过的项目
    也一并补上 —— 否则添加时注册失败的（比如令牌权限不够）就再没机会补。
    先删旧地址那条再建新的：`ensure_project_hook` 按 URL 匹配，不删的话
    GitLab 侧会同时留着新旧两条，旧的那条一直打不通。
    """
    token = effective().gitlab_webhook_secret
    records = list_projects()
    result = {"updated": 0, "failed": 0, "skipped": 0, "total": len(records)}

    if not records:
        return result
    if not token:
        result["failed"] = len(records)
        logger.warning("服务地址变更后无法同步 webhook：未配置 gitlab_webhook_secret")
        return result

    client = GitLabClient()
    for record in records:
        old_url = (record.get("hook") or {}).get("url")
        if old_url == new_url:
            result["skipped"] += 1
            continue
        try:
            if old_url:
                client.delete_project_hook(record["id"], old_url)
            hook = client.ensure_project_hook(record["id"], new_url, token)
            record["hook"] = {"id": hook["id"], "url": hook["url"], "configured_at": _now()}
            upsert_project(record)
            result["updated"] += 1
        except Exception:
            # 单个项目失败不影响其余项目，也不回滚服务地址
            logger.exception("同步 webhook 失败: project=%s", record.get("id"))
            result["failed"] += 1

    logger.info(
        "服务地址变更: webhook 同步 %s/%s 成功, %s 失败, %s 无需变更",
        result["updated"], result["total"], result["failed"], result["skipped"],
    )
    return result


def _try_register_hook(record: dict, request: Request) -> str:
    """添加项目时的「尽力而为」注册：失败只记日志并回一句提示，不阻断创建。"""
    try:
        _do_register_hook(record, request)
    except HTTPException as exc:
        logger.warning("项目 %s 自动注册 webhook 失败: %s", record.get("id"), exc.detail)
        return str(exc.detail)
    except Exception:
        logger.exception("项目 %s 自动注册 webhook 异常", record.get("id"))
        return "webhook 注册异常，请稍后在卡片上重试"
    return ""


def _try_delete_hook(project_id: int, url: str) -> int | None:
    """删项目时顺带清理 GitLab 侧 hook；失败只记日志，不阻断删除。"""
    try:
        return GitLabClient().delete_project_hook(project_id, url)
    except Exception:
        logger.exception("清理 GitLab hook 失败: project=%s", project_id)
        return None


def _safe(exc: Exception) -> str:
    """GitLab 异常信息，绝不带 token。"""
    return str(getattr(exc, "error_message", None) or exc)[:200]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
