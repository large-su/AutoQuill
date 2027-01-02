"""工作台的通道预检、采集链接校验和日志定位。"""

from fastapi import HTTPException
from pathlib import Path
import logging


from llm_client import api_configured as _llm_configured


def _require_llm_ready(detail="API Key 未配置或仍是占位符"):
    """API 通道硬校验：未就绪抛 400（切换通道 / 测试连接用）。"""
    if not _llm_configured():
        raise HTTPException(400, detail)
    return True


def _require_zhihu_url(url):
    """采集 URL 域名白名单：仅接受 https 的 zhihu.com 及其子域。"""
    from urllib.parse import urlparse
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not (host == "zhihu.com"
                                        or host.endswith(".zhihu.com")):
        raise HTTPException(400, "采集地址仅支持知乎域名"
                                "（https://*.zhihu.com/...）")


def _current_log_file():
    """定位当前进程的业务日志文件（main.py basicConfig 的 FileHandler）。"""
    for h in logging.getLogger().handlers:
        if isinstance(h, logging.FileHandler):
            p = Path(h.baseFilename)
            if p.name.startswith("autoquill_"):
                return p
    return None
