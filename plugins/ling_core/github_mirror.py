"""GitHub downloads use reachable mirror services; never fall back to a direct request."""
from urllib.parse import urlsplit

MIRRORS = ("https://ghfast.top/", "https://gh-proxy.com/")


def is_github(url):
    host = (urlsplit(url).hostname or "").lower()
    return host in {"github.com", "githubusercontent.com", "github.io"} or host.endswith((".github.com", ".githubusercontent.com", ".github.io"))


def original_url(url, mirrors=MIRRORS):
    parsed = urlsplit(url)
    known = {"ghproxy.net", "ghproxy.com", "mirror.ghproxy.com", "ghproxy.cn"}
    known.update(urlsplit(m).hostname for m in mirrors)
    inner = parsed.path.lstrip("/")
    if parsed.hostname in known and inner.startswith(("https://", "http://")) and is_github(inner):
        if parsed.username is not None or urlsplit(inner).username is not None:
            raise ValueError("镜像下载不接受登录信息")
        return inner + ("?" + parsed.query if parsed.query else "")
    return url


def mirrored(url, mirror=MIRRORS[0]):
    if not is_github(url):
        return url
    parsed = urlsplit(mirror)
    if not mirror or parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or is_github(mirror):
        raise ValueError("GitHub下载需要独立的HTTPS镜像，不允许直连")
    return mirror.rstrip("/") + "/" + url
