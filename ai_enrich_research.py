#!/usr/bin/env python3
"""
Website research for AI enrichment — the "look at the actual site" step.

The old enrichment only saw the CSV row, so the AI could only paraphrase the
category ("I saw you sell bakery products"). This module gives the AI real
material: it fetches the homepage plus a couple of key inner pages (about /
services / pricing) and extracts the things a technology consultant would glance
at before an outreach call:

  * what the business says it does      (title, meta, H1/H2, visible copy)
  * how a visitor is meant to convert   (nav labels, CTA/button text, forms,
                                         booking, cart/checkout)
  * quick technical/quality signals     (platform, mobile viewport, page weight,
                                         image count, blog, social, phone/email)

It returns BOTH a structured dict (for scoring/columns) and a compact text
"brief" that drops straight into the LLM prompt. It never raises — a dead or slow
site just comes back with status set, so a batch keeps going.

Uses requests + BeautifulSoup (already project deps). This is deliberately a
shallow, cheap fetch (homepage + <=2 inner pages), NOT the deep email crawler.
"""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# A normal-looking desktop UA; a lot of sites 403 the python-requests default.
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
_HEADERS = {"User-Agent": _UA, "Accept-language": "en-US,en;q=0.9"}

# How much visible copy we keep per page / in total (keeps prompt cost sane).
_PER_PAGE_CHARS = 1400
_TOTAL_BODY_CHARS = 3200

# Inner links worth a second fetch, in priority order. We follow the first few
# that match — about/services/pricing tell the AI what to pitch far better than
# the homepage hero alone.
_INNER_PATTERNS = [
    r"\b(about|who-we-are|our-story|company)\b",
    r"\b(service|services|what-we-do|solutions|offerings)\b",
    r"\b(pricing|plans|packages|rates)\b",
    r"\b(work|portfolio|projects|case-stud)\b",
    r"\b(menu|shop|products|store)\b",
]

# Words that signal a real conversion path (CTA) vs. just navigation.
_CTA_WORDS = [
    "book", "buy", "shop", "order", "get started", "get a quote", "quote",
    "contact", "sign up", "signup", "subscribe", "schedule", "reserve",
    "request", "demo", "start", "join", "apply", "donate", "checkout",
    "add to cart", "call now", "get in touch", "free trial", "download",
]
_BOOKING_WORDS = ["book", "appointment", "schedule", "reserve", "reservation",
                  "calendly", "acuity", "booking", "make an appointment"]
_CART_WORDS = ["add to cart", "cart", "checkout", "shop now", "buy now",
               "add to bag", "my basket"]

_PLATFORM_SIGNS = [
    ("Squarespace", ["squarespace.com", "static1.squarespace", "sqs_"]),
    ("Shopify", ["cdn.shopify.com", "myshopify.com", "shopify"]),
    ("Wix", ["wixsite.com", "wix.com", "_wix", "parastorage"]),
    ("WordPress", ["wp-content", "wp-includes", "/wp-json"]),
    ("Webflow", ["webflow.io", "assets.website-files.com"]),
    ("BigCommerce", ["bigcommerce.com"]),
    ("Wordpress/WooCommerce", ["woocommerce"]),
]

_SOCIAL_HOSTS = ("facebook.com", "instagram.com", "twitter.com", "x.com",
                 "linkedin.com", "youtube.com", "tiktok.com", "pinterest.com")


def normalize_url(url) -> str | None:
    u = str(url or "").strip()
    if not u:
        return None
    if not u.lower().startswith(("http://", "https://")):
        u = "https://" + u.lstrip("/")
    return u


def _clean_text(node) -> str:
    txt = node.get_text(" ", strip=True) if node else ""
    return re.sub(r"\s+", " ", txt).strip()


def _fetch(session, url, timeout):
    """GET one URL. Returns (final_url, html) or (None, None) on any failure."""
    try:
        r = session.get(url, timeout=timeout, allow_redirects=True)
        ctype = r.headers.get("Content-Type", "")
        if r.status_code >= 400 or ("html" not in ctype and "text" not in ctype):
            return None, None
        return r.url, r.text
    except Exception:
        return None, None


