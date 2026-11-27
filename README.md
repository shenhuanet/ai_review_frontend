# AI Code Review

GitLab Webhook → Celery 异步审查 → 回写 PUSH/MR 评论 + 推送钉钉。
项目与配置（钉钉 / 模型）在 `/admin` 页面上管理，不用改 `.env`。

## 目录结构

```
app/
├── main.py                 # FastAPI 入口（/health、/webhook、/admin）
├── core/                   # 基础设施层
│   ├── config.py           # 环境变量配置（兜底值）
│   ├── celery_app.py       # Celery 实例
│   ├── redis.py            # 共享 Redis 连接
│   ├── dedup.py            # SHA 去重
│   ├── review_store.py     # 完整报告存档（供后续回评）
│   ├── settings_store.py   # 全局配置：Redis 优先，回落环境变量
│   └── project_store.py    # 项目注册表 + 白名单查询
├── api/                    # 接口层：鉴权 / 去重 / 入队
│   ├── webhook.py          # GitLab 回调入口
│   ├── auth.py             # 管理后台会话鉴权
│   └── admin.py            # 管理后台 JSON API
├── static/
│   └── index.html          # 单文件管理界面（内联 CSS/JS，无依赖）
├── services/               # 领域服务层：无框架依赖，可单测
│   ├── git_repo.py         # clone / fetch / diff
│   ├── gitlab.py           # GitLab API（MR 评论 / 回评 / webhook 注册）
│   └── review.py           # LLM 审查
├── notify/                 # 通知层：渠道可插拔
│   ├── base.py             # Notifier 抽象 + NullNotifier
│   ├── report.py           # 报告解析（summarize）+ 钉钉卡片渲染
│   ├── dingtalk.py         # 钉钉机器人
│   └── __init__.py         # get_notifier(webhook, secret) 工厂
└── tasks/                  # 编排层：Celery 任务
    └── review.py
```

依赖方向单向：`api / tasks → services / notify → core`。
换 LLM、换通知渠道、换去重存储都只动一层。

## 管理后台

打开 `http://<host>:5107/admin`，用 `ADMIN_PASSWORD` 登录。

主区是已上线项目的卡片墙，钉钉 / 模型 / Webhook / 环境变量收在右上角「全局设置」抽屉里：

| 区域 | 能做什么                                                                               |
| --- |----------------------------------------------------------------------------------------|
| 项目卡片 | 展示 / 启用停用 / 编辑 / 删除                                                          |
| 添加项目 | 弹窗里直接调 GitLab API 模糊搜索项目，勾选后可选自动注册 webhook                       |
| 全局设置 · Webhook | 展示回调地址、Secret Token（只读，带复制按钮）；Secret 由 `GITLAB_WEBHOOK_SECRET` 决定 |
| 全局设置 · 钉钉通知 | 全局 webhook + 加签 Secret；单个项目可覆盖成自己的群                                   |
| 全局设置 · 模型 | API Key / Base URL / Model                                                             |

**项目注册表就是白名单**：只有登记且启用的项目会被审查，其余直接 `ignored`。
升级到本版本后，**先把项目登记进去**，否则原来在审的项目会全部被拦下。没有绕过开关。

配置的读写规则：

- **Redis 优先，`.env` 兜底**：页面上写过的值存 Redis；没写过的字段回落到环境变量。
  页面上每个字段带 `env` / `redis` 来源标注。想回退成环境变量的值，删掉 Redis 里的对应字段即可。
- **改完不用重启**：模型 key / 模型名 / 钉钉目标 / webhook secret 改完，
  API 与 worker 下次操作就读到新值。原理是配置解析层 `core/settings_store.py::effective()`
  **故意不加缓存**，每个进程每次现读 Redis —— 所以别给它加 `lru_cache`。

以下配置只在 `.env` 里改，且**需要重启容器**才生效：
`REDIS_URL`（Celery broker 在 import 时绑定）、`GITLAB_URL`、`GITLAB_TOKEN`、
`REPO_BASE_DIR`、`REVIEW_MAX_TOKENS`。


## 环境变量

