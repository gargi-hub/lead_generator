"""
result_writer.py

Writes crawl results incrementally to discovered_emails.xlsx,
no_email_websites.xlsx, and failed_websites.xlsx.
"""

import os
from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from config import (
    OUTPUT_FOLDER,
    DISCOVERED_EMAIL_FILE,
    NO_EMAIL_FILE,
    FAILED_WEBSITES_FILE
)


class ResultWriter:

    COLUMNS = [
        "Website",
        "Final URL",
        "Email",
        "Discovered By",
        "Confidence",
        "Status",
        "Response Time",
        "Pages Crawled",
        "Pages Failed",
        "Pages Blocked",
        "Contact Forms"
    ]

    def __init__(self):
        os.makedirs(OUTPUT_FOLDER, exist_ok=True)
        self.seen_emails = set()
        self.unsaved_emails_count = 0

        # Initialize/Load Workbooks
        self.discovered_wb, self.discovered_sheet = self._init_workbook(DISCOVERED_EMAIL_FILE)
        self.no_email_wb, self.no_email_sheet = self._init_workbook(NO_EMAIL_FILE)
        self.failed_wb, self.failed_sheet = self._init_workbook(FAILED_WEBSITES_FILE)

        self._load_existing_emails()

    def _init_workbook(self, filepath):
        if os.path.exists(filepath):
            try:
                wb = load_workbook(filepath)
                sheet = wb.active
                # Verify header
                first_row = [cell.value for cell in sheet[1]] if sheet.max_row >= 1 else []
                if len(first_row) >= len(self.COLUMNS) and first_row[0] == self.COLUMNS[0]:
                    return wb, sheet
                else:
                    print(f"[WRITER] Resetting columns for staging file: {filepath}")
            except (InvalidFileException, OSError, ValueError):
                print(f"WARNING: Existing result file {filepath} is invalid, creating new.")
        
        # Create new
        wb = Workbook()
        sheet = wb.active
        sheet.append(self.COLUMNS)
        wb.save(filepath)
        return wb, sheet

    def _load_existing_emails(self):
        """Load already discovered emails from discovered_emails.xlsx for global deduplication."""
        header = [cell.value for cell in self.discovered_sheet[1]]
        email_col = None

        for idx, name in enumerate(header, start=1):
            if name and name.lower() == "email":
                email_col = idx
                break

        if not email_col:
            return

        for row in self.discovered_sheet.iter_rows(min_row=2, min_col=email_col, max_col=email_col, values_only=True):
            cell = row[0]
            if cell:
                email = str(cell).strip().lower()
                if email and email != "no email found":
                    self.seen_emails.add(email)

    def append(self, task):
        """Append task results to the appropriate Excel files."""
        if task.status in ("DEAD_SITE", "FAILED"):
            row = [
                task.url,
                task.url,
                "No Email Found",
                "",
                "",
                task.status,
                task.response_time,
                task.pages_crawled,
                task.pages_failed,
                task.pages_blocked,
                len(task.contact_forms)
            ]
            self.failed_sheet.append(row)
            
        elif task.status in ("NO_EMAIL_FOUND", "BLOCKED_NO_EMAIL", "CONTACT_FORM_ONLY") or not task.emails:
            row = [
                task.url,
                task.final_url or task.url,
                "No Email Found",
                "",
                "",
                task.status,
                task.response_time,
                task.pages_crawled,
                task.pages_failed,
                task.pages_blocked,
                len(task.contact_forms)
            ]
            self.no_email_sheet.append(row)
            
        else:
            # Active site with discovered emails
            # Sort emails to ensure consistent output order
            for email in sorted(task.emails):
                email = email.lower().strip()
                if not email:
                    continue

                # Global deduplication: only keep first occurrence of email
                if email in self.seen_emails:
                    print(f"[WRITER] Skipping duplicate global email: {email}")
                    continue

                source_name = task.email_sources.get(email, "HTML")
                confidence = task.email_confidences.get(email, 90)
                source_url = task.email_urls.get(email, task.url)

                row = [
                    task.url,
                    source_url,
                    email,
                    source_name,
                    confidence,
                    task.status,
                    task.response_time,
                    task.pages_crawled,
                    task.pages_failed,
                    task.pages_blocked,
                    len(task.contact_forms)
                ]
                self.discovered_sheet.append(row)
                self.seen_emails.add(email)
                self.unsaved_emails_count += 1

        # Auto-save after every 100 new emails are processed
        if self.unsaved_emails_count >= 100:
            print(f"[WRITER] Auto-saving after processing {self.unsaved_emails_count} new emails...")
            self.save()

    def save(self):
        """Save all three workbooks to disk."""
        self.discovered_wb.save(DISCOVERED_EMAIL_FILE)
        self.no_email_wb.save(NO_EMAIL_FILE)
        self.failed_wb.save(FAILED_WEBSITES_FILE)
        self.unsaved_emails_count = 0

    def close(self):
        """Save and close all workbooks."""
        self.save()
        self.discovered_wb.close()
        self.no_email_wb.close()
        self.failed_wb.close()
