"""
Domain classification — keep government, military, education and research
records out of every campaign file.

WHY: mailing a .gov.in / .mil / .ac.uk address is a compliance problem, not a
low response rate. So these records are removed at CLEANUP, before anything
downstream can see them. Nothing later in the pipeline has to know about it.

WHAT IT DOES NOT DO: it does not try to identify every government body on
earth from a domain. It removes the OBVIOUS ones with as few false positives as
possible. A commercial company is never dropped for having "institute",
"academy", "research" or "government" in its name — a word alone only marks a
row for REVIEW, never for removal.

TLDs that stay eligible: .com .net .co .io .ai .biz .info .in .co.in and every
other ordinary commercial extension — and .org, which belongs to plenty of real
businesses and associations (it is flagged for review, never removed).

The rules live in the dictionaries below, one per country/purpose, so a new
country is a one-line change. Suffix matching is done on the full host, so
`dept.tourism.gov.in` is caught by the `.gov.in` entry.

    >>> classify("https://www.example.gov.uk/page")
    category GOVERNMENT, campaign_eligible NO
    >>> classify("https://shop.company.com/products")
    category COMMERCIAL, campaign_eligible YES
"""

from __future__ import annotations

import re
from functools import lru_cache

# --------------------------------------------------------------------------- #
# GOVERNMENT — by country. Add a country by adding a line.
# --------------------------------------------------------------------------- #
GOVERNMENT_SUFFIXES = {
    "India":         ["gov.in", "nic.in", "govt.in"],
    "United States": ["gov", "fed.us", "state.*.us"],
    "United Kingdom": ["gov.uk", "parliament.uk", "nhs.uk", "police.uk",
                       "mod.uk", "judiciary.uk"],
    "Australia":     ["gov.au", "govt.au"],
    "Canada":        ["gc.ca", "gov.ca", "canada.ca"],
    "New Zealand":   ["govt.nz", "parliament.nz"],
    "South Africa":  ["gov.za"],
    "Singapore":     ["gov.sg"],
    "Ireland":       ["gov.ie"],
    "European Union": ["europa.eu"],
    "Malaysia":      ["gov.my"],
    "Pakistan":      ["gov.pk"],
    "Bangladesh":    ["gov.bd"],
    "Sri Lanka":     ["gov.lk"],
    "Nepal":         ["gov.np"],
    "UAE":           ["gov.ae", "government.ae"],
    "Saudi Arabia":  ["gov.sa"],
    "Brazil":        ["gov.br"],
    "China":         ["gov.cn"],
    "Japan":         ["go.jp"],
    "Indonesia":     ["go.id"],
    "Philippines":   ["gov.ph"],
    "Thailand":      ["go.th"],
    "Vietnam":       ["gov.vn"],
    "Israel":        ["gov.il", "muni.il"],
    "Turkey":        ["gov.tr"],
    "Spain":         ["gob.es"],
    "Mexico":        ["gob.mx"],
    "Italy":         ["gov.it"],
    "Poland":        ["gov.pl"],
    "Russia":        ["gov.ru"],
    "Nigeria":       ["gov.ng"],
    "Kenya":         ["go.ke"],
    "Hong Kong":     ["gov.hk"],
    "Korea":         ["go.kr"],
}

# --------------------------------------------------------------------------- #
# MILITARY
# --------------------------------------------------------------------------- #
MILITARY_SUFFIXES = {
    "United States": ["mil"],
    "India":         ["mil.in"],
    "New Zealand":   ["mil.nz"],
    "Australia":     ["mil.au"],
    "South Africa":  ["mil.za"],
    "Brazil":        ["mil.br"],
    "Korea":         ["mil.kr"],
    "Turkey":        ["mil.tr"],
    "Poland":        ["mil.pl"],
    "Colombia":      ["mil.co"],
    "Egypt":         ["mil.eg"],
    "Peru":          ["mil.pe"],
}

