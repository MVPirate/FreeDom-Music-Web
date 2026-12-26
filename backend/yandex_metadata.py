"""Optional endpoint or proxy for Yandex metadata requests."""
import os


def client_options():
    endpoint = os.getenv("YANDEX_METADATA_BASE_URL", "").strip().rstrip("/")
    if endpoint:
        return {"base_url": endpoint}
    proxy = os.getenv("YANDEX_METADATA_PROXY", "").strip()
    if proxy:
        from yandex_music.utils.request import Request
        return {"request": Request(proxy_url=proxy)}
    return {}


def metadata_url(path):
    endpoint = os.getenv("YANDEX_METADATA_BASE_URL", "").strip().rstrip("/")
    return (endpoint or "https://api.music.yandex.net") + path


def metadata_request_options():
    if os.getenv("YANDEX_METADATA_BASE_URL", "").strip():
        return {}
    proxy = os.getenv("YANDEX_METADATA_PROXY", "").strip()
    return {"proxies": {"http": proxy, "https": proxy}} if proxy else {}
