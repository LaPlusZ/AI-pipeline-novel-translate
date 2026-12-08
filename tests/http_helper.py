"""Proxy-safe urllib opener for localhost HTTP tests."""

from urllib.request import ProxyHandler, build_opener

_LOCAL_OPENER = build_opener(ProxyHandler({}))


def local_urlopen(url_or_req, data=None, timeout=10):
    """Open a localhost test URL without inheriting HTTP_PROXY / HTTPS_PROXY env vars."""
    return _LOCAL_OPENER.open(url_or_req, data=data, timeout=timeout)
