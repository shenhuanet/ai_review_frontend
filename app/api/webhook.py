"""GitLab Webhook 入口：只负责鉴权、去重、入队，不含业务逻辑。"""

import secrets

from fastapi import APIRouter, Header, HTTPException, Request

from app.core.dedup import is_duplicate
from app.core.project_store import is_allowed
from app.core.settings_store import effective

router = APIRouter(tags=["webhook"])


@router.post("/webhook")
async def gitlab_webhook(
    request: Request,
    # 不写成 Header(...)：缺 header 时 FastAPI 会返回 422，这里统一成 401
    x_gitlab_token: str | None = Header(None),
):
    secret = effective().gitlab_webhook_secret
    # secret 为空必须直接拒 —— 否则 compare_digest("", "") 为真，空 token 就能打进来。
    # 常量时间比较防时序攻击；校验放在白名单之前，避免拿响应探测项目是否存在。
    if not secret or not x_gitlab_token or not secrets.compare_digest(x_gitlab_token, secret):
        raise HTTPException(status_code=401, detail="Invalid token")

    payload = await request.json()

    # 白名单：只有登记且启用的项目才审。返回 200 + ignored，GitLab 才不会当投递失败反复重试
    allowed, reason = is_allowed((payload.get("project") or {}).get("id"))
    if not allowed:
        return {"status": "ignored", "reason": reason}

    object_kind = payload.get("object_kind")

    if object_kind == "merge_request":
        return _handle_merge_request(payload)
    if object_kind == "push":
        return _handle_push(payload)

    return {"status": "ignored", "reason": f"unsupported object_kind={object_kind}"}


def _handle_merge_request(payload: dict) -> dict:
    # 延迟导入，避免 API 进程启动时就加载 celery / git 依赖
    from app.tasks.review import review_merge_request

    attrs = payload.get("object_attributes", {})
    action = attrs.get("action")
    if action not in ("open", "reopen", "update"):
        return {"status": "ignored", "type": "merge_request", "reason": f"action={action}"}

    sha = (attrs.get("last_commit") or {}).get("id")
    if not sha:
        return {"status": "ignored", "type": "merge_request", "reason": "no last_commit"}

    if is_duplicate("mr", sha):
        return {"status": "duplicate", "type": "merge_request", "sha": sha}

    review_merge_request.delay(payload)
    return {"status": "queued", "type": "merge_request", "sha": sha}


def _handle_push(payload: dict) -> dict:
    from app.tasks.review import review_push

    # 新建分支时 before 为全 0，跳过
    if payload.get("before", "") == "0" * 40:
        return {"status": "ignored", "type": "push", "reason": "new branch"}

    # 删除分支时 after 为全 0，跳过
    after = payload.get("after", "")
    if after == "0" * 40:
        return {"status": "ignored", "type": "push", "reason": "branch deleted"}

    if not payload.get("commits", []):
        return {"status": "ignored", "type": "push", "reason": "no commits"}

    # 用 after (最新 commit id) 去重，scope 与 MR 区分开
    if is_duplicate("push", after):
        return {"status": "duplicate", "type": "push", "sha": after}

    review_push.delay(payload)
    return {"status": "queued", "type": "push", "sha": after}