# --------------------------------------------------------------------------- #
# EDUCATION — universities, schools, academic bodies
# --------------------------------------------------------------------------- #
EDUCATION_SUFFIXES = {
    "Generic":       ["edu"],
    "India":         ["edu.in", "ac.in"],
    "United Kingdom": ["ac.uk", "sch.uk"],
    "Australia":     ["edu.au", "act.edu.au"],
    "Singapore":     ["edu.sg"],
    "Malaysia":      ["edu.my"],
    "China":         ["edu.cn"],
    "Brazil":        ["edu.br"],
    "South Africa":  ["ac.za", "edu.za", "school.za"],
    "New Zealand":   ["ac.nz", "school.nz"],
    "Pakistan":      ["edu.pk"],
    "Bangladesh":    ["edu.bd"],
    "Sri Lanka":     ["ac.lk"],
    "Nepal":         ["edu.np"],
    "UAE":           ["ac.ae"],
    "Japan":         ["ac.jp", "ed.jp"],
    "Korea":         ["ac.kr"],
    "Indonesia":     ["ac.id", "sch.id"],
    "Philippines":   ["edu.ph"],
    "Thailand":      ["ac.th"],
    "Vietnam":       ["edu.vn"],
    "Turkey":        ["edu.tr"],
    "Mexico":        ["edu.mx"],
    "Spain":         ["edu.es"],
    "Poland":        ["edu.pl"],
    "Nigeria":       ["edu.ng"],
    "Kenya":         ["ac.ke"],
    "Hong Kong":     ["edu.hk"],
    "Ireland":       ["ac.ie"],
    "Canada":        ["edu.ca"],
    "Europe":        ["ac.at", "ac.be", "ac.cy", "ac.il", "ac.rs"],
}

# --------------------------------------------------------------------------- #
# RESEARCH — public research institutes
# --------------------------------------------------------------------------- #
RESEARCH_SUFFIXES = {
    "India":         ["res.in"],
    "Generic":       ["research.museum"],
    "Japan":         ["gr.jp"],
    "Korea":         ["re.kr"],
    "Indonesia":     ["go.id.research"],
}

# --------------------------------------------------------------------------- #
# INSTITUTIONAL — treaty organisations and other non-commercial bodies
# --------------------------------------------------------------------------- #
INSTITUTIONAL_SUFFIXES = {
    "International": ["int"],
    "Generic":       ["museum", "aero.gov"],
}

# --------------------------------------------------------------------------- #
# NON-PROFIT — flagged for REVIEW, never removed automatically.
# .org in particular stays eligible: plenty of real businesses and trade
# associations use it.
# --------------------------------------------------------------------------- #
NONPROFIT_REVIEW_SUFFIXES = ["org", "ngo", "foundation", "charity",
                             "association", "ong"]

# --------------------------------------------------------------------------- #
# IANA special-use / reserved names (RFC 2606, RFC 6761) — never real leads.
# --------------------------------------------------------------------------- #
RESERVED_SUFFIXES = ["example", "invalid", "test", "localhost", "local",
                     "onion", "internal", "home.arpa", "arpa"]
RESERVED_DOMAINS = ["example.com", "example.org", "example.net", "example.edu",
                    "localhost", "localhost.localdomain"]

# --------------------------------------------------------------------------- #
# NAME SIGNALS — a company/merchant name that looks like a public body.
# These NEVER remove a record on their own; they only mark it for REVIEW, so a
# real company called "Academy Sports" or "Research Chemicals Ltd" is safe.
# Phrases are matched as whole words, so "Institute" alone is not enough — the
# multi-word entries are what carry real weight.
# --------------------------------------------------------------------------- #
NAME_SIGNALS = {
    "GOVERNMENT": [
        "ministry of", "government of", "govt of", "govt. of", "dept of",
        "department of", "municipal corporation", "municipality",
        "municipal council", "district administration", "gram panchayat",
        "panchayat", "embassy of", "consulate", "consulate general",
        "parliament of", "city council", "county council", "town council",
        "state government", "central government", "public works department",
        "revenue department", "tax department", "customs department",
        "national assembly", "secretariat",
    ],
    "MILITARY": [
        "armed forces", "indian army", "indian navy", "indian air force",
        "air force", "ministry of defence", "ministry of defense",
        "department of defence", "department of defense", "defence forces",
        "national guard", "coast guard",
    ],
    "EDUCATION": [
        "university of", "national university", "state university",
        "public school", "government college", "govt college",
        "government school", "govt school", "school district",
        "board of education", "institute of technology",
        "polytechnic institute", "college of engineering",
    ],
    "RESEARCH": [
        "research institute", "research centre", "research center",
        "national laboratory", "national laboratories", "council of scientific",
        "institute of medical research",
    ],
}

