"""
result.py

Stores extraction results from a page.
"""

from dataclasses import dataclass, field
from typing import List, Set, Dict


@dataclass
class ExtractionResult:

    # Emails discovered
    emails: Set[str] = field(default_factory=set)

    # Detailed metadata for each email: email -> {"source": source, "confidence": conf, "url": url}
    email_details: Dict[str, Dict[str, any]] = field(default_factory=dict)

    # Internal links discovered
    links: Set[str] = field(default_factory=set)

    # PDF links
    pdf_links: Set[str] = field(default_factory=set)

    # Contact form URLs
    contact_forms: Set[str] = field(default_factory=set)

    # Optional metadata
    source: str = ""

    def add_email(self, email: str, source: str, confidence: int, url: str):
        """
        Add a discovered email with tracking details.
        """
        email = email.lower().strip()
        if not email:
            return
        self.emails.add(email)
        
        # Update or set details if higher confidence
        existing = self.email_details.get(email)
        if not existing or confidence > existing["confidence"]:
            self.email_details[email] = {
                "source": source,
                "confidence": confidence,
                "url": url
            }

    def merge(self, other):
        """
        Merge another ExtractionResult.
        """
        self.emails.update(other.emails)
        self.links.update(other.links)
        self.pdf_links.update(other.pdf_links)
        self.contact_forms.update(other.contact_forms)

        for email, detail in other.email_details.items():
            existing = self.email_details.get(email)
            if not existing or detail["confidence"] > existing["confidence"]:
                self.email_details[email] = detail

        return self