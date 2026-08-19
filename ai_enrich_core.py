#!/usr/bin/env python3
"""
AI Sales-Intelligence enrichment — CORE engine (provider- and I/O-agnostic).

REDESIGN (v2 — "consultant, not describer"):
  The old engine only saw the CSV row, so the model could only paraphrase the
  category ("I saw you sell bakery products"). This version does what a senior
  technology consultant would do before outreach:

     website  ->  RESEARCH the live site (ai_enrich_research.py)
              ->  UNDERSTAND the business (industry, revenue model)
              ->  SCORE the opportunity (design/SEO/CTA/mobile/trust/speed/automation)
              ->  DECIDE which services actually fit (service-decision matrix)
              ->  WRITE one sharp, specific opening insight (<40 words)
              ->  Python ASSEMBLES a CRO campaign email from proven blocks
                  (no signature; 5-hour complimentary offer lives in the P.S.)

  The AI's job is NOT to write the whole email and NOT to describe the site — it
  is to identify the best business conversation to start and hand back structured
  JSON. Python turns that JSON into consistent, high-converting outreach.

Design (still "one engine, only the prompt changes"):
  * The AI call is one method on a small client class -> swap OpenAI for Claude/
    Gemini later without touching the pipeline.
  * The I/O is NOT here — a CSV adapter and a Google-Sheets adapter drive this.
  * `MockClient` lets you test the whole pipeline with no API key / no network.

Model: this is a reasoning task (business analysis + service selection +
persuasive copy), so the default is a strong model. Set OPENAI_MODEL in .env to
the best reasoning model available on your account.
"""

from __future__ import annotations

import json
import os
import random as _random
import re
import threading as _threading

# --------------------------------------------------------------------------- #
# Load secrets/config from a .env file (see .env.example). Keys are read from
# the environment, so a real shell env var still wins over the file.
# --------------------------------------------------------------------------- #
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(_THIS_DIR, ".env"))   # project .env
    load_dotenv()                                  # also cwd, if present
except Exception:
    pass


def env_model() -> str:
    """Model to use: OPENAI_MODEL from .env, else the default."""
    return os.environ.get("OPENAI_MODEL", "").strip() or DEFAULT_MODEL


def env_service_account() -> str:
    """Google service-account JSON path: GOOGLE_SERVICE_ACCOUNT_FILE, else creds.json."""
    return os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip() or "creds.json"


def env_workers(default: int = 8) -> int:
    try:
        return int(os.environ.get("AI_WORKERS", "").strip() or default)
    except ValueError:
        return default


def _env_flag(name: str, default: bool) -> bool:
    v = os.environ.get(name, "").strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def env_research() -> bool:
    """Whether to fetch each live site before enriching (default: on)."""
    return _env_flag("AI_RESEARCH", True)


def env_research_pages() -> int:
    return _env_int("AI_RESEARCH_PAGES", 3)


def env_research_timeout() -> int:
    return _env_int("AI_RESEARCH_TIMEOUT", 10)


def env_greeting() -> str:
    """Greeting line for the assembled email. Set AI_EMAIL_GREETING="" for none.
    You can use a merge token, e.g. AI_EMAIL_GREETING="Hi {{first_name}},"."""
    return os.environ.get("AI_EMAIL_GREETING", "Hi there,")


# --------------------------------------------------------------------------- #
# STABLE SCHEMA — every run writes ALL of these columns. Never remove/rename;
# only append new ones at the end. (v1 names are kept and mirrored so old
# sheets/CSVs and downstream tools keep working.)
# --------------------------------------------------------------------------- #

# The model still does full consultant analysis + live research INTERNALLY (that
# is what makes the email specific), but the user only wants two deliverable
# columns written to the output: one strong subject line and the finished email.
AI_COLUMNS = [
    "ai_subject",          # one strong, human subject line
    "ai_campaign_email",   # the finished campaign body (no signature)
]

# Internal-only key returned by enrich_one for logging/resume — NOT written to
# the output (it is not in AI_COLUMNS, so the CSV/Sheet writers skip it).
_STATUS_KEY = "_ai_status"

# Strong reasoning model by default. IMPORTANT: set OPENAI_MODEL in .env to the
# best reasoning model available on YOUR account (confirm the exact id in your
# OpenAI dashboard — e.g. a GPT-5 / o-series id). "gpt-4o" is a safe, always-
# available strong default; "gpt-4o-mini" is cheaper but weaker at this task.
DEFAULT_MODEL = "gpt-4o"

