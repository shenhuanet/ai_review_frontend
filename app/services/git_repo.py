import subprocess
import urllib.parse
from pathlib import Path

_SCHEMES = ("https://", "http://")


def build_clone_url(base_url: str, token: str, path_with_namespace: str) -> str:
    """把 GitLab 项目路径拼成带 token 的 https 克隆地址。"""
    base = base_url.rstrip("/")
    for scheme in _SCHEMES:
        if not base.startswith(scheme):
            continue
        # token 必须转义：含 `@` `/` `:` 等字符的 token 直接拼进去会把 URL 拆坏，
        # 报出来的错还只是「认证失败」，很难定位
        credentials = urllib.parse.quote(token, safe="")
        return f"{scheme}oauth2:{credentials}@{base[len(scheme):]}/{path_with_namespace}.git"
    # 没有 scheme 时无处注入凭据。与其拼出一个注定 clone 失败的地址让后续报
    # 一堆难懂的 git 错误，不如在这里直接说清楚。
    raise ValueError(f"GITLAB_URL 缺少 http(s):// 前缀: {base_url}")


def build_commit_url(base_url: str, path_with_namespace: str, sha: str) -> str:
    """拼一个可点开的 GitLab commit 链接（不带 token，给通知里用）。"""
    if not sha:
        return ""
    return f"{base_url.rstrip('/')}/{path_with_namespace}/-/commit/{sha}"


class GitRepository:
    """本地仓库的同步与 diff，屏蔽 git 子进程细节。"""

    def __init__(self, path: Path | str, clone_url: str):
        self.path = Path(path)
        self.clone_url = clone_url

    def sync(self, depth: int | None = None) -> None:
        """仓库不存在则 clone（可选浅克隆），存在则 fetch。

        `depth` 只在首次 clone 生效。复用已有仓库时若发现它是浅仓库，就补一次
        unshallow —— 三点 diff（`A...B`）要用 merge base，分支点一旦落在浅克隆
        边界之外，git 会直接报 "no merge base" 让整个审查失败。
        """
        if self.path.exists():
            args = ["fetch"]
            if self._is_shallow():
                args.append("--unshallow")
            args += ["origin"]
            self._run(args, cwd=self.path)
            return

        self.path.parent.mkdir(parents=True, exist_ok=True)
        args = ["clone"]
        if depth:
            args += ["--depth", str(depth)]
        args += [self.clone_url, str(self.path)]
        self._run(args, cwd=None)

    def diff(self, *revs: str) -> str:
        """例：`diff("origin/main...origin/feat")` 或 `diff(before, after)`。"""
        return self._run(["diff", *revs], cwd=self.path)

    def has_commit(self, rev: str) -> bool:
        """某个 commit 是否在本地仓库里。force push 会把旧的 before 冲掉。"""
        if not rev:
            return False
        try:
            self._run(["cat-file", "-e", f"{rev}^{{commit}}"], cwd=self.path)
        except subprocess.CalledProcessError:
            return False
        return True

    def commit_patch(self, rev: str) -> str:
        """单个 commit 自身的补丁（根提交也适用），用作 diff 的兜底。"""
        return self._run(["show", "--format=", "--patch", rev], cwd=self.path)

    def _is_shallow(self) -> bool:
        out = self._run(["rev-parse", "--is-shallow-repository"], cwd=self.path)
        return out.strip() == "true"

    @staticmethod
    def _run(args: list[str], cwd: Path | None) -> str:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            # 必须显式 UTF-8：Windows 本地默认编码是 cp936，解 UTF-8 的中文 diff
            # 会直接抛 UnicodeDecodeError（容器里是 UTF-8 才一直没暴露）
            encoding="utf-8",
            errors="replace",
            check=True,
        )
        return result.stdout
