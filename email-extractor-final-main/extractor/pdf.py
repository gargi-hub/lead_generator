"""
pdf.py

Extracts emails from PDF files linked on the web page.
"""

import io
import re
import requests
import urllib3
from pypdf import PdfReader

from config import HEADERS
from extractor.result import ExtractionResult
from extractor.validators import is_valid_email

# Disable SSL verification warnings for PDF downloads as well
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


class PDFExtractor:

    EMAIL_REGEX = re.compile(
        r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}"
    )

    def __init__(self):
        # Keep track of PDFs we've already parsed for this domain to avoid duplicate downloads
        self.crawled_pdfs = set()

    def extract(self, page):
        result = ExtractionResult()

        if not page.success:
            return result

        # page.pdf_links is pre-populated during page.parse()
        for pdf_url in page.pdf_links:
            if pdf_url in self.crawled_pdfs:
                continue

            self.crawled_pdfs.add(pdf_url)
            print(f"[PDF] Downloading and extracting: {pdf_url}")

            try:
                # Download PDF bytes. Bypassing SSL errors is critical.
                response = requests.get(
                    pdf_url,
                    headers=HEADERS,
                    timeout=15,
                    verify=False
                )
                if response.status_code != 200:
                    continue

                pdf_file = io.BytesIO(response.content)
                reader = PdfReader(pdf_file)
                
                text = ""
                for pdf_page in reader.pages:
                    text_content = pdf_page.extract_text()
                    if text_content:
                        text += text_content + "\n"

                emails = self.EMAIL_REGEX.findall(text)
                for email in emails:
                    email = email.lower().strip()
                    if is_valid_email(email):
                        result.add_email(email, "PDF", 80, pdf_url)

            except Exception as e:
                print(f"[PDF ERROR] Failed to download or parse PDF {pdf_url}: {e}")

        return result