# --------------------------------------------------------------------------- #
# Behaviour
# --------------------------------------------------------------------------- #
# REVIEW rows are KEPT in the campaign file (they are only flagged, and also
# written to their own file so you can look at them). Set this to False to hold
# them back from campaigns until you have checked them.
REVIEW_IS_ELIGIBLE = True

# Categories whose rows are removed from the cleaned/campaign file.
EXCLUDED_CATEGORIES = ("GOVERNMENT", "MILITARY", "EDUCATION", "RESEARCH",
                       "INSTITUTIONAL", "UNKNOWN")

# The classification columns added to every row.
OUTPUT_COLUMNS = ["domain_root", "domain_tld", "domain_category",
                  "government_flag", "education_flag", "military_flag",
                  "research_flag", "institutional_flag", "review_flag",
                  "campaign_eligible", "exclusion_reason"]

# Column names that hold a company/merchant name, for the cross-check.
NAME_COLUMN_CANDIDATES = ["company", "merchant_name", "company_name", "title",
                          "business_name", "name", "organisation",
                          "organization"]


# --------------------------------------------------------------------------- #
# Multi-label public suffixes
# --------------------------------------------------------------------------- #
# Needed so that example.gov.uk keeps three labels while shop.company.com is cut
# to two. Built from every suffix above that has more than one label, plus the
# ordinary commercial second levels people actually use. This is a practical
# subset of the Public Suffix List, not a replacement for it — it only has to be
# right for deciding what the registrable domain is.

COMMERCIAL_SECOND_LEVELS = [
    "co.in", "net.in", "org.in", "firm.in", "gen.in", "ind.in",
    "co.uk", "org.uk", "me.uk", "ltd.uk", "plc.uk", "net.uk",
    "com.au", "net.au", "org.au", "asn.au", "id.au",
    "co.nz", "net.nz", "org.nz", "co.za", "org.za", "net.za",
    "com.sg", "com.my", "com.br", "com.mx", "com.tr", "com.ar", "com.co",
    "com.ph", "com.hk", "com.tw", "com.cn", "com.pk", "com.bd", "com.lk",
    "com.np", "com.ng", "com.eg", "com.sa", "com.ua", "com.pe", "com.ve",
    "co.id", "co.jp", "co.kr", "co.th", "co.il", "co.ke", "co.tz", "co.ug",
    "or.jp", "ne.jp", "or.kr", "in.th", "web.id", "biz.id",
]


def _all_suffixes(mapping):
    """Every suffix in a {country: [suffix, …]} dict, lowercased."""
    out = []
    for values in mapping.values():
        for suffix in values:
            s = suffix.strip().lower().lstrip(".")
            if s and s not in out:
                out.append(s)
    return out


GOV_ALL = _all_suffixes(GOVERNMENT_SUFFIXES)
MIL_ALL = _all_suffixes(MILITARY_SUFFIXES)
EDU_ALL = _all_suffixes(EDUCATION_SUFFIXES)
RES_ALL = _all_suffixes(RESEARCH_SUFFIXES)
INST_ALL = _all_suffixes(INSTITUTIONAL_SUFFIXES)

# Checked in this order: most specific category wins, so .mil.in is military
# even though .in on its own is an ordinary commercial extension.
CATEGORY_ORDER = ("MILITARY", "GOVERNMENT", "EDUCATION", "RESEARCH",
                  "INSTITUTIONAL")

# Suffixes with 2+ labels: these keep an extra label in the registrable domain.
MULTI_LABEL_SUFFIXES = {
    s for s in (GOV_ALL + MIL_ALL + EDU_ALL + RES_ALL + INST_ALL +
                COMMERCIAL_SECOND_LEVELS)
    if s.count(".") >= 1 and "*" not in s
}

_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.\-]*://", re.I)
_WORD_SPLIT_RE = re.compile(r"[^a-z0-9]+")

# Built once at import; _matches() only ever does set lookups against these.
_INDEX = {}          # populated below, after _index() is defined


