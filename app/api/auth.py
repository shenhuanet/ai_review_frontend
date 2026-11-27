"""管理后台鉴权：HMAC 签名的会话 cookie。

不用 starlette 的 SessionMiddleware —— 它依赖 itsdangerous，本仓不引新依赖，
签名逻辑几十行就够了。

密码来源两个，任一匹配即可登录：
- 环境变量 `ADMIN_PASSWORD`：引导值，永远有效。忘密码就改 .env 重启，不会把自己锁死。
- Redis 里的 `admin_password_hash`：管理后台改密码时写入。
"""

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from app.core.config import settings
from app.core.redis import get_redis
from app.core.settings_store import get_raw, update_global

logger = logging.getLogger(__name__)

COOKIE_NAME = "admin_session"
_MAX_LOGIN_FAILS = 10
_FAIL_WINDOW = 300  # 秒
_PBKDF2_ROUNDS = 260_000

router = APIRouter(prefix="/admin/api", tags=["admin-auth"])


# --------------------------------------------------------------------------- 密码


def _hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${_PBKDF2_ROUNDS}${salt.hex()}${digest.hex()}"


def _check_hash(password: str, stored: str) -> bool:
    try:
        algo, rounds, salt_hex, digest_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(salt_hex), int(rounds)
        )
    except (ValueError, TypeError):
        logger.warning("密码哈希格式异常，已忽略")
        return False
    return secrets.compare_digest(digest.hex(), digest_hex)


def _stored_hash() -> str:
    value = get_raw().get("admin_password_hash")
    return value if isinstance(value, str) else ""


def _verify_password(password: str) -> bool:
    """环境变量密码与库里改过的密码，任一匹配即通过。"""
    if not password:
        return False
    stored = _stored_hash()
    if stored and _check_hash(password, stored):
        return True
    return bool(settings.admin_password) and secrets.compare_digest(
        password, settings.admin_password
    )


def _verifier() -> str:
    """当前密码材料的指纹。

    写进 cookie，每次请求重算 —— 改了密码指纹就变，所有在线会话立即失效，
    不需要维护吊销名单。
    """
    material = _stored_hash() or settings.admin_password or "no-password"
    return hashlib.sha256(material.encode()).hexdigest()[:16]


# --------------------------------------------------------------------------- cookie


def _signing_key() -> bytes:
    return (settings.admin_session_secret or settings.admin_password or "insecure").encode()


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64d(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def issue_token(ttl: int | None = None) -> str:
    ttl = settings.admin_session_ttl if ttl is None else ttl
    payload = {"u": "admin", "exp": int(time.time()) + ttl, "v": _verifier()}
    body = _b64e(json.dumps(payload, separators=(",", ":")).encode())
    signature = _b64e(hmac.new(_signing_key(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{signature}"


def verify_token(token: str) -> bool:
    try:
        body, signature = token.split(".", 1)
    except ValueError:
        return False

    expected = _b64e(hmac.new(_signing_key(), body.encode(), hashlib.sha256).digest())
    if not secrets.compare_digest(signature, expected):
        return False

    try:
        payload = json.loads(_b64d(body))
    except (ValueError, TypeError):
        return False
    if not isinstance(payload, dict) or payload.get("exp", 0) <= time.time():
        return False
    return secrets.compare_digest(str(payload.get("v", "")), _verifier())


def require_admin(request: Request) -> None:
    """受保护路由的依赖：cookie 无效直接 401，前端据此弹登录层。"""
    token = request.cookies.get(COOKIE_NAME, "")
    if not token or not verify_token(token):
        raise HTTPException(status_code=401, detail="未登录或会话已过期")


# --------------------------------------------------------------------------- 限流


def _client_ip(request: Request) -> str:
    """登录限流的来源标识。

    优先取 X-Forwarded-For 的第一跳。服务挂在反代后面时 request.client.host 是代理
    地址，所有用户共用同一个计数 —— 一个人失败十次就把所有人锁在门外。

    代价是 XFF 可伪造，所以这只是防暴力破解的减速带，不是安全边界；真正的门是
    PBKDF2 加迭代 + 会话指纹。部署时请确保反代覆盖（而不是追加）XFF。
    """
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if forwarded:
        return forwarded
    return request.client.host if request.client else "unknown"


def _fail_key(request: Request) -> str:
    return f"review:admin:login_fail:{_client_ip(request)}"


def _too_many_fails(request: Request) -> bool:
    try:
        raw = get_redis().get(_fail_key(request))
    except Exception:
        logger.exception("登录失败计数读取失败，放行本次")
        return False
    return bool(raw) and int(raw) >= _MAX_LOGIN_FAILS


def _record_fail(request: Request) -> None:
    try:
        client = get_redis()
        key = _fail_key(request)
        pipe = client.pipeline()
        pipe.incr(key)
        pipe.expire(key, _FAIL_WINDOW)
        pipe.execute()
    except Exception:
        logger.exception("登录失败计数写入失败")


def _clear_fails(request: Request) -> None:
    try:
        get_redis().delete(_fail_key(request))
    except Exception:
        logger.exception("登录失败计数清理失败")


# --------------------------------------------------------------------------- 路由


class LoginBody(BaseModel):
    password: str = ""


class PasswordBody(BaseModel):
    current: str = ""
    new: str = ""


@router.get("/session")
def session(_: None = Depends(require_admin)) -> dict:
    return {"status": "ok", "authenticated": True}


@router.post("/login")
def login(body: LoginBody, request: Request, response: Response) -> dict:
    if not settings.admin_password and not _stored_hash():
        raise HTTPException(
            status_code=503, detail="未配置 ADMIN_PASSWORD，管理后台不可登录"
        )
    if _too_many_fails(request):
        raise HTTPException(status_code=429, detail="登录失败次数过多，请稍后再试")

    if not _verify_password(body.password):
        _record_fail(request)
        logger.warning("管理后台登录失败: host=%s", _client_ip(request))
        raise HTTPException(status_code=401, detail="密码错误")

    _clear_fails(request)
    response.set_cookie(
        COOKIE_NAME,
        issue_token(),
        max_age=settings.admin_session_ttl,
        httponly=True,
        samesite="lax",
        # 没有 TLS，设 secure=True 会让 cookie 根本发不出去；如实记录为已知限制
        secure=False,
        path="/",
    )
    return {"status": "ok"}


@router.post("/logout")
def logout(response: Response) -> dict:
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"status": "ok"}


@router.post("/password")
def change_password(
    body: PasswordBody, _: None = Depends(require_admin)
) -> dict:
    if not _verify_password(body.current):
        raise HTTPException(status_code=401, detail="当前密码错误")
    if len(body.new) < 8:
        raise HTTPException(status_code=400, detail="新密码至少 8 位")

    update_global({"admin_password_hash": _hash_password(body.new)})
    logger.info("管理后台密码已更新")
    # 指纹变了，旧 cookie 立刻失效，前端会被 401 带回登录层
    return {"status": "ok"}


__all__ = ["COOKIE_NAME", "issue_token", "require_admin", "router", "verify_token"]