def _pick_inner_links(soup, base_url, homepage_host, want):
    """Choose up to `want` inner pages (about/services/pricing/...) to fetch."""
    scored = []
    seen = set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        full = urljoin(base_url, href)
        host = urlparse(full).netloc.lower().replace("www.", "")
        if host != homepage_host:          # stay on-site
            continue
        full = full.split("#")[0]
        if full in seen:
            continue
        hay = (href + " " + _clean_text(a)).lower()
        for rank, pat in enumerate(_INNER_PATTERNS):
            if re.search(pat, hay):
                scored.append((rank, full))
                seen.add(full)
                break
    scored.sort(key=lambda t: t[0])
    return [u for _, u in scored[:want]]


def _detect_platform(html_blob: str) -> str:
    low = html_blob.lower()
    for name, signs in _PLATFORM_SIGNS:
        if any(s in low for s in signs):
            return name
    return ""


def _extract_signals(soup, html_blob, text_blob):
    low_html = html_blob.lower()
    low_text = text_blob.lower()

    cta_texts, social = [], set()
    for tag in soup.find_all(["a", "button"]):
        label = _clean_text(tag)
        if not label or len(label) > 40:
            continue
        ll = label.lower()
        if any(w in ll for w in _CTA_WORDS):
            cta_texts.append(label)
        href = (tag.get("href") or "").lower()
        for host in _SOCIAL_HOSTS:
            if host in href:
                social.add(host.split(".")[0])

    nav_texts = []
    for nav in soup.find_all(["nav"]):
        for a in nav.find_all("a"):
            t = _clean_text(a)
            if t and len(t) < 30:
                nav_texts.append(t)
    # de-dup, keep order
    nav_texts = list(dict.fromkeys(nav_texts))[:14]
    cta_texts = list(dict.fromkeys(cta_texts))[:10]

    has_form = bool(soup.find("form")) or ("<form" in low_html)
    has_booking = any(w in low_text for w in _BOOKING_WORDS) or \
        any(h in low_html for h in ("calendly", "acuityscheduling", "squareup.com/appointments"))
    has_cart = any(w in low_text for w in _CART_WORDS) or "add-to-cart" in low_html
    has_blog = "blog" in low_html or "/journal" in low_html or bool(soup.find("article"))
    has_phone = bool(re.search(r"tel:\+?\d", low_html)) or \
        bool(re.search(r"\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}", text_blob))
    has_email = "mailto:" in low_html
    mobile_viewport = bool(soup.find("meta", attrs={"name": "viewport"}))
    has_video = bool(soup.find(["video"])) or "youtube.com/embed" in low_html \
        or "player.vimeo" in low_html
    num_images = len(soup.find_all("img"))

    return {
        "nav_texts": nav_texts,
        "cta_texts": cta_texts,
        "social": sorted(social),
        "has_contact_form": has_form,
        "has_booking": has_booking,
        "has_ecommerce_cart": has_cart,
        "has_blog": has_blog,
        "has_phone": has_phone,
        "has_email": has_email,
        "mobile_viewport": mobile_viewport,
        "has_video": has_video,
        "num_images": num_images,
    }


