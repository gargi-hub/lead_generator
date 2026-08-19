"""
extractor.py

Master extraction engine.

Coordinates all extraction modules.
"""

from extractor.result import ExtractionResult

# Individual extractors
from extractor.html_extractor import HTMLExtractor
from extractor.mailto import MailtoExtractor
from extractor.footer import FooterExtractor
from extractor.schema import SchemaExtractor
from extractor.javascript import JavaScriptExtractor
from extractor.pdf import PDFExtractor
from extractor.cloudflare import CloudflareExtractor
from extractor.obfuscated import ObfuscatedExtractor
from extractor.contact_form import ContactFormExtractor


class Extractor:
    """
    Master extraction pipeline.

    Every extractor receives the Page object
    and returns an ExtractionResult.
    """

    def __init__(self):

        self.extractors = [

            HTMLExtractor(),

            MailtoExtractor(),

            FooterExtractor(),

            SchemaExtractor(),

            JavaScriptExtractor(),

            PDFExtractor(),

            CloudflareExtractor(),
            
            ObfuscatedExtractor(),

            ContactFormExtractor()

        ]

    # =====================================================
    # Extract Everything
    # =====================================================

    def extract(self, page):

        result = ExtractionResult()

        # Skip failed downloads
        if not page.success:

            return result

        # Execute every extractor
        for extractor in self.extractors:

            try:

                partial = extractor.extract(page)

                if partial:

                    result.merge(partial)

            except Exception:

                # Never let one extractor
                # crash the pipeline
                continue

        return result
