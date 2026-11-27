from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # GitLab
    gitlab_url: str
    gitlab_token: str
    gitlab_webhook_secret: str
    # GitLab API 的 TLS 校验；内网自签证书填 false（Dockerfile 里 git 也关了校验）
    gitlab_ssl_verify: bool = True

    # LLM (DeepSeek)
    deepseek_api_key: str
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-flash"
    # 报告长度上限。推理型模型会先消耗 reasoning tokens，给得太小会导致 content 为空；
    # 8192 是 DeepSeek 系列的上限。
    review_max_tokens: int = 8192
    # 关闭推理链：审查只要结论，thinking 会吃光 max_tokens 使 content 为空
    review_disable_thinking: bool = True
    # 送审 diff 的字符上限。超长 diff 会打爆模型上下文，既拿不到结果又白烧 token
    review_max_diff_chars: int = 200_000
    # LLM 单次请求超时（秒）。openai SDK 默认 600s，配 solo worker 时一个卡住的
    # 请求会把整条队列堵死
    llm_timeout: float = 120.0
    # 完整报告的存档时长（秒，默认 7 天）
    review_report_ttl: int = 604800
    # 是否把完整报告回评到 push 的 commit 上（暂不启用）
    push_comment_enabled: bool = False

    # Redis
    redis_url: str = "redis://redis:6379/0"

    # 本地仓库工作目录
    repo_base_dir: str = "/data/repos"

    # 钉钉机器人（webhook 留空则关闭通知）
    dingtalk_webhook: str = ""
    dingtalk_secret: str = ""

    # 管理后台
    # 引导密码；配了就能登录，忘密码改这里重启即可（管理后台改的密码存 Redis）
    admin_password: str = ""
    # 会话 cookie 的签名密钥；留空则退回用 admin_password 签名
    admin_session_secret: str = ""
    # 会话有效期（秒，默认 12 小时）
    admin_session_ttl: int = 43200
    # 本服务对 GitLab 可见的地址，用于拼 webhook 回调 URL；留空则按请求推断
    public_base_url: str = ""


settings = Settings()
