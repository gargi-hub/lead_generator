"""
task.py

Represents a single website crawl task.
"""

from dataclasses import dataclass, field
from typing import Set, List, Dict
import heapq
import time


@dataclass
class WebsiteTask:
    """
    Stores the complete state of one website
    during the discovery process.
    """

    # =====================================================
    # BASIC INFO
    # =====================================================

    url: str

    domain: str = ""

    # =====================================================
    # PRIORITY QUEUE
    # =====================================================

    queue: List = field(default_factory=list)

    # =====================================================
    # VISITED URLS
    # =====================================================

    visited: Set[str] = field(default_factory=set)

    # =====================================================
    # DISCOVERED EMAILS
    # =====================================================

    emails: Set[str] = field(default_factory=set)

    # =====================================================
    # SOURCE TRACKING
    # =====================================================

    email_sources: Dict[str, str] = field(default_factory=dict)
    email_confidences: Dict[str, int] = field(default_factory=dict)
    email_urls: Dict[str, str] = field(default_factory=dict)

    # =====================================================
    # PDF LINKS
    # =====================================================

    pdf_links: Set[str] = field(default_factory=set)

    # =====================================================
    # CONTACT FORMS
    # =====================================================

    contact_forms: Set[str] = field(default_factory=set)

    # =====================================================
    # CRAWL STATS
    # =====================================================

    pages_crawled: int = 0

    pages_failed: int = 0

    pages_blocked: int = 0

    # =====================================================
    # STATUS
    # =====================================================

    status: str = "PENDING"

    found_email: bool = False

    # =====================================================
    # TIMING / RESPONSE TIME
    # =====================================================

    start_time: float = field(default_factory=time.time)

    end_time: float = 0

    response_time: float = 0.0

    final_url: str = ""

    homepage_status_code: int = 0

    homepage_blocked: bool = False

    # 429/503 on the homepage. Different from blocked: it means come back
    # later, not "this site has no email".
    homepage_rate_limited: bool = False

    # =====================================================
    # QUEUE METHODS
    # =====================================================

    def push_url(self, priority: int, url: str):
        """
        Add URL to priority queue.
        """

        if url in self.visited:
            return

        heapq.heappush(
            self.queue,
            (-priority, url)
        )

    def pop_url(self):
        """
        Return highest-priority URL.
        """

        if not self.queue:
            return None

        _, url = heapq.heappop(self.queue)

        return url

    def has_urls(self):
        """
        Check whether queue contains URLs.
        """

        return len(self.queue) > 0

    # =====================================================
    # VISITED
    # =====================================================

    def mark_visited(self, url: str):
        """
        Mark URL as visited.
        """

        self.visited.add(url)

    # =====================================================
    # EMAILS
    # =====================================================

    def add_email(self, email: str, source: str, confidence: int, source_url: str):
        """
        Store discovered email with source tracking and confidence.
        Duplicate emails on the same site are resolved by keeping the one
        with the highest confidence.
        """
        email = email.lower().strip()
        if not email:
            return

        self.emails.add(email)
        self.found_email = True

        existing_conf = self.email_confidences.get(email, -1)
        if confidence > existing_conf:
            self.email_sources[email] = source
            self.email_confidences[email] = confidence
            self.email_urls[email] = source_url

    # =====================================================
    # PDF
    # =====================================================

    def add_pdf(self, pdf_url: str):
        """
        Store PDF URL.
        """

        self.pdf_links.add(pdf_url)

    # =====================================================
    # CONTACT FORM
    # =====================================================

    def add_contact_form(self, url: str):
        """
        Store contact form URL.
        """

        self.contact_forms.add(url)

    # =====================================================
    # PAGE STATS
    # =====================================================

    def page_success(self):
        """
        Increment successful page count.
        """

        self.pages_crawled += 1

    def page_failed(self):
        """
        Increment failed page count.
        """

        self.pages_failed += 1

    def page_blocked(self):
        """
        Increment blocked page count.
        """

        self.pages_blocked += 1

    # =====================================================
    # FINISH
    # =====================================================

    def finish(self, status="DONE"):
        """
        Finish crawl.
        """

        self.status = status

        self.end_time = time.time()

    # =====================================================
    # ELAPSED TIME
    # =====================================================

    @property
    def elapsed_time(self):
        """
        Crawl duration.
        """

        if self.end_time == 0:

            return round(
                time.time() - self.start_time,
                2
            )

        return round(
            self.end_time - self.start_time,
            2
        )

    # =====================================================
    # SUMMARY
    # =====================================================

    def summary(self):
        """
        Return crawl summary.
        """

        return {
            "url": self.url,
            "status": self.status,
            "emails": list(self.emails),
            "pages_crawled": self.pages_crawled,
            "pages_failed": self.pages_failed,
            "pages_blocked": self.pages_blocked,
            "final_url": self.final_url,
            "homepage_status_code": self.homepage_status_code,
            "homepage_blocked": self.homepage_blocked,
            "homepage_rate_limited": self.homepage_rate_limited,
            "elapsed_time": self.elapsed_time,
            "contact_forms": self.contact_forms,
            "pdf_links": list(self.pdf_links)
        }