# --------------------------------------------------------------------------- #
# Normalisation
# --------------------------------------------------------------------------- #
def normalize_domain(value) -> str:
    """A bare lowercase host: no scheme, no www., no port, path, query or dot.

    'https://www.Example.gov.uk/page?x=1' -> 'example.gov.uk'
    Returns '' for anything that is not a usable host.
    """
    v = str(value or "").strip().lower()
    if not v:
        return ""
    v = _SCHEME_RE.sub("", v)
    v = v.split("@")[-1]                 # a whole email address slipped in
    v = v.split("/")[0].split("?")[0].split("#")[0]
    v = v.split(":")[0]                  # :port
    v = v.strip().strip(".")
    while v.startswith("www."):
        v = v[4:]
    if not v or " " in v:
        return ""
    return v


def registrable_domain(host: str) -> str:
    """The domain that was actually registered.

    'shop.company.com'   -> 'company.com'
    'www.example.gov.uk' -> 'example.gov.uk'   (gov.uk is a public suffix)
    """
    host = normalize_domain(host)
    if not host or "." not in host:
        return host
    parts = host.split(".")
    for size in (3, 2):                  # longest known public suffix first
        if len(parts) > size:
            suffix = ".".join(parts[-size:])
            if suffix in MULTI_LABEL_SUFFIXES:
                return ".".join(parts[-(size + 1):])
    return ".".join(parts[-2:])


def domain_tld(host: str) -> str:
    """The last label ('gov.uk' -> 'uk'). '' if there is no dot."""
    host = normalize_domain(host)
    return host.rsplit(".", 1)[-1] if "." in host else ""


def _index(suffixes):
    """(set of plain suffixes, list of wildcard ones) — see _matches."""
    plain, wild = set(), []
    for s in suffixes:
        if "*" in s:
            wild.append(s)
        else:
            plain.add(s)
    return plain, wild


def _matches(host: str, index) -> str | None:
    """The suffix that `host` ends on (label-aligned), or None.

    Label-aligned matters: 'mycompany.in' must not match 'ny.in', and
    'notgov.in' must not match 'gov.in'. Done by generating the host's own
    suffixes and looking them up in a set — a handful of dict hits per row
    rather than a scan of every rule, which matters at 6-figure row counts.
    """
    if not host:
        return None
    plain, wild = index if isinstance(index, tuple) else _index(index)
    parts = host.split(".")
    for i in range(len(parts)):
        cand = ".".join(parts[i:])
        if cand in plain:
            return cand
    for suffix in wild:                         # e.g. state.*.us
        head, _, tail = suffix.partition(".*.")
        if tail and host.startswith(head + ".") and host.endswith("." + tail):
            return suffix
    return None


_INDEX.update({
    "MILITARY": _index(MIL_ALL),
    "GOVERNMENT": _index(GOV_ALL),
    "EDUCATION": _index(EDU_ALL),
    "RESEARCH": _index(RES_ALL),
    "INSTITUTIONAL": _index(INST_ALL),
})
_RESERVED_INDEX = _index(RESERVED_SUFFIXES)
_NONPROFIT_INDEX = _index(NONPROFIT_REVIEW_SUFFIXES)


def _category_of(host: str):
    """(category, matched suffix) for a host, or (None, None) if commercial."""
    for category in CATEGORY_ORDER:
        hit = _matches(host, _INDEX[category])
        if hit:
            return category, hit
    return None, None


def _name_signal(name: str) -> tuple[str | None, str | None]:
    """(category, phrase) if a company name reads like a public body."""
    text = " " + _WORD_SPLIT_RE.sub(" ", str(name or "").lower()).strip() + " "
    if len(text) < 4:
        return None, None
    for category, phrases in NAME_SIGNALS.items():
        for phrase in phrases:
            needle = " " + _WORD_SPLIT_RE.sub(" ", phrase).strip() + " "
            if needle in text:
                return category, phrase
    return None, None


# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #
class Classification(dict):
    """The verdict for one record — a plain dict of OUTPUT_COLUMNS."""

    @property
    def eligible(self) -> str:
        return self["campaign_eligible"]

    @property
    def category(self) -> str:
        return self["domain_category"]


