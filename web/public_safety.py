"""公开页面的脱敏：看板只读且面向公网，任何自由文本出接口前都要经过这里。"""
import os
import re
from typing import Any


def is_production() -> bool:
    """判断当前 Web 服务是否处于公网生产模式。"""
    return (
        os.environ.get("ENV", "").lower() == "production"
        or os.environ.get("ALPHAPILOT_ENV", "").lower() == "production"
        or os.environ.get("PRODUCTION", "").lower() in ("true", "1")
    )


def public_error_message() -> str:
    return "公开数据暂时不可用，请稍后刷新"


_SECRET_PATTERNS = [
    re.compile(r"(?i)authorization\s*[:=]\s*bearer\s+[\w.\-+/=]+"),
    re.compile(r"(?i)(token|secret|api[_-]?key|access[_-]?token)\s*[:=]\s*[\w.\-+/=]+"),
    re.compile(r"(?i)(telegram|deepseek|hithink)[\w_-]*\s*[:=]\s*[\w.\-+/=]+"),
]

_INTERNAL_PATTERNS = [
    re.compile(r"[A-Za-z]:\\[^\s\"'<>]+"),
    re.compile(r"/(?:home|root|tmp|var|usr)/[^\s\"'<>]+"),
    re.compile(r"https?://[^\s\"'<>]+"),
    re.compile(r"python3?\s+(?:-m\s+\S+|\S*main\.py)(?:\s+--[\w-]+)*"),
    re.compile(r"systemctl\s+--user\s+\w+\s+[\w.\-]+"),
    re.compile(r"Traceback \(most recent call last\):[\s\S]*", re.IGNORECASE),
]


def sanitize_public_text(value: Any, max_len: int = 220) -> str:
    """去掉密钥、内部路径、网址与命令，压成一行并截断。"""
    text = "" if value is None else str(value)
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[已脱敏]", text)
    for pattern in _INTERNAL_PATTERNS:
        text = pattern.sub("[内部信息已隐藏]", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= max_len else text[:max_len].rstrip() + "..."
