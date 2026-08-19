"""
extractor/validators.py

Shared email validation helpers.
"""

INVALID_PREFIXES = (
    "example@", "yourname@", "email@", "username@",
    "test@", "sample@", "noreply@", "no-reply@",
    # Placeholder patterns
    "user@", "name@", "info@example", "mail@example",
    "placeholder@", "demo@", "fake@", "dummy@",
    "your@", "youremail@", "youremailhere@",
)

INVALID_DOMAINS = (
    "example.com", "domain.com", "email.com",
    "test.com", "localhost", "sentry.io", "wixpress.com",
    # Common placeholder domains
    "example.org", "example.net", "example.co",
    "yourdomain.com", "mydomain.com", "website.com",
    "companyname.com", "company.com", "businessname.com",
    "mailinator.com", "guerrillamail.com", "tempmail.com",
    "placeholder.com", "domain.org", "domain.net",
)

INVALID_DOMAIN_SUFFIXES = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".bmp",
    ".js", ".mjs", ".css", ".json", ".map",
    ".woff", ".woff2", ".ttf", ".eot",
    ".mp4", ".webm", ".avi",
)

# Placeholder local-part patterns (exact or fuzzy matches)
PLACEHOLDER_LOCAL_PARTS = (
    "email", "e-mail", "name", "fullname", "full-name",
    "username", "user", "yourname", "your-name",
    "youremail", "your-email", "yourmail", "your-mail",
    "placeholder", "demo", "sample", "test", "fake", "dummy",
    "entermail", "enteremail", "typeemail", "typemail",
    "mailhere", "emailhere",
)

# Bracket/template wrappers that hint at a placeholder, e.g. {email}, [email]
PLACEHOLDER_WRAPPERS = (
    ("{", "}"),
    ("[", "]"),
    ("(", ")"),
    ("<", ">"),
)


def _has_placeholder_wrapper(email: str) -> bool:
    """Return True if the local part or domain is wrapped in bracket placeholders."""
    for open_b, close_b in PLACEHOLDER_WRAPPERS:
        if open_b in email and close_b in email:
            return True
    return False


def _is_placeholder_local_part(local: str) -> bool:
    """
    Return True if the local part looks like a template placeholder:
      - Exact match against known placeholder words
      - Surrounded by bracket-style wrappers
      - Looks like an HTML/template variable e.g. {{email}}, ${email}
    """
    cleaned = local.strip("{}[]()<>$# ")

    if cleaned.lower() in PLACEHOLDER_LOCAL_PARTS:
        return True

    # Template variable syntax: {{var}}, ${var}, #{var}, %{var}
    if (
        (local.startswith("{{") and local.endswith("}}"))
        or (local.startswith("${") and local.endswith("}"))
        or (local.startswith("#{") and local.endswith("}"))
        or (local.startswith("%{") and local.endswith("}"))
    ):
        return True

    return False


def _is_placeholder_domain(domain: str) -> bool:
    """
    Return True if the domain looks like a placeholder:
      - Wrapped in brackets
      - Matches known placeholder domain words
    """
    cleaned = domain.strip("{}[]()<>$# ")

    PLACEHOLDER_DOMAIN_WORDS = (
        "domain", "yourdomain", "mydomain", "website",
        "example", "company", "companyname", "businessname",
        "placeholder", "hostname", "host", "sitename", "yoursite",
    )

    # Check bare word before any TLD
    base = cleaned.split(".")[0].lower()
    if base in PLACEHOLDER_DOMAIN_WORDS:
        return True

    for open_b, close_b in PLACEHOLDER_WRAPPERS:
        if cleaned.startswith(open_b) and cleaned.endswith(close_b):
            return True

    return False


def is_valid_email(email: str) -> bool:

    if not email or "@" not in email:
        return False

    if len(email) > 254:
        return False

    email = email.strip().lower()

    # ── Bracket/template wrapper check (whole address) ───────────
    if _has_placeholder_wrapper(email):
        return False

    if email.startswith(INVALID_PREFIXES):
        return False

    local_part = email.split("@", 1)[0]
    domain = email.rsplit("@", 1)[-1]

    # ── Placeholder local-part check ─────────────────────────────
    if _is_placeholder_local_part(local_part):
        return False

    # ── Domain checks ─────────────────────────────────────────────
    if domain in INVALID_DOMAINS:
        return False

    if domain.endswith(INVALID_DOMAIN_SUFFIXES):
        return False

    if _is_placeholder_domain(domain):
        return False

    # ── Numeric-only local part (e.g. 123xxx) ────────────────────
    if local_part.rstrip("x").isdigit():
        return False

    return True