def research_site(url, max_pages: int = 3, timeout: int = 10) -> dict:
    """Fetch + analyse one site. Returns a dict (never raises).

    status: OK | EMPTY_URL | DEAD | ERROR:<Type>
    """
    norm = normalize_url(url)
    if not norm:
        return {"status": "EMPTY_URL"}

    session = requests.Session()
    session.headers.update(_HEADERS)

    final_url, html = _fetch(session, norm, timeout)
    if not html:
        return {"status": "DEAD", "url": norm}

    try:
        homepage_host = urlparse(final_url).netloc.lower().replace("www.", "")
        soup = BeautifulSoup(html, "html.parser")

        title = _clean_text(soup.title) if soup.title else ""
        md = soup.find("meta", attrs={"name": "description"})
        meta_desc = (md.get("content") or "").strip() if md else ""
        h1s = [_clean_text(h) for h in soup.find_all("h1")][:5]
        h2s = [_clean_text(h) for h in soup.find_all("h2")][:8]

        # visible homepage copy (drop script/style/nav noise)
        for bad in soup(["script", "style", "noscript", "svg"]):
            bad.decompose()
        home_text = _clean_text(soup.body or soup)[:_PER_PAGE_CHARS]

        signals = _extract_signals(soup, html, home_text)
        html_blob = html
        text_parts = [home_text]
        pages_fetched = [final_url]

        # follow a couple of inner pages for richer "what they do" material
        inner = _pick_inner_links(BeautifulSoup(html, "html.parser"),
                                  final_url, homepage_host, max(0, max_pages - 1))
        for link in inner:
            if sum(len(t) for t in text_parts) >= _TOTAL_BODY_CHARS:
                break
            f_url, f_html = _fetch(session, link, timeout)
            if not f_html:
                continue
            isoup = BeautifulSoup(f_html, "html.parser")
            for bad in isoup(["script", "style", "noscript", "svg"]):
                bad.decompose()
            text_parts.append(_clean_text(isoup.body or isoup)[:_PER_PAGE_CHARS])
            html_blob += f_html
            pages_fetched.append(f_url)

        body_excerpt = " ".join(text_parts)[:_TOTAL_BODY_CHARS]
        platform = _detect_platform(html_blob)
        approx_kb = round(len(html) / 1024)

        return {
            "status": "OK",
            "url": final_url,
            "title": title,
            "meta_description": meta_desc,
            "h1s": h1s,
            "h2s": h2s,
            "body_excerpt": body_excerpt,
            "platform": platform,
            "approx_home_kb": approx_kb,
            "pages_fetched": pages_fetched,
            **signals,
        }
    except Exception as e:  # never let one weird page kill a batch
        return {"status": f"ERROR:{type(e).__name__}", "url": norm}


def research_brief(res: dict) -> str:
    """Compact, prompt-ready text summary of a research dict."""
    if not res or res.get("status") != "OK":
        return f"(website research unavailable: {res.get('status', 'none')})"

    def yn(b):
        return "yes" if b else "no"

    lines = [
        f"Fetched: {', '.join(res.get('pages_fetched', [])[:3])}",
        f"Detected platform: {res.get('platform') or 'unknown'}",
        f"Page title: {res.get('title', '')}",
        f"Meta description: {res.get('meta_description', '')}",
        f"H1 headlines: {' | '.join(res.get('h1s', [])) or '(none)'}",
        f"H2 subheads: {' | '.join(res.get('h2s', [])[:6]) or '(none)'}",
        f"Navigation: {' | '.join(res.get('nav_texts', [])) or '(none)'}",
        f"Call-to-action buttons found: {' | '.join(res.get('cta_texts', [])) or '(none / weak)'}",
        "Conversion / feature signals -> "
        f"contact form: {yn(res.get('has_contact_form'))}, "
        f"online booking: {yn(res.get('has_booking'))}, "
        f"cart/checkout: {yn(res.get('has_ecommerce_cart'))}, "
        f"blog: {yn(res.get('has_blog'))}, "
        f"video: {yn(res.get('has_video'))}, "
        f"phone shown: {yn(res.get('has_phone'))}, "
        f"email shown: {yn(res.get('has_email'))}",
        f"Mobile viewport tag: {yn(res.get('mobile_viewport'))}, "
        f"images on homepage: {res.get('num_images', 0)}, "
        f"homepage HTML weight: ~{res.get('approx_home_kb', 0)} KB",
        f"Social profiles linked: {', '.join(res.get('social', [])) or '(none found)'}",
        "",
        "Homepage & inner-page copy (excerpt):",
        res.get("body_excerpt", "")[:_TOTAL_BODY_CHARS],
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    import json
    import sys
    for arg in (sys.argv[1:] or ["www.thebarnlongisland.com"]):
        r = research_site(arg)
        print("=" * 70)
        print(arg, "->", r.get("status"))
        print(research_brief(r))
        print("\n[raw signals]")
        print(json.dumps({k: v for k, v in r.items()
                          if k not in ("body_excerpt",)}, indent=2)[:1200])
