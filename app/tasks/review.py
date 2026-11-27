"""Celery 任务：只做流程编排，具体能力全部委托给 services / notify / core。"""

import logging
from pathlib import Path

from app.core.celery_app import celery_app
from app.core.config import settings
from app.core.project_store import get_project
from app.core.review_store import save_report
from app.core.settings_store import effective, resolve_dingtalk
from app.notify import build_notification, get_notifier
from app.services.git_repo import GitRepository, build_clone_url, build_commit_url
from app.services.gitlab import GitLabClient
from app.services.review import review_diff

logger = logging.getLogger(__name__)


def _repository(project_id: int, path_with_namespace: str) -> GitRepository:
    return GitRepository(
        Path(settings.repo_base_dir) / str(project_id),
        build_clone_url(settings.gitlab_url, settings.gitlab_token, path_with_namespace),
    )


def _load_project(project_id: int) -> dict | None:
    """任务开头复查项目是否仍然可审。

    webhook 入口已经查过白名单，这里再查一次是防御纵深：覆盖「入队之后、任务执行之前
    项目被停用或删除」的窗口。顺带拿到项目记录，后面解析钉钉目标要用。
    """
    record = get_project(project_id)
    if record is None or not record.get("enabled", False):
        return None
    return record


def _notify(
    title: str,
    meta: list[str],
    report: str,
    commit_url: str = "",
    project: dict | None = None,
) -> None:
    """把完整报告精简成卡片后推送；卡片同时打进日志（完整报告走 DEBUG）。"""
    notifier = get_notifier(*resolve_dingtalk(project))
    if not report.strip():
        card = "\n".join([f"### ⚠️ {title}", "", *meta, "",
                          "> LLM 未返回审查内容，请检查 REVIEW_MAX_TOKENS / 模型配置"])
        notifier.send(f"⚠️ {title}", card)
    else:
        card = build_notification(report, meta, commit_url=commit_url)
        notifier.send(title, card)

    logger.info("审查结果 [%s]\n%s", title, card)
    logger.debug("完整报告 [%s]\n%s", title, report)


@celery_app.task(bind=True, max_retries=2)
def review_merge_request(self, payload: dict):
    try:
        attrs = payload["object_attributes"]
        project = payload["project"]
        project_id = project["id"]
        mr_iid = attrs["iid"]
        source_branch = attrs["source_branch"]
        target_branch = attrs["target_branch"]
        project_path = project["path_with_namespace"]

        record = _load_project(project_id)
        if record is None:
            logger.info("项目 #%s 已停用或未注册，跳过 MR 审查", project_id)
            return {"status": "skipped", "reason": "project not registered or disabled"}

        # 1. 同步仓库并取 diff
        repo = _repository(project_id, project_path)
        repo.sync(depth=50)
        diff_text = repo.diff(f"origin/{target_branch}...origin/{source_branch}")

        if not diff_text.strip():
            return {"status": "empty_diff"}

        # 2. LLM 审查得到完整报告
        report = review_diff(diff_text)

        # 3. 完整报告存档，并回写 MR 评论
        sha = (attrs.get("last_commit") or {}).get("id", "")
        save_report(project_id, sha, report)

        if report.strip():
            GitLabClient().post_mr_comment(project_id, mr_iid, report)
        else:
            logger.warning("MR !%s 审查返回空内容，跳过评论", mr_iid)

        # 4. 精简后推送通知
        _notify(
            title=f"MR 审查 · {project_path} !{mr_iid}",
            meta=[
                f"**项目**：{project_path}",
                f"**分支**：{source_branch} → {target_branch}",
                f"**MR**：{attrs.get('url', '-')}",
            ],
            report=report,
            commit_url=build_commit_url(settings.gitlab_url, project_path, sha),
            project=record,
        )

        return {"status": "success", "mr_iid": mr_iid}

    except Exception as exc:
        raise self.retry(exc=exc, countdown=30)


@celery_app.task(bind=True, max_retries=2)
def review_push(self, payload: dict):
    try:
        project = payload["project"]
        project_id = project["id"]
        before = payload["before"]
        after = payload["after"]
        ref = payload.get("ref", "").replace("refs/heads/", "")
        project_path = project["path_with_namespace"]

        record = _load_project(project_id)
        if record is None:
            logger.info("项目 #%s 已停用或未注册，跳过 push 审查", project_id)
            return {"status": "skipped", "reason": "project not registered or disabled"}

        # 1. 同步仓库并取本次 push 的 diff
        repo = _repository(project_id, project_path)
        repo.sync()
        if repo.has_commit(before):
            diff_text = repo.diff(before, after)
        else:
            # force push 会把旧的 before 冲掉，`diff before after` 无从谈起（git 直接
            # 报错，重试三次还是同样的错）。退化成只看最后一个 commit。
            logger.warning("before 不在本地仓库，退化为单 commit diff: %s", before)
            diff_text = repo.commit_patch(after)

        if not diff_text.strip():
            return {"status": "empty_diff", "ref": ref}

        # 2. LLM 审查得到完整报告
        report = review_diff(diff_text)

        # 3. 完整报告存档；回评到 commit 由开关控制（默认关闭，可在后台改，立即生效）
        save_report(project_id, after, report)
        if effective().push_comment_enabled and report.strip():
            GitLabClient().post_commit_comment(project_id, after, report)

        # 4. 精简后推送通知
        _notify(
            title=f"代码审查 · {project_path.rsplit('/', 1)[-1]} · {ref}",
            meta=[
                f"**项目**：{project_path.rsplit('/', 1)[-1]}",
                f"",
                f"**分支**：{ref}",
                f"",
                f"**提交**：`{after[:8]}` · {payload.get('user_username', '-')}",
            ],
            report=report,
            commit_url=build_commit_url(settings.gitlab_url, project_path, after),
            project=record,
        )

        return {"status": "success", "ref": ref}

    except Exception as exc:
        raise self.retry(exc=exc, countdown=30)
