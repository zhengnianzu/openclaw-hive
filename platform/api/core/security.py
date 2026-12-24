import time
import bcrypt
from datetime import datetime, timedelta, timezone
from typing import Optional

from jose import JWTError, jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer

from .config import settings
from .database import get_connection

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login", auto_error=False)

_user_cache = {}
_USER_CACHE_TTL = 60


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))


def get_password_hash(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


def invalidate_user_cache(username: str = None):
    if username:
        _user_cache.pop(username, None)
    else:
        _user_cache.clear()


def resolve_token_from_request(request: Optional[Request], bearer_token: Optional[str] = None) -> Optional[str]:
    """优先取 Authorization Bearer token，缺失时回落到同源 HttpOnly Cookie。"""
    if bearer_token:
        return bearer_token
    if request is not None:
        auth_header = request.headers.get("authorization") or ""
        if auth_header.lower().startswith("bearer "):
            tok = auth_header[7:].strip()
            if tok:
                return tok
        cookie_tok = request.cookies.get(settings.AUTH_COOKIE_NAME)
        if cookie_tok:
            return cookie_tok.strip() or None
    return None


def resolve_user_from_token(token: Optional[str]) -> Optional[dict]:
    if not token:
        return None
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        username: str = payload.get("sub")
        if username is None:
            return None
    except JWTError:
        return None

    now = time.time()
    cached = _user_cache.get(username)
    if cached and (now - cached[1]) < _USER_CACHE_TTL:
        return cached[0]

    with get_connection() as conn:
        user = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    if user is None:
        return None

    user_dict = dict(user)
    _user_cache[username] = (user_dict, now)
    return user_dict


def get_current_user(request: Request, token: Optional[str] = Depends(oauth2_scheme)) -> dict:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="无效的认证凭据",
        headers={"WWW-Authenticate": "Bearer"},
    )
    resolved = resolve_token_from_request(request, token)
    user_dict = resolve_user_from_token(resolved)
    if user_dict is None:
        raise credentials_exception
    return user_dict


def require_role(*allowed_roles):
    def checker(user: dict = Depends(get_current_user)):
        if user.get("role") not in allowed_roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="权限不足")
        return user
    return checker


require_admin = require_role("admin")
require_operator = require_role("admin", "operator")