def _verdict(host, category, reason, review=False):
    flags = {"government_flag": "", "education_flag": "", "military_flag": "",
             "research_flag": "", "institutional_flag": "", "review_flag": ""}
    key = {"GOVERNMENT": "government_flag", "EDUCATION": "education_flag",
           "MILITARY": "military_flag", "RESEARCH": "research_flag",
           "INSTITUTIONAL": "institutional_flag"}.get(category)
    if key:
        flags[key] = "YES"
    if review:
        flags["review_flag"] = "YES"

    if category in EXCLUDED_CATEGORIES:
        eligible = "NO"
    elif review:
        eligible = "REVIEW"
    else:
        eligible = "YES"

    return Classification(
        domain_root=registrable_domain(host),
        domain_tld=domain_tld(host),
        domain_category=category,
        campaign_eligible=eligible,
        exclusion_reason=reason,
        **flags)


def classify(website, company_name=None, email=None) -> Classification:
    """Classify one record from its website (and optionally its name/email).

    Cached: an export repeats the same domain on many rows, and a whole file is
    classified before anything else runs, so the repeats are worth skipping.
    A fresh dict is handed back each time — callers may edit their copy.
    """
    return Classification(_classify_cached(
        str(website or ""), str(company_name or ""), str(email or "")))


@lru_cache(maxsize=250_000)
def _classify_cached(website: str, company_name: str, email: str) -> dict:
    """The real work. See classify() — this one is memoised, so it must only
    ever be called with plain strings."""
    host = normalize_domain(website)

    if not host or "." not in host:
        return _verdict(host, "UNKNOWN", "no usable domain")

    # 1. Reserved / special-use names — never a real lead.
    if host in RESERVED_DOMAINS or _matches(host, _RESERVED_INDEX):
        return _verdict(host, "UNKNOWN", "reserved or special-use domain")

    # 2. The domain itself.
    category, hit = _category_of(host)
    if category:
        return _verdict(host, category, f"{category.lower()} domain (.{hit})")

    # 3. The email address, if we have one — same rules, since that is what a
    #    campaign would actually send to. A shop on a .com whose contact address
    #    is @gov.in is still a government address.
    mail_host = normalize_domain(str(email or "").split("@")[-1]) if email else ""
    if mail_host and "." in mail_host and mail_host != host:
        category, hit = _category_of(mail_host)
        if category:
            return _verdict(host, category,
                            f"{category.lower()} email address (.{hit})")

    # 4. Name cross-check. On its own this NEVER removes a record — a company
    #    called "Ministry Of Sound" or "Research Chemicals Ltd" stays eligible,
    #    it is just put in front of you.
    signal, phrase = _name_signal(company_name)
    if signal:
        v = _verdict(host, "COMMERCIAL", f"name suggests {signal.lower()} "
                                         f"(\"{phrase}\")", review=True)
        v[{"GOVERNMENT": "government_flag", "EDUCATION": "education_flag",
           "MILITARY": "military_flag",
           "RESEARCH": "research_flag"}[signal]] = "REVIEW"
        return v

    # 5. Non-profit style TLDs: eligible, but surfaced for a look.
    if _matches(host, _NONPROFIT_INDEX):
        return _verdict(host, "NONPROFIT_REVIEW",
                        "non-profit style domain — check before mailing",
                        review=True)

    return _verdict(host, "COMMERCIAL", "")


def is_excluded(website, company_name=None, email=None) -> bool:
    """True if this record must never enter a campaign."""
    return classify(website, company_name, email)["campaign_eligible"] == "NO"


def find_name_column(columns):
    """The company/merchant-name column in a header, or None."""
    lookup = {}
    for c in columns:
        key = str(c).strip().lower().replace(" ", "").replace("_", "")
        lookup.setdefault(key, c)
    for cand in NAME_COLUMN_CANDIDATES:
        key = cand.replace(" ", "").replace("_", "")
        if key in lookup:
            return lookup[key]
    return None


if __name__ == "__main__":
    import sys
    tests = sys.argv[1:] or [
        "https://www.example.gov.uk/page", "https://shop.company.com/products",
        "tourism.dept.gov.in", "iitb.ac.in", "army.mil", "who.int",
        "mystore.in", "goodcause.org", "example.com", "csir.res.in",
        "shop.co.in", "randomsite.net",
    ]
    for t in tests:
        c = classify(t)
        print(f"{t:38} {c['domain_root']:26} {c['domain_category']:16} "
              f"{c['campaign_eligible']:6} {c['exclusion_reason']}")
