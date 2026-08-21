import concurrent.futures
from urllib.parse import urljoin, urlparse
import traceback

from crawler.downloader import Downloader
from extractor.extractor import Extractor
from engine.priority_queue import PriorityQueue
from config import (
    CRAWLER_PAGE_WORKERS,
    CRAWL_DEPTH,
    MAX_CONTACT_PAGES,
    MAX_PAGES,
)

# FAST MODE — the whole crawl is: homepage, then the contact page, and stop.
#
#   * Header and footer are part of the homepage DOM, so they are read without
#     any extra request. Most sites therefore cost exactly ONE download.
#   * If the homepage yields an email we return immediately and never fetch the
#     contact page at all.
#   * Otherwise we follow the contact link the homepage actually shows (it is
#     guaranteed to exist), and only probe these paths blindly when there is no
#     such link — a blind probe on a site without /contact costs a slow 404.
#   * about / team / careers / privacy / terms are NOT visited. If an address is
#     not on the homepage or the contact page, the site is left empty.
SEED_PATHS = [
    "contact", "contact-us",
]

# Substrings that mark a homepage link as a contact page worth following.
CONTACT_HINTS = ("contact", "get-in-touch", "getintouch", "reach-us", "connect")

class Crawler:
    def __init__(self, downloader=None, extractor=None):
        self.downloader = downloader or Downloader()
        self.extractor = extractor or Extractor()

    def crawl(self, task):
        """
        Run the crawling process for a single WebsiteTask.
        Updates task in-place and returns it.
        """
        print(f"[CRAWLER] Starting crawl for {task.url}")
        queue = PriorityQueue()

        # Step 1: Download the homepage first to establish base URL and domain
        homepage_url = task.url
        task.mark_visited(homepage_url)
        
        page = self.downloader.download(homepage_url, allow_alternates=True,
                                        use_cf_bypass=True)
        task.homepage_status_code = page.status_code
        task.homepage_rate_limited = getattr(page, "rate_limited", False)
        if not page.success:
            # "Too many requests" is not a dead site. Saying so would write the
            # store off as having no email and checkpoint it as done, when all
            # that happened is we knocked too often. It comes back in a retry
            # round instead - see email_extract_core.run_extraction.
            if task.homepage_rate_limited:
                task.finish("RATE_LIMITED")
                return task
            print(f"[CRAWLER] Homepage failed for {homepage_url}. Ending crawl.")
            task.page_failed()
            task.finish("DEAD_SITE")
            return task

        # A 429/503 body is a rate-limit notice, not a website: there is no
        # point extracting from it, and every page after it would be one too.
        if task.homepage_rate_limited:
            task.final_url = page.final_url
            task.homepage_blocked = page.blocked
            task.finish("RATE_LIMITED")
            return task

        task.page_success()
        if page.blocked:
            task.page_blocked()
        
        # Save response time of homepage for status report
        task.response_time = page.response_time
        task.final_url = page.final_url
        task.homepage_blocked = page.blocked

        # Extract homepage data
        try:
            result = self.extractor.extract(page)
            self._merge_result_to_task(task, result, page)
        except Exception as e:
            print(f"[CRAWLER] Error extracting homepage {homepage_url}: {e}")

        # Establish final base URL and domain
        final_homepage_url = page.final_url
        try:
            parsed_base = urlparse(final_homepage_url)
            base_domain = parsed_base.netloc.lower().lstrip("www.")
        except Exception as e:
            print(f"[CRAWLER] Error parsing final URL {final_homepage_url}: {e}")
            task.finish("INVALID_URL")
            return task

        if not base_domain:
            task.finish("INVALID_URL")
            return task

        # STOP HERE if the homepage already gave us an address. Header and footer
        # are part of the homepage DOM, so this is the common case — and it means
        # most sites cost exactly ONE request.
        if task.emails:
            task.finish("EMAIL_FOUND")
            print(f"[CRAWLER DONE] {task.url} -> EMAIL_FOUND on homepage "
                  f"({len(task.emails)} email(s), 1 page)")
            return task

        # Step 2: the contact page. Prefer the link the homepage actually shows —
        # it is guaranteed to exist. Only when the homepage exposes no contact
        # link do we fall back to probing /contact and /contact-us blindly, which
        # costs a slow 404 on the sites that don't have them.
        seeded = 0
        for link in (page.internal_links or []):
            if seeded >= MAX_CONTACT_PAGES:
                break
            if not any(h in link.lower() for h in CONTACT_HINTS):
                continue
            try:
                if urlparse(link).netloc.lower().lstrip("www.") != base_domain:
                    continue
            except Exception:
                continue
            queue.push_auto(link, depth=1)
            seeded += 1

        if not seeded:
            for path in SEED_PATHS:
                seed_url = urljoin(final_homepage_url, path)
                try:
                    parsed_seed = urlparse(seed_url)
                    if parsed_seed.netloc.lower().lstrip("www.") == base_domain:
                        queue.push_auto(seed_url, depth=1)
                except Exception:
                    continue

        # Step 3: Concurrent crawl loop for remaining pages
        max_workers = CRAWLER_PAGE_WORKERS
        active_futures = {}

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            while active_futures or not queue.empty():
                if task.emails or self._should_stop_blocked(task):
                    break            # found one — nothing else is worth fetching

                # Enqueue new download requests up to concurrency limit and page limit
                while not queue.empty() and len(active_futures) < max_workers:
                    if task.pages_crawled + len(active_futures) >= MAX_PAGES:
                        break

                    popped = queue.pop()
                    if popped is None:
                        break

                    url, depth = popped
                    if url in task.visited:
                        continue

                    # Double check same-domain
                    try:
                        parsed_url = urlparse(url)
                        if parsed_url.netloc.lower().lstrip("www.") != base_domain:
                            continue
                    except Exception:
                        continue

                    task.mark_visited(url)
                    future = executor.submit(self.downloader.download, url)
                    active_futures[future] = (url, depth)

                if not active_futures:
                    break

                # Wait for at least one download to complete
                done, _ = concurrent.futures.wait(
                    active_futures.keys(),
                    return_when=concurrent.futures.FIRST_COMPLETED
                )

                for future in done:
                    url, depth = active_futures.pop(future)
                    try:
                        downloaded_page = future.result()
                    except Exception as e:
                        print(f"[CRAWLER] Thread download exception for {url}: {e}")
                        task.page_failed()
                        continue

                    if not downloaded_page.success:
                        task.page_failed()
                        continue

                    task.page_success()
                    if downloaded_page.blocked:
                        task.page_blocked()

                    # Run extraction on downloaded page
                    try:
                        extracted_result = self.extractor.extract(downloaded_page)
                        self._merge_result_to_task(task, extracted_result, downloaded_page)
                    except Exception as e:
                        print(f"[CRAWLER] Extraction error for {url}: {e}")
                        traceback.print_exc()

                    if task.emails or self._should_stop_blocked(task):
                        break

                    if downloaded_page.blocked:
                        continue

                    # Queue links from this page if depth < CRAWL_DEPTH
                    if depth < CRAWL_DEPTH:
                        for link in downloaded_page.internal_links:
                            if link not in task.visited:
                                queue.push_auto(link, depth=depth + 1)

        # Step 4: recovery fallback for sites the crawl left empty — Google
        # search only, and only when it is explicitly switched on. Nothing is
        # invented for a site with no findable address.
        if not task.emails and task.pages_crawled > 0:
            try:
                from engine.fallback import apply_fallbacks
                # Derive the domain from the final URL's netloc (fallback.clean_domain
                # strips 'www.' safely), not the crawler's lstrip-based base_domain.
                fb_netloc = urlparse(task.final_url or task.url).netloc or base_domain
                apply_fallbacks(task, fb_netloc)
            except Exception as e:
                print(f"[CRAWLER] Fallback error for {base_domain}: {e}")

        # Set final crawl status
        if task.pages_crawled == 0 and task.pages_failed > 0:
            task.finish("DEAD_SITE")
        elif task.emails:
            task.finish("EMAIL_FOUND")
        elif task.contact_forms:
            task.finish("CONTACT_FORM_ONLY")
        elif task.homepage_blocked and task.pages_crawled < 3:
            # Only mark as BLOCKED if homepage was blocked and we barely crawled
            task.finish("BLOCKED_NO_EMAIL")
        else:
            task.finish("NO_EMAIL_FOUND")

        print(f"[CRAWLER DONE] {task.url} -> {task.status} (Pages: {task.pages_crawled}, Failed: {task.pages_failed}, Blocked: {task.pages_blocked}, Emails: {len(task.emails)})")
        return task

    def _should_stop_blocked(self, task):
        """Give up early on a site that is just serving us block pages.

        With the fast crawl there are only ever a couple of pages, so the old
        '20 pages, 90% blocked' rule could never fire. Blocked homepage + every
        page so far blocked + still nothing found is enough."""
        return (
            not task.emails
            and task.homepage_blocked
            and task.pages_crawled > 0
            and task.pages_blocked >= task.pages_crawled
        )

    def _merge_result_to_task(self, task, result, page):
        """
        Merge extraction results (emails, pdfs, contact forms) into the task state.
        """
        # Save response time of the page if it has emails
        if result.emails:
            task.response_time = page.response_time

        # Merge discovered emails with source tracking
        for email, detail in result.email_details.items():
            task.add_email(
                email=email,
                source=detail["source"],
                confidence=detail["confidence"],
                source_url=detail.get("url", page.final_url)
            )

        # Merge PDFs and Contact forms
        for pdf in result.pdf_links:
            task.add_pdf(pdf)

        for form in result.contact_forms:
            task.add_contact_form(form)
