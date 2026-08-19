"""
javascript.py

Extracts emails from serialized JavaScript data and framework states.
"""

import re
from html import unescape
from urllib.parse import unquote, urlparse

from extractor.result import ExtractionResult
from extractor.validators import is_valid_email


class JavaScriptExtractor:

    EMAIL_REGEX = re.compile(
        r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}"
    )

    # Keywords that indicate serialized JavaScript state
    JS_STATE_KEYWORDS = [
        "__initial_state__",
        "__next_data__",
        "__nuxt__",
        "apollo",
        "hydration",
        "urql"
    ]

    AT_DOT_REGEX = re.compile(
        r"([a-zA-Z0-9._%+-]+)\s*(?:\\u0040|@|\(at\)|\[at\]|\sat\s)\s*"
        r"([a-zA-Z0-9.-]+)\s*(?:\\u002e|\.|\(dot\)|\[dot\]|\sdot\s)\s*"
        r"([a-zA-Z]{2,})",
        re.IGNORECASE
    )

    CONCAT_REGEX = re.compile(
        r"['\"]([a-zA-Z0-9._%+-]+)['\"]\s*\+\s*['\"]@['\"]\s*\+\s*"
        r"['\"]([a-zA-Z0-9.-]+\.[a-zA-Z]{2,})['\"]"
    )
    
    # Additional obfuscation patterns
    BRACKET_SPLIT = re.compile(
        r"['\"]([a-zA-Z0-9._%+-]+)['\"]\s*\+\s*['\"]@['\"]\s*\+\s*"
        r"['\"]([a-zA-Z0-9.-]+)['\"]",
        re.IGNORECASE
    )
    
    # Encoded with slashes or spaces
    SLASH_ENCODED = re.compile(
        r"([a-zA-Z0-9._%+-]+)(?:\s*/\s*|\s*/\s*|\s*\\\s*|/\s*/)"
        r"([a-zA-Z0-9.-]+\.[a-zA-Z]{2,})",
        re.IGNORECASE
    )

    def extract(self, page):
        result = ExtractionResult()

        if not page.success:
            return result

        contents = []

        parsed = urlparse(page.final_url)
        is_raw_asset = (
            "javascript" in page.content_type
            or "text/plain" in page.content_type
            or parsed.path.lower().endswith((".js", ".mjs", ".json", ".txt", ".css"))
        )

        if is_raw_asset and page.html:
            contents.append(page.html)

        if page.soup:
            for tag in page.soup.find_all("script"):
                content = tag.string or tag.get_text("", strip=False)
                if content:
                    contents.append(content)

        for content in contents:
            content = self._decode_content(content)
            content_lower = content.lower()
            confidence = 85 if any(kw in content_lower for kw in self.JS_STATE_KEYWORDS) else 72

            for email in self.EMAIL_REGEX.findall(content):
                email = email.lower().strip()
                if is_valid_email(email):
                    result.add_email(email, "JavaScript", confidence, page.final_url)

            for local, domain, tld in self.AT_DOT_REGEX.findall(content):
                email = f"{local}@{domain}.{tld}".lower().strip()
                if is_valid_email(email):
                    result.add_email(email, "JavaScript Obfuscated", 78, page.final_url)

            for local, domain in self.CONCAT_REGEX.findall(content):
                email = f"{local}@{domain}".lower().strip()
                if is_valid_email(email):
                    result.add_email(email, "JavaScript Obfuscated", 78, page.final_url)
            
            # Try additional bracket split patterns
            for local, domain in self.BRACKET_SPLIT.findall(content):
                email = f"{local}@{domain}".lower().strip()
                if "@" in email and is_valid_email(email):
                    result.add_email(email, "JavaScript Obfuscated", 75, page.final_url)

        return result

    def _decode_content(self, content):
        decoded = unquote(unescape(content))
        try:
            decoded = decoded.encode("utf-8").decode("unicode_escape")
        except UnicodeDecodeError:
            pass
        return decoded