`cp .env.example .env` 拿到模板，每个变量都有注释。下表是同一份内容的速查。

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `GITLAB_URL` | 是 | GitLab 地址 |
| `GITLAB_TOKEN` | 是 | 访问令牌 |
| `GITLAB_WEBHOOK_SECRET` | 是 | Webhook 校验 token |
| `DEEPSEEK_API_KEY` | 是 | LLM Key |
| `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL` | 否 | 默认 `https://api.deepseek.com` / `deepseek-flash` |
| `REVIEW_MAX_TOKENS` | 否 | 默认 `8192`（DeepSeek 系列上限）。报告长度上限；推理型模型先烧 reasoning tokens，给小了会导致 LLM 返回空内容 |
| `REVIEW_DISABLE_THINKING` | 否 | 默认 `true`。关掉推理链，避免 `content` 被 reasoning 挤空 |
| `REVIEW_MAX_DIFF_CHARS` | 否 | 默认 `200000`。送审 diff 的字符上限，超出按整行截断并在报告里标注；`0` 表示不限制 |
| `LLM_TIMEOUT` | 否 | 默认 `120`（秒）。LLM 单次请求超时；worker 是单并发，卡死的请求会堵住整条队列 |
| `REDIS_URL` | 否 | 默认 `redis://redis:6379/0` |
| `REPO_BASE_DIR` | 否 | 本地仓库目录，默认 `/data/repos` |
| `DINGTALK_WEBHOOK` | 否 | 钉钉机器人 webhook，**留空则关闭推送** |
| `DINGTALK_SECRET` | 否 | 钉钉加签密钥，安全设置选「加签」时必填 |
| `REVIEW_REPORT_TTL` | 否 | 完整报告存档时长（秒），默认 `604800`（7 天） |
| `PUSH_COMMENT_ENABLED` | 否 | 默认 `false`。开启后把完整报告回评到 push 的 commit 上。**可在后台「审查行为」里改，立即生效** |
| `GITLAB_SSL_VERIFY` | 否 | 默认 `true`。内网自签证书的 GitLab 需置 `false`，否则 API 调用会 TLS 失败 |
| `ADMIN_PASSWORD` | 是 | 管理后台登录密码，同时是「忘密码」的兜底入口（始终有效） |
| `ADMIN_SESSION_SECRET` | 否 | 会话 cookie 的签名密钥；留空则用 `ADMIN_PASSWORD` 签名 |
| `ADMIN_SESSION_TTL` | 否 | 会话有效期（秒），默认 `43200`（12 小时） |
| `PUBLIC_BASE_URL` | 否 | 本服务对 GitLab 可见的地址，用于拼 webhook 回调 URL；只填到 host[:port]，**不带 `/webhook`**（代码会拼）。留空按请求推断 |

> 上表中 `DEEPSEEK_*` / `DINGTALK_*` / `GITLAB_WEBHOOK_SECRET` / `PUBLIC_BASE_URL`
> 同时可以在 `/admin` 页面里改（存 Redis，优先于 `.env`）。

## 完整报告与精简摘要

一次审查产出两份东西：

| | 内容 | 去向 |
| --- | --- | --- |
| 完整报告 | LLM 原始 Markdown（含文件行号、修改建议） | MR 评论；push 走 `core/review_store.py` 按 `(project_id, sha)` 存 Redis |
| 精简摘要 | 亮点 + 建议 + 一句话总结 + 评分 + commit 链接 | 钉钉卡片 |

push 事件的完整报告默认**不**回评到 commit。开关在后台「全局设置 → 审查行为」里勾，
存 Redis、立即生效（worker 无需重启）；也可以在 `.env` 里设 `PUSH_COMMENT_ENABLED` 当兜底。
打开后 `services/gitlab.py::post_commit_comment` 会把存档里的原文贴到该 commit 下。
也可以随时用 `review_store.load_report(project_id, sha)` 取出来。

## 钉钉推送

1. 钉钉群 → 智能群助手 → 添加机器人 → 自定义（Webhook）。
2. 安全设置建议选 **加签**。
3. 机器人地址与密钥填到 `/admin` 的「钉钉通知」，保存即生效，不用重启；
   也可以走 `.env` 的 `DINGTALK_WEBHOOK` / `DINGTALK_SECRET`，那需要重启 worker。

单个项目如果在编辑页填了自己的钉钉目标，该项目就发到那个群，其余仍走全局。

卡片由 `notify/report.py` 渲染，版式为「标题 → 项目信息 → 亮点/建议 → 一句话总结 → 评分 → commit 链接」：

```
### 🛡️ AI 代码审查报告 · ✅ 优秀

**项目**：demo-project
**分支**：feature/example
**提交**：`1a2b3c4d` · developer

**亮点 / 建议**
> * 构造函数改用 super.key，符合新版规范，写法更简洁
> * setter 补上 int 类型，消除了隐式 dynamic

> 纯清理与类型补全，无逻辑风险

**评分**：**95 / 100**

> 🔗 [查看本次提交](https://git.example.com/group/proj/-/commit/1a2b3c4d…)

> 完整报告见 PUSH/MR 评论
```

`summarize()` 解析 LLM 报告为结构化的 `ReviewSummary`，`render_notification()` 渲染卡片；
两个函数都不依赖 IO，可单独测试。

约束：亮点/建议合计最多 **5 条**（LLM 按重要性排序，超出部分只进完整报告）、
**不出现文件路径和代码**（`_INLINE_CODE_RE` / `_FILE_REF_RE` / `_PATH_RE` 负责剥离，
剥完读不通的整条丢弃，避免留下半句话）、单条最多 60 字、整卡最多 1200 字并按整行截断。
亮点与建议逐行交替配对，用引用式列表（`> * `）表达，钉钉 markdown 不支持表格。
一句话总结直接复用 LLM 给的评分理由，不额外生成。问题明细不上卡片，留在完整报告里。
commit 链接由 `git_repo.build_commit_url()` 拼，取不到 sha 时不渲染该行。

LLM 没给评分时按问题数量兜底估算；报告结构完全没识别出来时不硬编分数，
显示「未评分」并把原文附在卡片末尾。

