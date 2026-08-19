"""
schema.py

Extracts emails from page JSON-LD (application/ld+json) scripts.
"""

import json
import re
from html import unescape
from urllib.parse import unquote

from extractor.result import ExtractionResult
from extractor.validators import is_valid_email


class SchemaExtractor:

    EMAIL_REGEX = re.compile(
        r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}"
    )

    def extract(self, page):
        result = ExtractionResult()

        if not page.success or not page.soup:
            return result

        script_tags = page.soup.find_all("script", type="application/ld+json")
        for tag in script_tags:
            content = tag.string
            if not content:
                continue

            try:
                # Load JSON-LD structured data
                data = json.loads(content.strip())
                emails = self._find_emails(data)
                for email in emails:
                    result.add_email(email, "Schema", 94, page.final_url)
            except Exception:
                # Ignore JSON-LD parse errors
                continue

        return result

    def _find_emails(self, data):
        """Recursively traverse JSON-LD dicts and lists to discover emails."""
        emails = set()
        if isinstance(data, str):
            val = unquote(unescape(data.strip()))
            if val.lower().startswith("mailto:"):
                val = val[7:]
            val = val.split("?")[0].strip()
            for email in self.EMAIL_REGEX.findall(val):
                if is_valid_email(email):
                    emails.add(email.lower())
        elif isinstance(data, dict):
            for k, v in data.items():
                emails.update(self._find_emails(v))
        elif isinstance(data, list):
            for item in data:
                emails.update(self._find_emails(item))
        return emails
