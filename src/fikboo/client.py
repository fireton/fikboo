"""Sequential HTTP session with bounded retries and rate limiting."""
from email.utils import parsedate_to_datetime
import gzip
import http.client
import http.cookiejar
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener

from .errors import FikbooError

MAX_HTML = 20 * 1024 * 1024
MAX_ASSET = 10 * 1024 * 1024


class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != 'https' or target.username or target.password:
            raise FikbooError("Небезопасное перенаправление HTTP")
        # HTML must remain on Ficbook. Cover redirects may change HTTPS CDN hosts.
        if req.get_header('X-fikboo-document') == '1' and target.hostname not in {'ficbook.net', 'www.ficbook.net'}:
            raise FikbooError("Сайт перенаправил загрузку главы на другой домен")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Client:
    def __init__(self, interval=1.0, retries=3, timeout=30, opener=None,
                 sleep=time.sleep, monotonic=time.monotonic, now=time.time):
        self.opener = opener or build_opener(SafeRedirect(), HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.interval, self.retries, self.timeout = interval, retries, timeout
        self.sleep, self.monotonic, self.now = sleep, monotonic, now
        self.last_request = None

    def retry_delay(self, value, attempt):
        if value:
            try:
                delay = float(value)
            except ValueError:
                try:
                    delay = parsedate_to_datetime(value).timestamp() - self.now()
                except (ValueError, TypeError, OverflowError):
                    delay = 0
            if delay > 120:
                raise FikbooError(f"Сайт просит подождать {delay:.0f} секунд. Повторите запуск позже")
            if delay > 0:
                return delay
        return 2 ** attempt

    def fetch(self, url, asset=False):
        parsed = urlsplit(url)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
            raise FikbooError("Недопустимый адрес загрузки")
        if not asset and parsed.hostname not in {'ficbook.net', 'www.ficbook.net'}:
            raise FikbooError("Текст книги должен загружаться с ficbook.net")
        limit = MAX_ASSET if asset else MAX_HTML
        for attempt in range(self.retries + 1):
            if self.last_request is not None:
                self.sleep(max(0, self.interval - (self.monotonic() - self.last_request)))
            self.last_request = self.monotonic()
            headers = {'User-Agent': 'fikboo/0.1 (personal book export)', 'Accept-Encoding': 'gzip',
                       'Accept': 'image/*' if asset else 'text/html'}
            if not asset:
                headers['X-Fikboo-Document'] = '1'
            try:
                with self.opener.open(Request(url, headers=headers), timeout=self.timeout) as response:
                    data = response.read(limit + 1)
                    if len(data) > limit:
                        raise FikbooError(f"Ответ слишком большой: {url}")
                    if response.headers.get('Content-Encoding') == 'gzip':
                        import io
                        with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
                            data = compressed.read(limit + 1)
                        if len(data) > limit:
                            raise FikbooError("Распакованный ответ слишком большой")
                    mime = response.headers.get_content_type()
                    if asset:
                        return data, mime
                    if mime not in {'text/html', 'application/xhtml+xml'}:
                        raise FikbooError(f"Вместо HTML получен {mime}")
                    return data.decode(response.headers.get_content_charset() or 'utf-8')
            except HTTPError as exc:
                if exc.code not in {408, 429, 500, 502, 503, 504}:
                    raise FikbooError(f"HTTP {exc.code}: {url}") from exc
                if attempt == self.retries:
                    raise FikbooError(f"HTTP {exc.code}: исчерпаны повторы ({url})") from exc
                self.sleep(self.retry_delay(exc.headers.get('Retry-After'), attempt))
            except (URLError, TimeoutError, ConnectionError, OSError, EOFError, UnicodeError, http.client.HTTPException) as exc:
                if attempt == self.retries:
                    raise FikbooError(f"Ошибка сети/кодировки: {url}: {exc}") from exc
                self.sleep(2 ** attempt)
        raise AssertionError("unreachable")
