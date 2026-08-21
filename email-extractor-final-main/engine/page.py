"""
page.py

Represents a downloaded web page result.
"""

from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse
import re

class Page:
    def __init__(
        self,
        url,
        final_url,
        status_code,
        html,
        headers,
        response_time,
        content_type,
        success,
        error=None
    ):
        self.url = url
        self.final_url = final_url or url
        self.status_code = status_code
        self.html = html or ""
        self.headers = headers or {}
        self.response_time = response_time
        self.content_type = content_type or ""
        self.success = success
        self.error = error

        # A 429/503/509 is not "broken" and not "go away" - it is "too fast".
        # The crawler treats it as a site to come back to, never as a site with
        # no email (see crawler/throttle.py). `deferred` means the request was
        # never sent at all because a cooldown was already in force.
        self.rate_limited = status_code in (429, 503, 509)
        self.deferred = False

        # Attributes initialized during parse()
        self.soup = None
        self.title = ""
        self.blocked = False
        self.redirected = False
        self.internal_links = set()
        self.pdf_links = set()

        if self.success and self.html:
            self.parse()

    def parse(self):
        """
        Parse the HTML content using BeautifulSoup exactly once.
        Extract page title, redirection status, block page indicators,
        and pre-extracted same-domain links.
        """
        if self.soup is not None:
            return

        try:
            self.soup = BeautifulSoup(self.html, "lxml")
        except Exception as e:
            self.error = f"BS4 Parsing Error: {e}"
            self.soup = BeautifulSoup("", "lxml") # fallback empty soup

        # Extract title
        if self.soup.title and self.soup.title.string:
            self.title = self.soup.title.string.strip()

        # Check redirected
        self.redirected = (self.url != self.final_url)

        # Blocked page detection. Keep this strict: normal pages can contain
        # recaptcha widgets or Cloudflare email-protection URLs.
        # Only mark as blocked if we get explicit blocking signals
        strong_blocked_keywords = [
            "just a moment",
            "checking your browser",
            "cf-browser-verification",
            "cf-chl-",
            "challenge-platform",
            "access denied",
            "403 forbidden",
            "request blocked",
            "temporarily blocked",
            "verify you are human",
            "unusual traffic detected",
            "enable javascript and cookies",
        ]
        html_lower = self.html.lower()
        
        # Only mark as blocked on explicit 403/429/503 or strong keywords
        blocked_status = self.status_code in (403, 429, 503)
        strong_keyword_match = any(kw in html_lower for kw in strong_blocked_keywords)
        
        # Be conservative: require explicit signal to mark as blocked
        self.blocked = blocked_status or (strong_keyword_match and self.status_code != 200)

        # Extract same-domain internal links & PDF links
        try:
            base_parsed = urlparse(self.final_url)
            base_domain = base_parsed.netloc.lower().lstrip("www.")
        except Exception:
            return

        if not base_domain:
            return

        for tag in self.soup.find_all("a", href=True):
            href = tag["href"].strip()
            if not href:
                continue

            self._add_site_link(href, base_domain)

        for tag in self.soup.find_all(["script", "link"], src=True):
            self._add_site_link(tag["src"].strip(), base_domain)

        for tag in self.soup.find_all("link", href=True):
            rel = " ".join(tag.get("rel", [])).lower()
            href = tag["href"].strip()
            if rel in ("stylesheet", "preload", "modulepreload") or href.lower().endswith((".js", ".css")):
                self._add_site_link(href, base_domain)

        # XML sitemaps expose URLs in <loc> tags rather than anchors.
        for tag in self.soup.find_all("loc"):
            if tag.string:
                self._add_site_link(tag.string.strip(), base_domain)

        # robots.txt commonly points to one or more sitemaps.
        for match in re.findall(r"(?im)^\s*sitemap:\s*(\S+)", self.html):
            self._add_site_link(match.strip(), base_domain)

    def _add_site_link(self, href, base_domain):
        try:
            full_url = urljoin(self.final_url, href)
            parsed_url = urlparse(full_url)
        except Exception:
            return

        if parsed_url.scheme not in ("http", "https"):
            return

        link_domain = parsed_url.netloc.lower().lstrip("www.")
        if link_domain == base_domain:
            if parsed_url.path.lower().endswith(".pdf"):
                self.pdf_links.add(full_url)
            else:
                normalized = parsed_url.geturl().rstrip("/")
                self.internal_links.add(normalized)

    def __repr__(self):
        return f"<Page {self.status_code} {self.url} (Success: {self.success}, Blocked: {self.blocked})>"
