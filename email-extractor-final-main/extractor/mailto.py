"""
mailto.py

Extract emails from mailto: links.
"""

from urllib.parse import unquote

from extractor.result import ExtractionResult
from extractor.validators import is_valid_email


class MailtoExtractor:

    def extract(self, page):
        result = ExtractionResult()

        if not page.success or not page.soup:
            return result

        for tag in page.soup.select("a[href^='mailto:']"):
            href = tag.get("href", "").strip()
            if not href:
                continue

            # Decode URL encoding (e.g. %40 to @)
            href = unquote(href)
            
            # Remove mailto prefix
            href = href.replace("mailto:", "")
            
            # Remove query string parameters (?subject=...)
            href = href.split("?")[0]

            # Split by comma or semicolon to handle multiple emails
            emails = href.replace(";", ",").split(",")

            for email in emails:
                email = email.strip().lower()
                if email and is_valid_email(email):
                    result.add_email(email, "Mailto", 100, page.final_url)

        return result