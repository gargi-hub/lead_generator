"""
html_extractor.py

Extracts emails and links from HTML text and attributes.
"""

import re
from html import unescape
from urllib.parse import unquote, urlparse

from extractor.result import ExtractionResult
from extractor.validators import is_valid_email


class HTMLExtractor:

    # Main email regex - catches standard format
    EMAIL_REGEX = re.compile(
        r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    )
    
    # Alternative patterns for common formats
    COMMON_EMAIL_PATTERNS = [
        r"(?:contact|email|reach|support|info)[\s:]*['\"]?([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})['\"]?",
        r"(?:write to|mail to|contact us at)[\s:]*['\"]?([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})['\"]?",
        r"(?:email|mail)[\s]*=[\s]*['\"]([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})['\"]",
    ]

    def extract(self, page):
        result = ExtractionResult()

        if not page.success or not page.soup:
            return result

        # Determine source metadata based on page URL
        try:
            parsed = urlparse(page.final_url)
            is_homepage = (parsed.path.strip("/") == "")
            is_contact = "contact" in parsed.path.lower() or "contact" in page.url.lower()
        except Exception:
            is_homepage = False
            is_contact = False

        if is_contact:
            source_name = "Contact Page"
            confidence = 98
        elif is_homepage:
            source_name = "Homepage"
            confidence = 90
        else:
            source_name = "HTML"
            confidence = 85

        # Helper to add validated email to results
        def _try_add(email_str):
            email_str = email_str.strip().lower()
            if is_valid_email(email_str):
                result.add_email(email_str, source_name, confidence, page.final_url)

        # 1. Extract from visible text
        visible_text = page.soup.get_text(" ", strip=True)
        for email in self.EMAIL_REGEX.findall(visible_text):
            _try_add(email)

        raw_decoded = unquote(unescape(page.html))
        for email in self.EMAIL_REGEX.findall(raw_decoded):
            _try_add(email)

        # 2. Extract using common patterns (case-insensitive)
        for pattern in self.COMMON_EMAIL_PATTERNS:
            for match in re.finditer(pattern, visible_text, re.IGNORECASE):
                _try_add(match.group(1))
            for match in re.finditer(pattern, raw_decoded, re.IGNORECASE):
                _try_add(match.group(1))

        # 3. Extract from all tag attributes (title, alt, data-email, aria-label, href, value, etc.)
        for tag in page.soup.find_all(True):
            for attr, val in tag.attrs.items():
                if isinstance(val, str):
                    decoded_val = unquote(unescape(val))
                    for email in self.EMAIL_REGEX.findall(decoded_val):
                        _try_add(email)
                elif isinstance(val, list):
                    for item in val:
                        if isinstance(item, str):
                            for email in self.EMAIL_REGEX.findall(item):
                                _try_add(email)

            # Check hidden tag texts that might have been skipped by soup.get_text()
            # E.g. style="display:none" or hidden attributes or type="hidden" inputs
            is_hidden = (
                tag.has_attr("hidden")
                or (tag.name == "input" and tag.get("type", "").lower() == "hidden")
                or "display:none" in str(tag.get("style", "")).lower().replace(" ", "")
                or "visibility:hidden" in str(tag.get("style", "")).lower().replace(" ", "")
            )
            if is_hidden:
                hidden_text = tag.get_text(" ", strip=True)
                for email in self.EMAIL_REGEX.findall(hidden_text):
                    _try_add(email)

        # 4. Extract from meta tags
        for meta in page.soup.find_all("meta"):
            content = meta.get("content", "")
            if content:
                for email in self.EMAIL_REGEX.findall(content):
                    _try_add(email)

        # 5. Check common footer elements for emails
        footer = page.soup.find("footer")
        if footer:
            footer_text = footer.get_text(" ", strip=True)
            for email in self.EMAIL_REGEX.findall(footer_text):
                _try_add(email)

        # Pre-extracted links are already available in page.internal_links and page.pdf_links.
        # We copy them to result so the crawler knows what is there.
        result.links = page.internal_links
        result.pdf_links = page.pdf_links

        return result
