import time
import requests
import urllib3
import cloudscraper
import random
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from urllib.parse import urlparse, urlunparse

from config import CONNECT_TIMEOUT, HEADERS, REQUEST_TIMEOUT
from crawler import throttle
from engine.page import Page


class RateLimitDeferred(Exception):
    """Raised in place of a request that the throttle refused to let out.

    Not an error: the host (or its whole platform) is in a cooldown longer than
    THROTTLE_MAX_WAIT, so the site is handed back untouched to be retried in a
    later round instead of a worker thread sitting on it. See throttle.py."""

    def __str__(self):
        return "rate limited - deferred to a later retry round"

# Disable SSL verification warnings to keep output clean
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Additional user agents for rotation
ADDITIONAL_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:121.0) Gecko/20100101 Firefox/121.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.1 Safari/605.1.15",
]

class Downloader:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update(HEADERS)
        self.cf_scraper = cloudscraper.create_scraper()
        self.cf_scraper.headers.update(HEADERS)

        retries = Retry(
            total=0,
            connect=0,
            read=0,
            redirect=0,
            backoff_factor=0,
            status_forcelist=[500, 502, 503, 504],
            allowed_methods=frozenset(["GET", "HEAD", "OPTIONS"]),
            raise_on_status=False
        )
        adapter = HTTPAdapter(
            pool_connections=100,
            pool_maxsize=100,
            max_retries=retries
        )
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    def download(self, url, allow_alternates=False, use_cf_bypass=False):
        """
        Download the page at the given URL with:
        - SSL retry (fallback to verify=False)
        - HTTP/HTTPS fallback
        - Cloudflare bypass (cloudscraper) — only when use_cf_bypass is set
        - Connection pooling
        - Thread safety (using Lock)
        - Response time & final URL tracking

        `allow_alternates` (www <-> bare host) and `use_cf_bypass` are for the
        HOMEPAGE only. On a contact page they are pure cost: if the homepage
        loaded, the host and its protection are already known, and a /contact
        that will not load is not worth a cloudscraper round-trip.
        """
        start = time.perf_counter()

        def _get_opposite_protocol_url(current_url):
            if current_url.startswith("https://"):
                return "http://" + current_url[len("https://"):]
            elif current_url.startswith("http://"):
                return "https://" + current_url[len("http://"):]
            return None

        response = None
        last_response = None
        last_error = None
        tried = set()

        for candidate_url in self._candidate_urls(url, allow_alternates):
            if candidate_url in tried:
                continue
            tried.add(candidate_url)

            response, last_error = self._request(candidate_url, verify=True)
            if response is not None:
                break
            if isinstance(last_error, RateLimitDeferred):
                break          # nothing to gain from another shape of the URL

            fallback_url = _get_opposite_protocol_url(candidate_url)
            if fallback_url and fallback_url not in tried:
                tried.add(fallback_url)
                print(f"[DOWNLOADER] Fallback: Trying opposite protocol -> {fallback_url}")
                response, last_error = self._request(fallback_url, verify=False)
                if response is not None:
                    break
        
        # If still no response, try Cloudflare scraper as last resort. A
        # deferral is not a failure to work around - cloudscraper would just be
        # one more request at exactly the moment we were asked to slow down.
        deferred = isinstance(last_error, RateLimitDeferred)
        if response is None and use_cf_bypass and not deferred:
            print(f"[DOWNLOADER] Attempting Cloudflare bypass for {url}...")
            response, last_error = self._request_with_cf_scraper(url)

        if response is None and last_response is not None:
            response = last_response

        # Step 3: Build response
        elapsed = round(time.perf_counter() - start, 3)

        if response is None:
            if not deferred:
                print(f"[DOWNLOAD ERROR] Failed to fetch {url}: {last_error}")
            page = Page(
                url=url,
                final_url=url,
                status_code=429 if deferred else 0,
                html="",
                headers={},
                response_time=elapsed,
                content_type="",
                success=False,
                error=str(last_error)
            )
            page.rate_limited = deferred
            page.deferred = deferred
            return page

        try:
            content_type = response.headers.get("Content-Type", "").lower()
            html = response.text
            if not html:
                html = response.content.decode(
                    response.encoding or "utf-8",
                    errors="replace"
                )

            return Page(
                url=url,
                final_url=response.url,
                status_code=response.status_code,
                html=html,
                headers=dict(response.headers),
                response_time=elapsed,
                content_type=content_type,
                success=True
            )
        except Exception as e:
            print(f"[DOWNLOAD ERROR] Parsing response failed for {url}: {e}")
            return Page(
                url=url,
                final_url=response.url,
                status_code=response.status_code,
                html="",
                headers=dict(response.headers),
                response_time=elapsed,
                content_type=content_type,
                success=False,
                error=str(e)
            )
        finally:
            response.close()

    def close(self):
        try:
            self.session.close()
        except Exception:
            pass

    def _request(self, url, verify):
        # Politeness first: this blocks until the host, its platform and the run
        # as a whole are allowed another request. False means the cooldown in
        # force is too long to sit through - hand the site back for a retry
        # round instead of holding the thread. See crawler/throttle.py.
        if not throttle.wait(url):
            return None, RateLimitDeferred()
        try:
            # Rotate user agent to avoid detection
            headers = HEADERS.copy()
            headers["User-Agent"] = random.choice([HEADERS["User-Agent"]] + ADDITIONAL_USER_AGENTS)
            
            response = self.session.get(
                url,
                timeout=(CONNECT_TIMEOUT, REQUEST_TIMEOUT),
                allow_redirects=True,
                verify=verify,
                headers=headers
            )
            throttle.note(url, response.status_code, response.headers)
            return response, None
        except requests.exceptions.SSLError as e:
            if verify:
                print(f"[DOWNLOADER] SSL Error for {url}. Retrying with verify=False...")
                return self._request(url, verify=False)
            return None, e
        except Exception as e:
            return None, e
    
    def _request_with_cf_scraper(self, url):
        """Try to bypass Cloudflare using cloudscraper"""
        if not throttle.wait(url):
            return None, RateLimitDeferred()
        try:
            headers = HEADERS.copy()
            headers["User-Agent"] = random.choice([HEADERS["User-Agent"]] + ADDITIONAL_USER_AGENTS)
            
            response = self.cf_scraper.get(
                url,
                timeout=(CONNECT_TIMEOUT, REQUEST_TIMEOUT),
                allow_redirects=True,
                headers=headers
            )
            throttle.note(url, response.status_code, response.headers)
            return response, None
        except Exception as e:
            return None, str(e)

    def _candidate_urls(self, url, allow_alternates=False):
        yield url

        if not allow_alternates:
            return

        try:
            parsed = urlparse(url)
        except Exception:
            return

        host = parsed.netloc
        if not host:
            return

        if host.lower().startswith("www."):
            alt_host = host[4:]
        else:
            alt_host = f"www.{host}"

        yield urlunparse(parsed._replace(netloc=alt_host))

