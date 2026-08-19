"""
cloudflare.py
Decodes Cloudflare's email-obfuscation ("email protection") markup.

Cloudflare replaces visible mailto/email text with a hex-encoded,
XOR-obfuscated string stored in a data-cfemail attribute (or in the
`/cdn-cgi/l/email-protection#...` href fragment). A plain regex over
page.html will never find these, because there is no literal '@'
address in the markup - only the encoded hex.
"""

import re
from bs4 import BeautifulSoup

from extractor.result import ExtractionResult
from extractor.validators import is_valid_email


class CloudflareExtractor:

    # Matches the hex fragment in /cdn-cgi/l/email-protection#<hex>
    HREF_HEX_REGEX = re.compile(r"/cdn-cgi/l/email-protection#([a-fA-F0-9]+)")

    def extract(self, page):

        result = ExtractionResult()

        if not page.success or not page.soup:
            return result

        encoded_values = set()

        # Case 1: elements carrying data-cfemail="..."
        for tag in page.soup.select("[data-cfemail]"):
            value = tag.get("data-cfemail", "").strip()
            if value:
                encoded_values.add(value)

        # Case 2: <a href="/cdn-cgi/l/email-protection#....">
        for tag in page.soup.select("a[href*='cdn-cgi/l/email-protection']"):
            href = tag.get("href", "")
            match = self.HREF_HEX_REGEX.search(href)
            if match:
                encoded_values.add(match.group(1))

        for encoded in encoded_values:
            decoded = self._decode_cfemail(encoded)
            if decoded:
                decoded = decoded.lower().strip()
                if is_valid_email(decoded):
                    result.add_email(decoded, "Obfuscated", 75, page.final_url)

        return result

    @staticmethod
    def _decode_cfemail(encoded):
        """
        Decode Cloudflare's obfuscated email hex string.
        First byte is the XOR key; every subsequent byte pair,
        XORed against the key, gives one decoded character.
        """
        try:
            if len(encoded) < 4 or len(encoded) % 2 != 0:
                return None

            key = int(encoded[:2], 16)
            decoded_chars = []

            for i in range(2, len(encoded), 2):
                byte = int(encoded[i:i + 2], 16)
                decoded_chars.append(chr(byte ^ key))

            return "".join(decoded_chars)

        except (ValueError, IndexError):
            return None