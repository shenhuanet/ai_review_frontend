"""GitLab 项目注册表：管理后台写，webhook / worker 读。

键设计让 webhook 热路径只要一次 GET：payload 里带的是数字 `project.id`，
所以 `review:project:{id}` 直接命中，不用扫集合。
索引集合与 path 反查键只服务管理后台（列表、查重、删除清理）。
"""

import json
import logging
from datetime import datetime, timezone

from app.core.redis import get_redis

logger = logging.getLogger(__name__)

_INDEX = "review:projects:index"
_ITEM = "review:project:{project_id}"
_PATH = "review:project:path:{path}"


def _item_key(project_id: int) -> str:
    return _ITEM.format(project_id=project_id)


def _path_key(path: str) -> str:
    return _PATH.format(path=path)


def get_project(project_id: int) -> dict | None:
    """按数字 id 取项目记录；读失败返回 None（调用方按未注册处理）。"""
    try:
        raw = get_redis().get(_item_key(project_id))
    except Exception:
        logger.exception("项目读取失败: project=%s", project_id)
        return None
    return _loads(raw)


def find_by_path(path_with_namespace: str) -> dict | None:
    """按 group/proj 路径查项目，用于重复注册检测。"""
    try:
        project_id = get_redis().get(_path_key(path_with_namespace))
    except Exception:
        logger.exception("项目路径查询失败: path=%s", path_with_namespace)
        return None
    if not project_id:
        return None
    try:
        return get_project(int(project_id))
    except ValueError:
        return None


def list_projects() -> list[dict]:
    """列出全部项目，按路径排序。"""
    try:
        client = get_redis()
        ids = sorted(client.smembers(_INDEX), key=_as_int)
        if not ids:
            return []
        pipe = client.pipeline()
        for project_id in ids:
            pipe.get(_item_key(project_id))
        records = [_loads(raw) for raw in pipe.execute()]
    except Exception:
        logger.exception("项目列表读取失败")
        return []
    return sorted((r for r in records if r), key=lambda r: r.get("path_with_namespace", ""))


def upsert_project(record: dict) -> dict:
    """写入项目记录，并维护索引与 path 反查键。"""
    project_id = int(record["id"])
    path = record.get("path_with_namespace", "")
    record["updated_at"] = _now()
    record.setdefault("created_at", record["updated_at"])

    try:
        client = get_redis()
        # 项目在 GitLab 侧改过名时，旧的 path 反查键会一直留着：不仅白占内存，
        # 还会让 `group/old-name` 被 find_by_path 判成「已注册」，而那条记录其实
        # 指向同一个 id。写入新路径时顺手把旧键删掉。
        previous = _loads(client.get(_item_key(project_id)))
        stale_path = (previous or {}).get("path_with_namespace")

        pipe = client.pipeline()
        pipe.set(_item_key(project_id), json.dumps(record, ensure_ascii=False))
        pipe.sadd(_INDEX, project_id)
        if path:
            pipe.set(_path_key(path), project_id)
        if stale_path and stale_path != path:
            pipe.delete(_path_key(stale_path))
        pipe.execute()
    except Exception:
        logger.exception("项目写入失败: project=%s", project_id)
        raise
    return record


def delete_project(project_id: int) -> dict | None:
    """删除项目及其索引/反查键，返回被删的记录（用于清理 GitLab 侧 hook）。"""
    record = get_project(project_id)
    try:
        client = get_redis()
        pipe = client.pipeline()
        pipe.delete(_item_key(project_id))
        pipe.srem(_INDEX, project_id)
        if record and record.get("path_with_namespace"):
            pipe.delete(_path_key(record["path_with_namespace"]))
        pipe.execute()
        _purge_reports(client, project_id)
    except Exception:
        logger.exception("项目删除失败: project=%s", project_id)
        raise
    return record


def _purge_reports(client, project_id: int) -> None:
    """清掉该项目的审查报告存档。

    报告键带 TTL，不删最终也会自己过期，但每个 commit 一条、7 天窗口内累积会很可观。
    删除是低频管理操作，用 SCAN 而不是 KEYS。
    """
    try:
        for key in client.scan_iter(match=f"review:report:{project_id}:*", count=200):
            client.delete(key)
    except Exception:
        # 清理残留不该让「删除项目」失败
        logger.exception("清理审查报告存档失败: project=%s", project_id)


def is_allowed(project_id: int | None) -> tuple[bool, str]:
    """白名单判定：返回 (是否放行, 拒绝原因)。

    只有登记且启用的项目才放行，没有绕过开关。
    Redis 读失败时 `get_project` 返回 None，这里会按未注册拒绝 —— 宁可漏审，
    也不要在存储故障时失去准入控制。
    """
    if project_id is None:
        return False, "no project id"
    record = get_project(project_id)
    if record is None:
        return False, "project not registered"
    if not record.get("enabled", False):
        return False, "project disabled"
    return True, ""


def new_record(
    project_id: int,
    path_with_namespace: str,
    name: str = "",
    enabled: bool = True,
) -> dict:
    """构造一条新的项目记录，字段与后台页面一一对应。"""
    now = _now()
    return {
        "id": project_id,
        "path_with_namespace": path_with_namespace,
        "name": name or path_with_namespace.rsplit("/", 1)[-1],
        "enabled": enabled,
        # 空 webhook 表示继承全局钉钉配置
        "dingtalk": {"webhook": "", "secret": ""},
        "hook": {},
        "created_at": now,
        "updated_at": now,
    }


def _loads(raw) -> dict | None:
    if not raw:
        return None
    try:
        record = json.loads(raw)
    except ValueError:
        logger.warning("项目记录不是合法 JSON，已忽略")
        return None
    return record if isinstance(record, dict) else None


def _as_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


__all__ = [
    "delete_project",
    "find_by_path",
    "get_project",
    "is_allowed",
    "list_projects",
    "new_record",
    "upsert_project",
]
