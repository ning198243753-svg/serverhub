"""登录态静态加密（可选）。

`login_state` 等价于账号 Cookie，泄露即可登录客户账号。配置 `LOGIN_STATE_KEY`
后写入数据库的内容会自动加密；历史明文行仍然可读，配置后新写入的数据才加密。

支持轮换：`LOGIN_STATE_KEY` 允许逗号分隔多个 key，第一个用于加密，
其余用于解密历史数据（MultiFernet）。轮换步骤：新 key 放最前面 → 重启 →
再用运维脚本把所有行重写一遍即可只保留新 key。

生成 key：
    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
"""

import logging
import threading

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from app.core.config import settings

logger = logging.getLogger(__name__)

PREFIX = "enc:v1:"
_lock = threading.Lock()
_fernet: MultiFernet | None = None
_initialized = False


def _split_keys(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


def _get_fernet() -> MultiFernet | None:
    global _fernet, _initialized
    if _initialized:
        return _fernet
    with _lock:
        if _initialized:
            return _fernet
        _initialized = True

        keys = _split_keys(settings.login_state_key or "")
        if not keys:
            return None

        ciphers: list[Fernet] = []
        for index, key in enumerate(keys):
            try:
                ciphers.append(Fernet(key.encode()))
            except Exception:  # noqa: BLE001
                logger.error(
                    "LOGIN_STATE_KEY 第 %s 个 key 不是合法的 Fernet key，已忽略",
                    index + 1,
                )
        if not ciphers:
            logger.error("LOGIN_STATE_KEY 全部非法，登录态将保持明文")
            return None

        _fernet = MultiFernet(ciphers)
        if len(ciphers) > 1:
            logger.info("登录态加密已启用（%s 个 key，支持轮换解密）", len(ciphers))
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
        logger.error("登录态解密失败（LOGIN_STATE_KEY 可能已更换且未保留旧 key）")
        return None


def encryption_enabled() -> bool:
    return _get_fernet() is not None
