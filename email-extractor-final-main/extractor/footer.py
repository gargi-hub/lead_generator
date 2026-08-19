"""
footer.py

Extract emails, links and PDFs from website footer.
"""

import re
from urllib.parse import urljoin, urlparse

from extractor.result import ExtractionResult
from extractor.validators import is_valid_email


class FooterExtractor:

    EMAIL_REGEX = re.compile(
        r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
        re.IGNORECASE
    )

    FOOTER_SELECTORS = [
        "footer", "#footer", ".footer",
        "#site-footer", ".site-footer",
        "#main-footer", ".main-footer",
        "#colophon", ".colophon"
    ]

    def extract(self, page):
        result = ExtractionResult()

        if not page.success or not page.soup:
            return result

        footer_html = ""

        for selector in self.FOOTER_SELECTORS:
            section = page.soup.select_one(selector)
            if section:
                footer_html += "\n"
                footer_html += section.get_text(" ", strip=True)

        if not footer_html:
            footer_html = page.soup.get_text(" ", strip=True)[-4000:]

        emails = self.EMAIL_REGEX.findall(footer_html)

        for email in emails:
            email = email.lower().strip()
            if is_valid_email(email):
                result.add_email(email, "Footer", 96, page.final_url)

        base = page.final_url
        try:
            domain = urlparse(base).netloc.lower().lstrip("www.")
        except Exception:
            return result

        for selector in self.FOOTER_SELECTORS:
            footer = page.soup.select_one(selector)
            if not footer:
                continue

            for tag in footer.find_all("a", href=True):
                href = tag["href"].strip()
                try:
                    full = urljoin(base, href)
                    parsed = urlparse(full)
                    link_domain = parsed.netloc.lower().lstrip("www.")
                except Exception:
                    continue

                if link_domain != domain:
                    continue

                if parsed.path.lower().endswith(".pdf"):
                    result.pdf_links.add(full)
                else:
                    normalized = parsed.geturl().rstrip("/")
                    result.links.add(normalized)

        return result