"""
contact_form.py

Detects contact forms so no-email sites can be classified accurately.
"""

from urllib.parse import urljoin

from extractor.result import ExtractionResult


class ContactFormExtractor:

    CONTACT_KEYWORDS = (
        "contact", "get in touch", "reach us", "message", "inquiry",
        "enquiry", "support", "customer service", "send"
    )

    def extract(self, page):
        result = ExtractionResult()

        if not page.success or not page.soup:
            return result

        page_text = page.soup.get_text(" ", strip=True).lower()
        page_url = page.final_url.lower()

        for form in page.soup.find_all("form"):
            form_text = form.get_text(" ", strip=True).lower()
            action = form.get("action", "").strip()
            action_url = urljoin(page.final_url, action) if action else page.final_url

            fields = " ".join(
                str(value).lower()
                for tag in form.find_all(["input", "textarea", "button"])
                for value in (
                    tag.get("name", ""),
                    tag.get("id", ""),
                    tag.get("placeholder", ""),
                    tag.get("aria-label", ""),
                    tag.get("type", ""),
                    tag.get_text(" ", strip=True),
                )
            )

            haystack = " ".join([page_url, page_text[:1000], form_text, action.lower(), fields])

            has_message_field = form.find("textarea") is not None or "message" in fields
            has_email_field = "email" in fields or "e-mail" in fields
            has_contact_keyword = any(keyword in haystack for keyword in self.CONTACT_KEYWORDS)

            if has_contact_keyword or (has_email_field and has_message_field):
                result.contact_forms.add(action_url)

        return result
