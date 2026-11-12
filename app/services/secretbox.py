"""登录态静态加密（可选）。

`login_state` 等价于账号 Cookie，泄露即可登录客户账号。配置 `LOGIN_STATE_KEY`
后写入数据库的内容会自动加密；历史明文行仍然可读，配置后新写入的数据才加密。

生成 key：
    python -c "from cryptography.fernet import Fernet"
    python -c "print(Fernet.generate_key().decode())"
"""

import logging

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import settings

logger = logging.getLogger(__name__)

PREFIX = "enc:v1:"
_fernet: Fernet | None = None
_initialized = False


def _get_fernet() -> Fernet | None:
    global _fernet, _initialized
    if _initialized:
        return _fernet
    _initialized = True
    key = (settings.login_state_key or "").strip()
    if not key:
        return None
    try:
        _fernet = Fernet(key.encode())
    except Exception:  # noqa: BLE001
        logger.error("LOGIN_STATE_KEY 不是合法的 Fernet key，登录态将保持明文")
        _fernet = None
    return _fernet


def encrypt_text(value: str | None) -> str | None:
    if not value or value.startswith(PREFIX):
        return value
    fernet = _get_fernet()
    if fernet is None:
        return value
    return PREFIX + fernet.encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_text(value: str | None) -> str | None:
    if not value or not value.startswith(PREFIX):
        return value
    fernet = _get_fernet()
    if fernet is None:
        logger.error("数据库里是加密登录态，但没有配置 LOGIN_STATE_KEY")
        return None
    try:
        return fernet.decrypt(value[len(PREFIX) :].encode("ascii")).decode("utf-8")
    except InvalidToken:
        logger.error("登录态解密失败（LOGIN_STATE_KEY 可能已更换）")
        return None


def encryption_enabled() -> bool:
    return _get_fernet() is not None
