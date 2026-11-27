import logging
from typing import Dict, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

import dns_fallback

logger = logging.getLogger(__name__)
logging.getLogger("scrapling").setLevel(logging.CRITICAL)
logging.getLogger("curl_cffi").setLevel(logging.CRITICAL)


# 🔴 这里曾经用 logging.disable(logging.ERROR) 把 Fetcher.get 包起来再在 finally 里恢复。
# 那是**进程级全局开关**：抓取线程并发时多个 disable/restore 交错，或 libcurl 在
# DNS 失败中抛异常打断恢复，就会把 root.manager.disable 永久留在非 0 值 ——
# 2026-11-16 08:00 生产日志整整 17 小时一条不写，而 healthcheck / 页面全正常，
# 就是这个副作用。压日志一律只调具体 logger 的 level，不碰全局 disable。


def safe_url_for_log(url: str) -> str:
    parsed = urlsplit(str(url or ""))
    if not parsed.scheme or not parsed.netloc:
        return "<url>"
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def exception_type(exc: Exception) -> str:
    return type(exc).__name__


_NETWORK_ERROR_LABELS = {
    "DNSError", "ConnectionError", "ConnectTimeout", "TimeoutError", "ProxyError", "SSLError",
}


_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _fetch_with_requests(url: str, timeout: int, proxies: Optional[Dict[str, str]]):
    """libcurl 用自己的 C resolver，Python 层的 dns_fallback 管不到它。

    系统 DNS 处于降级状态时，scrapling 必然报 `DNSError: curl (6) Could not resolve host`，
    与其让它白重试两次刷 ERROR，不如直接走已被兜底的 requests 链路（项目抓取侧本来
    就用 verify=False + 浏览器 UA，这里保持一致）。
    """
    import requests

    try:
        import urllib3

        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    except Exception:  # noqa: BLE001 - 只是压警告，失败不影响抓取
        pass

    try:
        kwargs = {
            "timeout": timeout,
            "headers": {"User-Agent": _DEFAULT_UA},
            "verify": False,
        }
        if proxies:
            kwargs["proxies"] = {k: v for k, v in proxies.items() if v}
        resp = requests.get(url, **kwargs)
        if resp.status_code == 200 and resp.content:
            logger.info("DNS fallback active, fetched via requests [%s]", safe_url_for_log(url))
            return resp.content, resp.status_code, resp.url
        return None, resp.status_code, resp.url
    except Exception as exc:  # noqa: BLE001 - 兜底失败返回原错误语义
        logger.warning(
            "Requests fetch failed [%s]: %s",
            safe_url_for_log(url), exception_type(exc),
        )
        return None, None, exception_type(exc)


def fetch_html_with_scrapling(
    url: str,
    *,
    timeout: int = 15,
    proxies: Optional[Dict[str, str]] = None,
) -> Tuple[Optional[bytes], Optional[int], Optional[str]]:
    """Fetch a page through Scrapling's browser-impersonating HTTP fetcher."""
    # 系统 DNS 仍不可信时不再让 libcurl 白试两次（它不走 Python 层兜底）。
    if dns_fallback.active():
        return _fetch_with_requests(url, timeout, proxies)

    try:
        from scrapling.fetchers import Fetcher
    except Exception as exc:
        logger.debug("Scrapling unavailable: %s", exception_type(exc))
        return None, None, "scrapling_unavailable"

    try:
        kwargs = {
            "timeout": timeout,
            "retries": 2,
            "impersonate": "chrome",
            "stealthy_headers": True,
        }
        if proxies:
            proxy = proxies.get("https") or proxies.get("http")
            if proxy:
                kwargs["proxy"] = proxy

        page = Fetcher.get(url, **kwargs)
        return page.body, getattr(page, "status", None), getattr(page, "url", url)
    except Exception as exc:
        label = exception_type(exc)
        logger.warning("Scrapling fetch fail [%s]: %s", safe_url_for_log(url), label)
        if label in _NETWORK_ERROR_LABELS:
            return _fetch_with_requests(url, timeout, proxies)
        return None, None, label