推送是旁路——钉钉发送失败只记日志，不影响审查任务结果。

## 部署

### 前提

新机器需要：Docker + Compose v2、能访问 GitLab 与 LLM、**GitLab 能反向访问到新机器**（webhook 是 GitLab 打过来的）。

### 首次部署

```bash
git clone <仓库地址> && cd ai_review_frontend
cp .env.example .env
```

填 `.env`。必填四项：`GITLAB_URL`、`GITLAB_TOKEN`、`GITLAB_WEBHOOK_SECRET`、`DEEPSEEK_API_KEY`；
不配 `ADMIN_PASSWORD` 则 `/admin` 拒绝登录。

`.env` 是密钥文件，**不要走 git / 聊天工具传输**，用 scp 或密码管理器。

```bash
docker compose up -d --build
docker compose ps                 # api / worker / redis / ngrok 四个都 Up
curl http://localhost:5107/health # {"status":"ok"}
```

端口映射在 `docker-compose.yml` 的 `5107:8000`，改端口只改左边。

### 换机器时的状态迁移

项目白名单、后台密码、全局配置**全在 Redis 里，不在代码里**。新机器 Redis 是空的
→ 白名单为空 → 所有仓库直接 `ignored`，一个都不审。二选一：

**A. 迁移 Redis**（保留全部配置与已注册项目）

```bash
# 旧机器
docker compose exec redis redis-cli SAVE
docker cp $(docker compose ps -q redis):/data/dump.rdb ./dump.rdb

# 新机器（先只起 redis，灌完数据再起其余）
docker compose up -d redis
docker cp ./dump.rdb $(docker compose ps -q redis):/data/dump.rdb
docker compose restart redis
docker compose up -d --build
```

`dump.rdb` 含模型 key、钉钉 secret、后台密码哈希，同样按密钥对待。

**B. 在新机器重建**：登录 `/admin`，填模型 key 与钉钉，再逐个「添加项目」。适合项目少或想借机换配置。

`repo_data`（`/data/repos`）**不用迁移** —— 本地仓库是纯缓存，首次触发审查会自动 clone。

### 换地址后必须重挂 Webhook

机器 IP 或域名变了，GitLab 侧旧 hook 全部指向老地址，会一直打不通。
登录后台 → 全局设置 → **服务地址**填 `http://<新机IP>:5107` → 保存。
这一步会触发 `_reroute_hooks`，把**所有已登记项目**的 webhook 全量迁到新地址
（先删旧再建新），页面会 toast「已同步 N 个项目」。

- 生产环境建议在 `.env` 里显式填 `PUBLIC_BASE_URL`，别依赖请求推断 —— 反代后面容易推错
- `GITLAB_WEBHOOK_SECRET` 要同时存在于 `.env`、Redis 和 GitLab hook 的 token 里，三者须一致
- 新机器端口要对 GitLab 开放（compose 绑的是 `0.0.0.0`）

### 部署后自检

```bash
curl -X POST http://<新机IP>:5107/webhook \
  -H "X-Gitlab-Token: <GITLAB_WEBHOOK_SECRET>" \
  -H "Content-Type: application/json" \
  -d '{"object_kind":"push","project":{"id":1},"commits":[]}'
```

返回 `{"status":"ignored",...}` 而不是 401 ⇒ 鉴权通了。再去 GitLab 某个已登记项目 push 一个
commit，`docker compose logs -f worker` 里应出现「送审 diff 长度: N 字符」，钉钉收到卡片。

### 裸机部署（不用 Docker）

需要 Python 3.11+、Redis、`git` 二进制（`services/git_repo.py` 直接调 git）。

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
```

两个进程，各起一个 systemd unit：

```bash
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
.venv/bin/celery -A app.core.celery_app worker --loglevel=INFO --pool=solo
```

两处差异：`REDIS_URL` 默认是 compose 服务名 `redis`，裸机要改成 `127.0.0.1`；
Dockerfile 里那行 `git config --system http.sslVerify false`（给内网自签证书用）要在裸机上手动补。

### 常见故障

| 现象 | 原因 |
| --- | --- |
| webhook 全部 401 | `GITLAB_WEBHOOK_SECRET` 为空，服务会直接拒绝所有请求 |
| 全部 `ignored / project not registered` | 新机器 Redis 是空的，白名单没迁 |
| 日志 `fatal: no merge base` | 浅克隆边界外；会自动 `--unshallow` 自愈，重试一次即好 |
| 改了 `GITLAB_URL` / `GITLAB_TOKEN` 不生效 | 这两项在 import 时绑定，必须重启 api 与 worker |
| 改了模型 / 钉钉配置不生效 | 不应该发生，先确认没给 `settings_store.effective()` 加缓存（见上文警告） |

worker 用 `--pool=solo`（单并发），审查任务重时会排队，日志可见。要提并发改成
`--pool=prefork --concurrency=N`，但 LLM 才是真瓶颈。

## 命令

```bash
docker compose down               # 停止
docker compose up -d --build      # 启动
```

```bash
docker compose logs -f worker     # 看审查日志
```
