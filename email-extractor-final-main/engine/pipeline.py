"""
pipeline.py

Coordinates the complete email discovery pipeline.
"""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from engine.worker import Worker
from processor import prepare_websites
from storage.result_writer import ResultWriter

from config import (
    MAX_WORKERS,
    RESULT_BATCH_SIZE,
    URL_COLUMN
)


class Pipeline:

    def __init__(self):
        self.writer = ResultWriter()

    def run(self):

        print("=" * 60)
        print("Preparing Websites...")
        print("=" * 60)

        df = prepare_websites()

        websites = (
            df[URL_COLUMN]
            .dropna()
            .astype(str)
            .str.strip()
            .loc[lambda s: s != ""]
            .tolist()
        )

        total = len(websites)

        if total == 0:
            print("No websites found.")
            return []

        print(f"Websites to process : {total}")

        results = []
        completed = 0
        interrupted = False

        print("\nStarting Workers...\n")

        executor = ThreadPoolExecutor(max_workers=MAX_WORKERS)
        futures = {}

        try:
            # Submit an initial window of tasks up to MAX_WORKERS
            idx = 0
            while idx < total and len(futures) < MAX_WORKERS:
                website = websites[idx]
                future = executor.submit(Worker().process, website)
                futures[future] = website
                idx += 1

            # As futures complete, submit new ones to keep the window full
            while futures:
                done, _ = wait(futures.keys(), return_when=FIRST_COMPLETED)

                for future in done:

                    website = futures.pop(future)
                    completed += 1

                    try:
                        task = future.result()

                        results.append(task)
                        self.writer.append(task)

                        if task.status == "DEAD_SITE":
                            result_text = "DEAD SITE"
                        elif task.emails:
                            result_text = f"EMAIL FOUND ({len(task.emails)} emails)"
                        elif task.status == "BLOCKED_NO_EMAIL":
                            result_text = "BLOCKED / NO EMAIL FOUND"
                        elif task.status == "NO_EMAIL_FOUND":
                            result_text = "NO EMAIL FOUND"
                        else:
                            result_text = task.status

                        print(
                            f"[{completed}/{total}] "
                            f"{website} -> {result_text} "
                            f"(Pages: {task.pages_crawled}, "
                            f"Blocked: {task.pages_blocked}, "
                            f"Emails: {len(task.emails)})"
                        )

                        if completed % RESULT_BATCH_SIZE == 0:
                            self.writer.save()
                            print(f"Saved {completed}/{total} results...")

                    except Exception as e:
                        print(f"\n[PIPELINE ERROR]")
                        print(f"Website : {website}")
                        print(f"Reason  : {type(e).__name__}: {e}")

                    # Submit next website if available
                    if idx < total:
                        next_site = websites[idx]
                        next_future = executor.submit(Worker().process, next_site)
                        futures[next_future] = next_site
                        idx += 1

        except KeyboardInterrupt:
            interrupted = True
            print("\n[PIPELINE] Interrupted by user. Saving completed results...")
            for future in futures:
                future.cancel()
        finally:
            executor.shutdown(wait=not interrupted, cancel_futures=True)
            self.writer.close()

        print("\n" + "=" * 60)
        print("Pipeline Interrupted" if interrupted else "Pipeline Finished Successfully")
        print(f"Processed : {completed}")
        print("Results Saved")
        print("=" * 60)

        return results
