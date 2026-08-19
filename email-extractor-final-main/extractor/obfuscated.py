"""
obfuscated.py

Extracts obfuscated emails from HTML entities and text representations.
"""

import html
import re
from urllib.parse import unquote, urlparse

from extractor.result import ExtractionResult
from extractor.validators import is_valid_email


class ObfuscatedExtractor:

    # Matches text-obfuscated emails like abc(at)xyz(dot)com, abc [at] xyz [dot] com, abc AT xyz DOT com
    TEXT_OBFUSCATION_REGEX = re.compile(
        r"\b([a-zA-Z0-9._%+-]+)\s*(?:\[\s*at\s*\]|\(\s*at\s*\)|\{\s*at\s*\}|\bat\b)\s*"
        r"([a-zA-Z0-9.-]+?)\s*(?:\[\s*dot\s*\]|\(\s*dot\s*\)|\{\s*dot\s*\}|"
        r"\[\s*\.\s*\]|\(\s*\.\s*\)|\{\s*\.\s*\}|\bdot\b|\.)\s*([a-zA-Z]{2,})\b",
        re.IGNORECASE
    )

    # Standard email regex to search unescaped text
    EMAIL_REGEX = re.compile(
        r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    )

    FREE_EMAIL_DOMAINS = {
        "gmail.com", "googlemail.com", "yahoo.com", "outlook.com",
        "hotmail.com", "live.com", "icloud.com", "me.com", "aol.com",
        "proton.me", "protonmail.com", "zoho.com", "yandex.com",
    }

    CONTEXT_KEYWORDS = (
        "email", "e-mail", "mail", "mailto", "contact", "support",
        "help", "customer service", "reach", "inquiries", "enquiries",
    )

    def extract(self, page):
        result = ExtractionResult()

        if not page.success:
            return result

        # 1. Handle Text Obfuscation: abc(at)xyz(dot)com etc.
        texts = []
        if page.soup:
            texts.append(page.soup.get_text(" ", strip=True))
        if page.html:
            texts.append(self._decode_text(page.html))

        for text_content in texts:
            for match in self.TEXT_OBFUSCATION_REGEX.finditer(text_content):
                local, domain_part, tld = match.groups()
                candidate = f"{local}@{domain_part}.{tld}".strip().lower()
                if is_valid_email(candidate) and self._has_contact_context(candidate, page, text_content, match.start()):
                    result.add_email(candidate, "Obfuscated", 75, page.final_url)

        # 2. Handle HTML Entity Obfuscation: john&#64;abc&#46;com
        # Decode the HTML text and search for emails. If the email exists in unescaped HTML
        # but not in the raw page.html, it was entity-obfuscated.
        if page.html:
            unescaped_html = self._decode_text(page.html)
            for email in self.EMAIL_REGEX.findall(unescaped_html):
                email_lower = email.lower().strip()
                if is_valid_email(email_lower):
                    # If the email string does not appear literally in the raw HTML, it was obfuscated
                    if email_lower not in page.html.lower() and self._has_contact_context(email_lower, page, unescaped_html):
                        result.add_email(email_lower, "Obfuscated", 75, page.final_url)

        return result

    def _decode_text(self, text):
        decoded = unquote(html.unescape(text))
        try:
            decoded = decoded.encode("utf-8").decode("unicode_escape")
        except UnicodeDecodeError:
            pass
        return decoded

    def _has_contact_context(self, email, page, text, start_index=None):
        domain = email.rsplit("@", 1)[-1].lower()
        site_domain = self._site_domain(page.final_url)

        if domain in self.FREE_EMAIL_DOMAINS:
            return True

        if site_domain and (domain == site_domain or domain.endswith("." + site_domain)):
            return True

        text_lower = text.lower()
        email_pos = start_index
        if email_pos is None:
            email_pos = text_lower.find(email.lower())

        if email_pos < 0:
            return False

        window = text_lower[max(0, email_pos - 80): email_pos + len(email) + 80]
        return any(keyword in window for keyword in self.CONTEXT_KEYWORDS)

    def _site_domain(self, url):
        try:
            host = urlparse(url).netloc.lower()
        except Exception:
            return ""

        if host.startswith("www."):
            host = host[4:]
        return host
