"""
priority_queue.py

Smart URL priority manager.
"""

import heapq
from urllib.parse import urlparse


class PriorityQueue:

    def __init__(self):

        self.heap = []

        self.seen = set()

    # ===================================================
    # Add URL
    # ===================================================

    def push(self, url, priority, depth=0):

        if not url:
            return

        url = self.normalize(url)

        if url in self.seen:
            return

        self.seen.add(url)

        heapq.heappush(
            self.heap,
            (-priority, depth, url)
        )

    # ===================================================
    # Get Next URL
    # ===================================================

    def pop(self):

        if not self.heap:
            return None

        _, depth, url = heapq.heappop(self.heap)

        return url, depth

    # ===================================================
    # Queue Empty?
    # ===================================================

    def empty(self):

        return len(self.heap) == 0

    # ===================================================
    # Queue Size
    # ===================================================

    def size(self):

        return len(self.heap)

    # ===================================================
    # Normalize URL
    # ===================================================

    @staticmethod
    def normalize(url):

        url = url.strip()

        if url.endswith("/"):
            url = url[:-1]

        return url

    # ===================================================
    # URL Priority
    # ===================================================

    @staticmethod
    def score(url):

        path = urlparse(url).path.lower()

        keywords = {

            "contact": 100,
            "contact-us": 100,
            "contact-me": 100,
            "get-in-touch": 98,
            "reach-us": 98,

            "about": 95,
            "about-us": 95,
            "company": 92,

            "team": 90,
            "staff": 90,
            "leadership": 88,
            "management": 88,

            "support": 85,
            "help": 84,
            "customer-service": 84,
            "security.txt": 84,
            "humans.txt": 82,

            "careers": 75,
            "jobs": 75,

            "privacy": 60,
            "legal": 60,
            "terms": 60,

            "sitemap": 55,

            "blog": 15,
            "news": 15,

            "products": 10,
            "services": 10,
            "portfolio": 10
        }

        if path in ("", "/"):
            return 110

        for keyword, score in keywords.items():

            if keyword in path:

                return score

        return 20

    # ===================================================
    # Push Automatically
    # ===================================================

    def push_auto(self, url, depth=0):

        self.push(

            url,

            self.score(url),

            depth

        )