# Rough pricing (USD per 1M tokens) per model family, for the up-front estimate.
# Only used for the cost hint — real billing is whatever your account charges.
_PRICING = {
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o":      (2.50, 10.00),
    "gpt-4.1":     (2.00, 8.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "o4-mini":     (1.10, 4.40),
    "_default":    (2.50, 10.00),
}
# v2 prompts are bigger (research brief in, richer JSON out).
_EST_IN_TOKENS = 1400
_EST_OUT_TOKENS = 550


def _price_for(model: str):
    m = (model or "").lower()
    for key, price in _PRICING.items():
        if key != "_default" and m.startswith(key):
            return price
    return _PRICING["_default"]


def estimate_cost(n_records: int, model: str = DEFAULT_MODEL) -> float:
    """Very rough USD estimate (LLM tokens only; website research is free)."""
    pin, pout = _price_for(model)
    per = (_EST_IN_TOKENS * pin + _EST_OUT_TOKENS * pout) / 1_000_000
    return round(per * n_records, 2)


# --------------------------------------------------------------------------- #
# Normalize a raw record -> the fields the prompt cares about
# --------------------------------------------------------------------------- #

# Column name -> list of accepted source header names (case-insensitive).
FIELD_ALIASES = {
    "business_name": ["title", "name", "business_name", "company"],
    "domain":        ["domain", "website", "url", "domain_url"],
    "categories":    ["categories", "category", "industry"],
    "description":   ["description", "desc", "about"],
    "city":          ["city"],
    "state":         ["state", "region"],
    "location":      ["company_location", "location"],
    "country":       ["country_code", "country"],
    "created":       ["created", "created_date", "founded"],
    "monthly_sales": ["estimated_monthly_sales"],
    "monthly_visits": ["estimated_monthly_visits"],
    "yearly_sales":  ["estimated_yearly_sales"],
    "android_app":   ["android_app_id"],
    "ios_app":       ["ios_app_id"],
    "platform":      ["platform", "cms", "technology", "tech", "builder",
                      "website_platform", "site_platform", "ecommerce_platform"],
    "aliases":       ["aliases"],
    "instagram":     ["instagram", "instagram_url"],
}


def _get(record: dict, names) -> str:
    """Case-insensitive fetch of the first matching column."""
    lower = {str(k).strip().lower(): v for k, v in record.items()}
    for n in names:
        v = lower.get(n.lower())
        if v not in (None, "") and str(v).strip().lower() not in ("nan", "none"):
            return str(v).strip()
    return ""


_PLATFORM_CANON = {
    "squarespace": "Squarespace", "shopify": "Shopify", "wordpress": "WordPress",
    "woocommerce": "WooCommerce", "wix": "Wix", "webflow": "Webflow",
    "bigcommerce": "BigCommerce", "magento": "Magento", "godaddy": "GoDaddy",
    "weebly": "Weebly", "wp": "WordPress",
}


def canon_platform(value: str) -> str:
    """Normalize a free-text platform value to a canonical name (or title-case)."""
    v = (value or "").strip().lower()
    if not v:
        return ""
    for token, name in _PLATFORM_CANON.items():
        if token in v:
            return name
    return value.strip().title()


def detect_platform(norm: dict) -> str:
    """Resolve platform. An explicit CSV `platform` column WINS; otherwise infer
    from aliases/domain (Storeleads myshopify alias is a certain signal)."""
    explicit = canon_platform(norm.get("platform", ""))
    if explicit:
        return explicit
    blob = " ".join([norm.get("aliases", ""), norm.get("domain", "")]).lower()
    if "myshopify.com" in blob:
        return "Shopify"
    for token, name in (("wixsite.com", "Wix"), ("squarespace", "Squarespace"),
                        ("bigcommerce", "BigCommerce"), ("woocommerce", "WooCommerce")):
        if token in blob:
            return name
    return ""


def normalize_record(record: dict) -> dict:
    norm = {k: _get(record, names) for k, names in FIELD_ALIASES.items()}
    if not norm.get("business_name"):
        # fall back to a readable name from the domain
        d = norm.get("domain", "")
        d = re.sub(r"^https?://", "", d).replace("www.", "").split("/")[0]
        norm["business_name"] = d.split(".")[0].replace("-", " ").title() if d else ""
    # platform resolution: explicit CSV value wins, else inferred
    norm["platform_csv"] = canon_platform(norm.get("platform", ""))
    norm["platform_hint"] = detect_platform(norm)
    norm["has_mobile_app"] = bool(norm.get("android_app") or norm.get("ios_app"))
    return norm


# --------------------------------------------------------------------------- #
# Prompt — the AI is a consultant that returns JSON, not an email writer.
# --------------------------------------------------------------------------- #

# Everything the agency can offer. The model must pick ONLY what fits (max 4).
SERVICE_CATALOG = """\
AGENCY SERVICE CATALOG (pick ONLY what genuinely fits this business; never pitch
everything; never invent a need that the site does not support):
- Website redesign / refresh (when design looks dated or hurts conversions)
- Squarespace build & customization (custom sections, styling, plugins)
- Conversion-rate optimization (CRO): clearer CTAs, layout, trust, funnel
- Custom development & API integrations (bookings, payments, CRM, portals)
- SEO (technical + local + content)
- Mobile app maintenance / optimization (ONLY if they already have an app)
- Video editing / short-form content production
- Social media marketing & management
- Marketing automation / email flows / lead capture
- White-label partnership / overflow development (ONLY for agencies & IT/dev
  companies — you become their silent delivery team)"""

# The service-decision matrix keeps the pitch relevant per business type.
SERVICE_MATRIX = """\
SERVICE-DECISION MATRIX (guide, not a cage — adapt to what the site shows):
- Restaurant / cafe / bakery / food:   online ordering, local SEO, CRO, social,
                                        loyalty/automation. NOT: ERP, CRM, apps.
- Retail / e-commerce store:           CRO, Squarespace/store optimization, SEO,
                                        marketing automation, (mobile app if scale).
- Local service (salon, clinic, gym, studio, contractor): online booking, local
                                        SEO, CRO, review/trust, automation.
- Fitness / studio / membership:       booking, membership portal, mobile app,
                                        automation, social.
- Law firm / accountant / consultant:  lead generation, SEO, booking, trust/CRO,
                                        content.
- Nonprofit / school / gov / community: donation/volunteer funnels, CRO, SEO,
                                        content, accessibility.
- Manufacturer / B2B / industrial:     lead gen, custom portal/dashboard, API
                                        integrations, SEO, automation.
- Agency / marketing / design shop:    WHITE-LABEL partnership, overflow dev,
                                        custom build capacity.
- IT / software / dev company:         WHITE-LABEL development, overflow dev, API
                                        work, AI features.
- Events / entertainment / venue:      booking/ticketing, CRO, social, video.
Rule: only mark white-label opportunity = Yes for agencies or IT/dev firms.
Rule: only mark mobile-app opportunity = Yes if they clearly HAVE an app (an app
id is provided) OR the business model obviously needs one (e.g. membership).
"""

SYSTEM_PROMPT = (
    "You are a senior business-technology consultant preparing cold outreach for "
    "a web/software agency. Your objective is NOT to describe the website and NOT "
    "to write a whole email. Your objective is to identify the single best "
    "business conversation to start, so the owner thinks: \"this person actually "
    "understands my business.\"\n\n"
    + SERVICE_CATALOG + "\n\n" + SERVICE_MATRIX + "\n\n"
    "You are given CSV data AND a research brief from the LIVE website. Ground "
    "every judgement in that evidence. Do NOT invent facts, numbers, awards, or "
    "features that are not supported by the data.\n\n"
    "First, THINK internally (do not output the analysis): what is this business, "
    "how does it make money, what is its single biggest growth opportunity, and "
    "which services fit. Then produce the outreach copy.\n\n"
    "Return STRICT JSON with EXACTLY these keys:\n"
    "  primary_service (string: the ONE service that best fits, from the catalog), "
    "other_services (array of 2-3 additional relevant services to also mention, "
    "from the catalog), personal_opening (string), value_paragraph (string), "
    "cta_line (string), subject (string).\n\n"
    "PLATFORM RULE: honour the 'Website platform (authoritative)' value and tailor "
    "the pitch to it. Squarespace -> Squarespace build & customization, custom "
    "code, CRO, redesign. Shopify -> store/theme optimization, apps, checkout & "
    "CRO. WordPress/WooCommerce -> theme/plugin work, speed, WooCommerce/CRO. "
    "Never pitch a competing platform migration unless the site is clearly failing "
    "on its current one.\n\n"
    "COPY RULES (this is where replies are won or lost — write like a real, "
    "thoughtful human; professional, warm, and specific; NEVER generic, salesy, "
    "or templated; no hype, no exclamation marks, no ALL CAPS):\n"
    "- personal_opening: 1-2 sentences, UNDER 40 words. Reference something "
    "concrete from the site (their niche, positioning, city, a specific detail) "
    "and name their biggest business OPPORTUNITY — not a description. No greeting, "
    "no 'I saw you sell X'. It must read like someone who actually studied the "
    "site.\n"
    "- value_paragraph: 2-3 sentences. Lead with the primary_service tied to that "
    "opportunity and the business outcome it drives (more bookings/orders/leads/"
    "conversions), THEN naturally mention that you also help with the "
    "other_services — woven into a sentence, NOT a bullet list or a dump. It "
    "should feel like a capable partner outlining how they can help, not a "
    "brochure.\n"
    "- cta_line: ONE soft, low-friction question (offer a specific idea or a quick "
    "look), never 'let's hop on a 30-minute call'.\n"
    "- subject: ONE short, natural, human subject line (3-6 words, no clickbait, "
    "no spam words, no punctuation gimmicks). Good patterns: the business name; "
    "'Quick idea for <name>'; 'A thought on <name>'; 'Question about <name>'.\n"
    "- Do NOT write a greeting, a sign-off, a signature, or a P.S. — those are "
    "added separately. Return only the copy blocks above.\n"
    "- If the research brief says the site was unavailable, rely on the CSV and "
    "keep the opening more general; never fabricate site details.\n"
    "Return ONLY the JSON object, nothing else."
)


def build_user_prompt(norm: dict, research_brief: str = "") -> str:
    labels = [
        ("Business name", norm.get("business_name")),
        ("Website", norm.get("domain")),
        ("Website platform (authoritative)", norm.get("platform_csv")),
        ("Platform hint (inferred)", norm.get("platform_hint")),
        ("Category / industry", norm.get("categories")),
        ("Description", norm.get("description")),
        ("City", norm.get("city")),
        ("State", norm.get("state")),
        ("Location", norm.get("location")),
        ("Country", norm.get("country")),
        ("Founded / created", norm.get("created")),
        ("Est. monthly sales", norm.get("monthly_sales")),
        ("Est. monthly visits", norm.get("monthly_visits")),
        ("Est. yearly sales", norm.get("yearly_sales")),
        ("Has Android app id", norm.get("android_app")),
        ("Has iOS app id", norm.get("ios_app")),
        ("Instagram", norm.get("instagram")),
    ]
    lines = [f"{k}: {v}" for k, v in labels if v]
    parts = ["=== CSV DATA ===", "\n".join(lines)]
    parts += ["", "=== LIVE WEBSITE RESEARCH ===",
              research_brief or "(none — CSV only)"]
    return "\n".join(parts)


# --------------------------------------------------------------------------- #
# Campaign assembly — Python owns the structure, the AI owns the words.
# No signature (you add yours in the sending tool). The 5-hour complimentary
# offer is a natural P.S., exactly as planned.
# --------------------------------------------------------------------------- #

# The trust-building close (the "10 complimentary development hours" offer). We
# ROTATE through these so no two emails carry the same P.S. — the pool cycles
# (shuffled) and only repeats after every variant has been used once.
PS_VARIANTS = [
    "P.S. We believe long-term partnerships should begin with trust—not "
    "commitments. If you'd like to evaluate our team first, we're happy to start "
    "with up to 10 complimentary development hours on an agreed initial task, "
    "allowing you to experience our communication, code quality, and delivery "
    "before moving forward.",

    "P.S. We don't expect you to choose a technology partner based on one email. "
    "If you'd like to evaluate how we work, we're happy to begin with up to 10 "
    "complimentary development hours on an agreed initial task.",

    "P.S. We'd be happy to begin with up to 10 complimentary development hours on "
    "an agreed initial task, so you can evaluate our communication, code quality, "
    "and delivery before making any long-term commitment.",

    "P.S. We'd rather earn your trust than ask for a commitment. That's why we're "
    "happy to begin with up to 10 complimentary development hours on an agreed "
    "initial task.",

    "P.S. Every long-term client relationship starts somewhere. If you'd like to "
    "see how we work, we're happy to begin with up to 10 complimentary "
    "development hours on an agreed initial task.",

    "P.S. We believe long-term partnerships should begin with trust—not "
    "commitments. Qualified new clients can start with up to 10 complimentary "
    "development hours on an agreed initial task, allowing you to evaluate our "
    "communication, code quality, and delivery before moving forward.",

    "P.S. Ask about our \"Risk-Free Start\" program. Qualified new clients can "
    "begin with up to 10 complimentary development hours on an agreed initial "
    "task before deciding on a larger engagement.",

    "P.S. New Client Pilot Program — evaluate our team with up to 10 "
    "complimentary development hours on an agreed initial task, so you can "
    "experience our communication, code quality, and delivery before making a "
    "long-term commitment.",
]

_ps_lock = _threading.Lock()
_ps_order: list[int] = []


def next_ps() -> str:
    """Return the next P.S. variant, cycling through a reshuffled pool so every
    variant is used once before any repeats (thread-safe for the worker pool)."""
    global _ps_order
    with _ps_lock:
        if not _ps_order:
            _ps_order = list(range(len(PS_VARIANTS)))
            _random.shuffle(_ps_order)
        idx = _ps_order.pop()
    return PS_VARIANTS[idx]


def assemble_email(data: dict, greeting: str | None = None) -> str:
    """Stitch the AI's copy blocks into a finished body (no signature).
    Structure: greeting -> personal opening -> value (mentions several services)
    -> soft CTA -> a rotated trust-building P.S."""
    if greeting is None:
        greeting = env_greeting()
    opening = (data.get("personal_opening") or "").strip()
    value = (data.get("value_paragraph") or "").strip()
    cta = (data.get("cta_line") or "").strip()
    ps = next_ps()

    blocks = []
    if greeting:
        blocks.append(greeting.strip())
    if opening:
        blocks.append(opening)
    if value:
        blocks.append(value)
    if cta:
        blocks.append(cta)
    if ps:
        blocks.append(ps)
    return "\n\n".join(blocks).strip()


# --------------------------------------------------------------------------- #
# LLM clients (swappable)
# --------------------------------------------------------------------------- #

class OpenAIClient:
    """Thin wrapper over the OpenAI chat API in JSON mode."""

    def __init__(self, api_key: str | None = None, model: str = DEFAULT_MODEL):
        from openai import OpenAI          # imported lazily
        key = api_key or os.environ.get("OPENAI_API_KEY")
        if not key:
            raise RuntimeError("Set the OPENAI_API_KEY environment variable "
                               "(or pass api_key).")
        self.client = OpenAI(api_key=key)
        self.model = model

    def complete_json(self, system: str, user: str, max_tokens: int = 900) -> str:
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": user}]
        base = dict(model=self.model, messages=messages,
                    response_format={"type": "json_object"})

        # OpenAI changed a couple of parameter names/rules between model
        # generations, so we try the shapes in order and only fall through on
        # a parameter-shape error (a real error like auth/quota is re-raised):
        #   1) older chat models (gpt-4o*, gpt-4*): max_tokens + custom temperature
        #   2) newer models (gpt-5*, o-series): max_completion_tokens, default
        #      temperature, and a bigger budget (they spend hidden "reasoning"
        #      tokens, so a small cap can return empty JSON).
        variants = [
            {**base, "max_tokens": max_tokens, "temperature": 0.6},
            {**base, "max_completion_tokens": max(max_tokens, 3000)},
        ]
        last_err = None
        for kw in variants:
            try:
                resp = self.client.chat.completions.create(**kw)
                return resp.choices[0].message.content
            except Exception as e:                       # noqa: BLE001
                last_err = e
                msg = str(e).lower()
                shape_error = any(t in msg for t in (
                    "max_tokens", "max_completion_tokens", "temperature",
                    "unsupported", "unknown parameter", "not supported"))
                if not shape_error:
                    raise                                # auth/quota/model-missing
        raise last_err


class MockClient:
    """Offline stand-in for testing the pipeline with no API key / network.
    Produces plausible copy JSON derived from the input so the plumbing and
    email assembly can be verified end-to-end."""

    def __init__(self, model: str = "mock"):
        self.model = model

    def complete_json(self, system: str, user: str, max_tokens: int = 900) -> str:
        fields = {}
        for line in user.splitlines():
            if ": " in line and not line.startswith("==="):
                k, v = line.split(": ", 1)
                fields.setdefault(k.strip(), v.strip())
        name = fields.get("Business name", "your business")
        cat = fields.get("Category / industry", "")
        city = fields.get("City", "")
        niche = cat.split("/")[-1].strip() if "/" in cat else (cat or "your space")
        return json.dumps({
            "primary_service": "Conversion-rate optimization",
            "other_services": ["Website refresh", "Local SEO",
                               "marketing automation"],
            "personal_opening": (f"Your positioning in the {niche} space"
                                 f"{' around ' + city if city else ''} comes "
                                 "through clearly, and there looks to be real room "
                                 "to turn more of that interest into booked "
                                 "customers."),
            "value_paragraph": ("We'd start by tightening the calls-to-action and "
                                "layout so more of your existing visitors convert, "
                                "and from there we can help with a lighter design "
                                "refresh, local SEO to bring in new traffic, and "
                                "some simple automation to keep customers coming "
                                "back."),
            "cta_line": ("Would it help if I shared a couple of specific ideas I "
                         "noticed on your homepage?"),
            "subject": f"A quick idea for {name}",
        })


# --------------------------------------------------------------------------- #
# Enrich one record
# --------------------------------------------------------------------------- #

def _empty_columns() -> dict:
    return {c: "" for c in AI_COLUMNS}


def _join(v) -> str:
    if isinstance(v, (list, tuple)):
        return "; ".join(str(x).strip() for x in v if str(x).strip())
    return str(v or "")


def _map_to_columns(data: dict, norm: dict, research: dict, greeting=None) -> dict:
    """Only two deliverable columns are written: the subject and the finished
    email. All the analysis the model did stays internal."""
    subject = (data.get("subject") or "").strip()
    if not subject:                                   # tolerate a subjects[] shape
        subs = data.get("subjects") or []
        subject = subs[0] if subs else norm.get("business_name", "")
    out = _empty_columns()
    out["ai_subject"] = subject
    out["ai_campaign_email"] = assemble_email(data, greeting=greeting)
    out[_STATUS_KEY] = "ok"
    return out


def _do_research(norm: dict, client, pages: int, timeout: int):
    """Fetch the live site unless we're in mock mode or research is off.
    Returns (research_dict_or_None, brief_text)."""
    if isinstance(client, MockClient):
        return None, ""                    # keep --mock fully offline
    domain = norm.get("domain")
    if not domain:
        return {"status": "no-domain"}, ""
    try:
        import ai_enrich_research as research
    except Exception as e:                 # bs4/requests missing, etc.
        return {"status": f"research-import-error:{type(e).__name__}"}, ""
    res = research.research_site(domain, max_pages=pages, timeout=timeout)
    return res, research.research_brief(res)


def enrich_one(record: dict, client, *, research: bool | None = None,
               research_pages: int | None = None,
               research_timeout: int | None = None,
               greeting: str | None = None) -> dict:
    """Return the two deliverable columns (ai_subject, ai_campaign_email) for one
    record. Never raises — on failure returns empty columns (with an internal
    _ai_status marker for logging), so a batch keeps going.

    Website research is on by default (env AI_RESEARCH); pass research=False to
    skip the network fetch (CSV-only). Mock clients never hit the network.
    """
    norm = normalize_record(record)
    if not norm.get("business_name") and not norm.get("domain"):
        out = _empty_columns()
        out[_STATUS_KEY] = "skipped: no business data"
        return out

    do_research = env_research() if research is None else research
    res, brief = ({}, "")
    if do_research:
        res, brief = _do_research(
            norm, client,
            research_pages if research_pages is not None else env_research_pages(),
            research_timeout if research_timeout is not None else env_research_timeout(),
        )

    try:
        raw = client.complete_json(SYSTEM_PROMPT, build_user_prompt(norm, brief))
        data = json.loads(raw)
    except json.JSONDecodeError:
        out = _empty_columns()
        out[_STATUS_KEY] = "error: bad_json"
        return out
    except Exception as e:
        out = _empty_columns()
        out[_STATUS_KEY] = f"error: {type(e).__name__}"
        return out
    return _map_to_columns(data, norm, res or {}, greeting=greeting)


def make_client(model: str | None = None, mock: bool = False,
                api_key: str | None = None):
    if mock:
        return MockClient()
    return OpenAIClient(api_key=api_key, model=model or env_model())
