"""Telegram 通知（TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID）；未配置时只记日志。"""
import html
import logging
import os
import sys
import traceback

import requests

logger = logging.getLogger("scheduler.notifier")

# Telegram配置
BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
API_URL = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"


def is_configured() -> bool:
    """Telegram是否已配置"""
    return bool(BOT_TOKEN and CHAT_ID)


def send_message(text: str, parse_mode: str = "HTML", silent: bool = False) -> bool:
    """
    发送Telegram消息
    """
    if not is_configured():
        logger.warning("Telegram未配置, 跳过发送")
        return False

    # Telegram消息长度限制4096字符
    if len(text) > 4000:
        text = text[:4000] + "\n...(已截断)"

    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": parse_mode,
        "disable_notification": silent,
    }

    try:
        resp = requests.post(API_URL, json=payload, timeout=10)
        if resp.status_code == 200:
            logger.info("Telegram消息发送成功")
            return True
        else:
            logger.error(f"Telegram发送失败: {resp.status_code} {resp.text[:200]}")
            return False
    except Exception as e:
        logger.error(f"Telegram发送异常: {e}")
        return False


def register_crash_handler():
    """未捕获异常推送到 Telegram，再走默认处理。"""
    def hook(exctype, value, tb):
        if not issubclass(exctype, KeyboardInterrupt):
            stack = "".join(traceback.format_exception(exctype, value, tb))[-2000:]
            send_message(f"⚠️ <b>AlphaPilot 未处理异常</b> {html.escape(exctype.__name__)}\n<pre>{html.escape(stack)}</pre>")
        sys.__excepthook__(exctype, value, tb)

    sys.excepthook = hook
