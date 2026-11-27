import gitlab

from app.core.config import settings


class GitLabClient:
    def __init__(
        self,
        url: str | None = None,
        token: str | None = None,
        ssl_verify: bool | None = None,
    ):
        self.gl = gitlab.Gitlab(
            url or settings.gitlab_url,
            private_token=token or settings.gitlab_token,
            # 内网自签 GitLab 需 GITLAB_SSL_VERIFY=false，否则 API 调用会静默 TLS 失败
            ssl_verify=settings.gitlab_ssl_verify if ssl_verify is None else ssl_verify,
        )

    def post_mr_comment(self, project_id: int, mr_iid: int, body: str) -> None:
        project = self.gl.projects.get(project_id)
        mr = project.mergerequests.get(mr_iid)
        mr.notes.create({"body": body})

    def post_commit_comment(self, project_id: int, commit_sha: str, body: str) -> None:
        """把审查结果回评到某个 commit 上（push 事件用）。"""
        project = self.gl.projects.get(project_id)
        commit = project.commits.get(commit_sha)
        commit.comments.create({"note": body})

    # ---------------------------------------------------------------- 管理后台用

    def search_projects(self, query: str, per_page: int = 20) -> list[dict]:
        """按关键字模糊搜索当前令牌可见的项目，供管理后台的「添加项目」选择。

        `query` 为空时返回最近活跃的项目，当作默认建议列表。
        结果只取页面要展示的字段 —— 项目对象字段很多，全量回传没必要。
        """
        projects = self.gl.projects.list(
            search=query,
            simple=True,
            order_by="last_activity_at",
            sort="desc",
            per_page=per_page,
        )
        return [
            {
                "id": project.id,
                "name": project.name,
                "path_with_namespace": project.path_with_namespace,
                "description": getattr(project, "description", "") or "",
                "web_url": getattr(project, "web_url", "") or "",
            }
            for project in projects
        ]

    def resolve_project(self, path_with_namespace: str) -> dict:
        """按 `group/proj` 路径解析出数字 id / 名称。

        路径不存在或无权访问时抛 `GitlabGetError`，由调用方翻译成 400。
        """
        project = self.gl.projects.get(path_with_namespace)
        return {
            "id": project.id,
            "name": project.name,
            "path_with_namespace": project.path_with_namespace,
        }

    def ensure_project_hook(
        self,
        project_id: int,
        url: str,
        token: str,
        push_events: bool = True,
        merge_requests_events: bool = True,
        enable_ssl_verification: bool = False,
    ) -> dict:
        """给项目注册（或更新）webhook。

        按 `url` 匹配已有 hook —— 同一个回调地址只会存在一个 hook，
        重复点「注册」是更新而不是新建。
        """
        project = self.gl.projects.get(project_id)
        attrs = {
            "url": url,
            "token": token,
            "push_events": push_events,
            "merge_requests_events": merge_requests_events,
            "enable_ssl_verification": enable_ssl_verification,
        }

        for hook in project.hooks.list(iterator=True):
            if hook.url == url:
                for key, value in attrs.items():
                    setattr(hook, key, value)
                hook.save()
                return {"id": hook.id, "url": hook.url, "updated": True}

        created = project.hooks.create(attrs)
        return {"id": created.id, "url": created.url, "updated": False}

    def delete_project_hook(self, project_id: int, url: str) -> int | None:
        """删掉指向 `url` 的 hook，返回被删的 hook id；没有则返回 None。"""
        project = self.gl.projects.get(project_id)
        for hook in project.hooks.list(iterator=True):
            if hook.url == url:
                project.hooks.delete(hook.id)
                return hook.id
        return None
