"""
worker.py

Processes a single website through the
Email Discovery Pipeline by delegating to Crawler.
"""

from engine.task import WebsiteTask
from crawler.crawler import Crawler
from crawler.downloader import Downloader
from extractor.extractor import Extractor

class Worker:
    def __init__(self):
        # Share a downloader and extractor instance per worker
        self.downloader = Downloader()
        self.extractor = Extractor()
        self.crawler = Crawler(downloader=self.downloader, extractor=self.extractor)

    def process(self, website):
        """
        Process a single website domain/URL.
        """
        task = WebsiteTask(url=website)
        try:
            task = self.crawler.crawl(task)
        except Exception as e:
            print(f"[WORKER ERROR] Fatal error processing {website}: {e}")
            task.finish("FAILED")
        return task