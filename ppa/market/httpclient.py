"""HTTP for the pack builder. Proxy and CA bundle are the same settings the model client uses."""
from __future__ import annotations

import time
from urllib.parse import urlsplit

import httpx

from ppa.config import setting

BROWSER = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class FetchError(Exception):
    def __init__(self, url: str, status: int | None, detail: str = ""):
        self.url = url
        self.status = status
        super().__init__(detail or f"{status} {url}")


class Throttle:
    def __init__(self):
        self._last: dict[str, float] = {}

    def wait(self, url: str) -> None:
        host = urlsplit(url).hostname or ""
        gap = 2.0 if host.endswith("screener.in") else 1.0
        now = time.monotonic()
        delay = self._last.get(host, 0.0) + gap - now
        if delay > 0:
            time.sleep(delay)
        self._last[host] = time.monotonic()


def client() -> httpx.Client:
    # A browser User-Agent makes the Treasury yield host stall until the read times out.
    # NSE and Screener pass that header themselves; everyone else gets the default client.
    kwargs: dict = {
        "headers": {"Accept": "*/*"},
        "timeout": 60.0,
        "follow_redirects": True,
    }
    proxy, ca = setting("HTTPS_PROXY"), setting("CA_BUNDLE")
    if proxy:
        kwargs["proxy"] = proxy
    if ca:
        kwargs["verify"] = ca
    return httpx.Client(**kwargs)


def get_bytes(http: httpx.Client, url: str, throttle: Throttle, headers: dict | None = None) -> bytes:
    throttle.wait(url)
    try:
        response = http.get(url, headers=headers)
    except httpx.HTTPError as exc:
        raise FetchError(url, None, str(exc)) from exc
    if response.status_code == 404:
        raise FetchError(url, 404, "404")
    if response.status_code >= 400:
        raise FetchError(url, response.status_code, response.text[:200])
    return response.content


NSE_HOME = "https://www.nseindia.com/"
NSE_HEADERS = {
    "User-Agent": BROWSER,
    "Accept": "text/csv,application/zip,application/octet-stream,*/*",
    "Referer": NSE_HOME,
}


def warm_nse(http: httpx.Client, throttle: Throttle) -> None:
    """NSE rejects a file request that did not first collect the site cookie."""
    try:
        throttle.wait(NSE_HOME)
        http.get(NSE_HOME, headers={"User-Agent": BROWSER, "Accept": "text/html"})
    except httpx.HTTPError:
        return
