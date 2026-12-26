"""Bounded HTTP requests for website icons and catalogue screenshots."""

from urllib.error import HTTPError
from urllib.parse import quote, urljoin, urlunsplit
from urllib.request import HTTPRedirectHandler, Request

from housekeeper.web_identity import checked_http_url


def http_url(value):
    parsed, host = checked_http_url(value)
    if ":" in host:
        host = f"[{host}]"
    if parsed.port is not None:
        host += f":{parsed.port}"
    return urlunsplit(
        (
            parsed.scheme,
            host,
            quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~"),
            quote(parsed.query, safe="%/?@:!$&'()*+,;=-._~"),
            "",
        )
    )


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch(opener, url, limit, check, *, page=False, validate=http_url):
    """Check each redirect and bound each read. Only HTML pages may be truncated."""
    for _redirect in range(4):
        url = validate(url)
        timeout = min(2, check())
        request = Request(url, headers={"User-Agent": "Housekeeper", "Accept-Encoding": "identity"})
        try:
            response = opener.open(request, timeout=timeout)
        except HTTPError as error:
            with error:
                if error.code not in {301, 302, 303, 307, 308} or not error.headers.get("Location"):
                    raise
                url = urljoin(url, error.headers["Location"])
            continue
        with response:
            if not page and int(response.headers.get("Content-Length", "0")) > limit:
                raise ValueError("Image is too large")
            chunks, total = [], 0
            while total < limit + (not page):
                check()
                chunk = response.read1(min(64 * 1024, limit + (not page) - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            check()
            if total > limit:
                raise ValueError("Image is too large")
            return b"".join(chunks), url, response.headers.get_content_charset() or "utf-8"
    raise ValueError("Too many website redirects")
