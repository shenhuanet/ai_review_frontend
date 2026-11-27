from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse

from app.api.admin import router as admin_router
from app.api.auth import router as auth_router
from app.api.webhook import router as webhook_router

STATIC_DIR = Path(__file__).parent / "static"

app = FastAPI(title="AI Code Review", version="0.2.0")
app.include_router(webhook_router)  # /webhook —— 免鉴权，GitLab 调
app.include_router(auth_router)  # /admin/api/login|logout|session
app.include_router(admin_router)  # /admin/api/* —— router 级 require_admin


@app.get("/admin", include_in_schema=False)
def admin_page() -> FileResponse:
    """管理页。

    页面本身不鉴权 —— HTML 壳里没有任何机密，真正的门在 /admin/api/*。
    这样未登录也能拿到页面，由 JS 调 /admin/api/session 拿到 401 后弹登录层。
    """
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
def health():
    return {"status": "ok"}
