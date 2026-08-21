import pandas as pd
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import os
import re
import time
import urllib3
import socket
import threading
from bs4 import BeautifulSoup

import domain_rules
import pipeline_layout as layout

# Pull real email addresses out of a messy cell, ignoring junk prefixes/suffixes
# and any separator (":", ",", ";", whitespace). Handles e.g.
#   "+info@x.com:info@x.com"  ->  ['info@x.com', 'info@x.com']
#   "?sales@x.com"            ->  ['sales@x.com']
EMAIL_FINDER = re.compile(
    r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?)+"
)

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ---------------------------------------------------------------------------
# CONFIGURATION — change these if needed
# ---------------------------------------------------------------------------

INPUT_FILE   = 'india_shopify_stores.csv'
# Store output OFF the project folder (hundreds of files) — change as needed.
OUTPUT_DIR   = r'C:\VerificationOutput\websitechk_standalone'

# ---------------------------------------------------------------------------
# COLUMNS — one mapping, every source
# ---------------------------------------------------------------------------
# There is no per-source profile any more: BuiltWith, Storeleads and any file
# this pipeline produced itself all go through the same code. Only two columns
# matter, and every file we write starts with them, in this order:
#
#     1. website   the domain / URL      2. email   the address
#
# They are found by NAME first (any alias below, ignoring case, spaces and
# underscores), and when the header is unfamiliar, by POSITION and CONTENT: the
# first column is the website, and the email is the first column whose values
# actually contain addresses. That is what makes the step re-runnable — you can
# feed 01_Cleaned_With_Emails.csv straight back in, or a export with headers
# nobody has seen before, and it still works.

URL_COLUMN   = 'website'     # the name both columns get in everything we write
EMAIL_COLUMN = 'email'

URL_COL_ALIASES = [
    'website', 'root domain', 'domain', 'website url', 'domain url',
    'primary domain', 'url', 'site', 'store url', 'homepage', 'web',
]

EMAIL_COL_ALIASES = [
    'email', 'emails', 'e-mail', 'email address', 'contact email', 'mail',
]

# ---------------------------------------------------------------------------
# COLUMNS KEPT DOWNSTREAM
# ---------------------------------------------------------------------------
# 01_Cleaned_Input keeps EVERY column of the uploaded file — nothing is thrown
# away at cleanup. From step 2 on, the files are trimmed to website + email +
# whatever of this list the file happens to have. A file that has nothing but
# the two key columns is perfectly fine: unknown names are simply not there.
#
# Both exports are covered by the one list. Matching ignores case/underscores,
# so BuiltWith 'City' and Storeleads 'city' are the same entry.

KEEP_COLUMNS = [
    # ---- added by the domain rules (see domain_rules.py) ----
    # Worth carrying downstream: every row here is already cleared for mailing,
    # but REVIEW rows stay visible instead of blending into the rest.
    'domain_category', 'campaign_eligible',
    # ---- BuiltWith headers ----
    'Company', 'Vertical', 'Sales Revenue', 'SKU', 'People',
    'Page Rank', 'Rank', 'Verified Profiles',
    'Facebook', 'LinkedIn', 'Instagram',
    'City', 'State', 'Zip', 'Country',
    'First Detected', 'Last Indexed',
    'eCommerce Platform', 'CMS Platform', 'CRM Platform',
    # ---- Storeleads headers ----
    'title', 'categories', 'status', 'platform', 'theme', 'technologies',
    'features', 'created', 'company_location', 'country_code',
    'street_address', 'phones', 'whatsapp',
    'estimated_monthly_sales', 'estimated_monthly_visits',
    'common_crawl_pagerank', 'rank_percentile',
    'facebook_url', 'instagram_url', 'linkedin_url',
    'android_app_id', 'ios_app_id',
]

# Columns this pipeline adds itself. They are matched by EXACT name so a source
# column called 'status' and our own 'Status' never swallow each other.
PIPELINE_COLUMNS = ('Status', 'Status Code', 'vr_status', 'vr_role',
                    'vr_disposable', 'scrape_status')

CHUNK_SIZE       = 1000
MAX_WORKERS      = 20
BATCH_SIZE       = 500
RECORDS_PER_FILE = 25000

# Set to True to print which phrase triggered a "Dead" classification (useful for debugging)
DEBUG_DEAD_PHRASES = False

# ---------------------------------------------------------------------------
# STATUS CODES
# ---------------------------------------------------------------------------

ACTIVE_CODES = {
    200, 201, 301, 302, 303, 307, 308,
    401, 403, 405, 406, 429, 500, 503,
}

DEAD_CODES = {
    404, 410, 451,
}

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
}

# ---------------------------------------------------------------------------
# DEAD CONTENT PHRASES
# ---------------------------------------------------------------------------
# IMPORTANT: Only include phrases that are UNAMBIGUOUS indicators of a dead store.
# Avoid generic terms like "cloudflare", "access denied", "page not found",
# "under construction", "403 forbidden" — these appear on many active sites
# (in scripts, meta tags, footers, error-handler code, etc.)

DEAD_CONTENT_PHRASES = [
    # Shopify-specific dead store messages
    "this store is unavailable",
    "this store does not exist",
    "sorry, this shop is currently unavailable",
    "this shop is currently unavailable",
    "this store is not available",
    "store is currently unavailable",
    "this shop is password protected",
    "this shop has closed",
    "shop has been closed",
    "this store has been deactivated",

    # Account/domain issues
    "account has been suspended",
    "sorry, this page is no longer available",

    # Parked / expired domains (specific phrasing only)
    "this domain is for sale",
    "this domain has expired",
    "buy this domain",
    "domain is parked",

    # Coming soon (specific phrasing only — avoid bare "coming soon" which appears on many sites)
    "website coming soon",
    "no website is configured at this address",
]

# ---------------------------------------------------------------------------
# STEP 1: Pre-process CSV
# ---------------------------------------------------------------------------

_DOT_INSENSITIVE = {"gmail.com", "googlemail.com"}

# Stats from the most recent expand_emails() call — read by the GUI to build the
# Summary_Report. Populated at the end of expand_emails; standalone runs ignore it.
LAST_RUN_STATS = {}


def _normalize_url(u):
    """Dedupe key for a website: drop scheme / www / trailing slash, lowercase."""
    u = str(u or "").strip().lower()
    u = u.replace("https://", "").replace("http://", "")
    if u.startswith("www."):
        u = u[4:]
    return u.rstrip("/")


def _canonical_email(e):
    """Dedupe key for an email: lowercase + collapse Gmail dot/+tag aliases.
    (Only used for matching duplicates — the real address is kept in the file.)"""
    e = str(e or "").strip().lower()
    if "@" not in e:
        return e
    local, domain = e.rsplit("@", 1)
    if domain == "googlemail.com":
        domain = "gmail.com"
    local = local.split("+", 1)[0]
    if domain in _DOT_INSENSITIVE:
        local = local.replace(".", "")
    return f"{local}@{domain}"


def _norm_col(name):
    """Column-name key: lowercase, no spaces/underscores ('Root Domain' == 'root_domain')."""
    return str(name).strip().lower().replace(' ', '').replace('_', '')


def _lookup(columns):
    """{normalized name -> real header}, first occurrence wins."""
    out = {}
    for c in columns:
        out.setdefault(_norm_col(c), c)
    return out


def find_column(columns, wanted):
    """The real header matching `wanted` (case/space/underscore insensitive),
    or None. `columns` is any iterable of names — df.columns, a fieldname list…"""
    return _lookup(columns).get(_norm_col(wanted))


def detect_url_column(columns, override=None):
    """The website column. Aliases first, then the FIRST column — which is
    where the domain always is in these exports, and in everything we write."""
    columns = list(columns)
    if override:
        found = find_column(columns, override)
        if found:
            return found
        raise KeyError(f"URL column '{override}' is not in this file. "
                       f"Columns found: {', '.join(columns[:12])}…")
    lookup = _lookup(columns)
    for alias in URL_COL_ALIASES:
        if _norm_col(alias) in lookup:
            return lookup[_norm_col(alias)]
    return columns[0]


def detect_email_column(df, override=None, url_col=None):
    """The email column, or None if this file simply has no addresses in it.

    Aliases first; failing that we look at the DATA — the first column where a
    good share of the values really are email addresses. A 'description' column
    with one stray '@' does not qualify."""
    columns = list(df.columns)
    if override:
        found = find_column(columns, override)
        if found:
            return found
        raise KeyError(f"Email column '{override}' is not in this file. "
                       f"Columns found: {', '.join(columns[:12])}…")
    lookup = _lookup(columns)
    for alias in EMAIL_COL_ALIASES:
        if _norm_col(alias) in lookup:
            return lookup[_norm_col(alias)]

    for col in columns:
        if col == url_col:
            continue
        sample = df[col].dropna().astype(str)
        sample = sample[sample.str.strip() != ''].head(200)
        if len(sample) < 1:
            continue
        hits = sum(1 for v in sample if EMAIL_FINDER.search(v))
        if hits >= max(1, int(0.25 * len(sample))):
            return col
    return None


def keep_fields(fieldnames, extra=(), keep=None):
    """The columns a DOWNSTREAM file gets: website, email, whichever of
    KEEP_COLUMNS this file actually has, then `extra` (the status columns the
    pipeline adds, matched by exact name).

    Never fails on a missing column — a file with only website + email comes
    back with exactly those two."""
    keep = KEEP_COLUMNS if keep is None else keep
    extra = list(extra)
    # Our own columns are matched by exact name below, so exclude them here:
    # a Storeleads 'status' column must not be answered with our 'Status'.
    lookup = _lookup([c for c in fieldnames if c not in extra])

    out = []
    # The website and email columns are matched by ALIAS, not just by their
    # canonical name. A Storeleads export calls the email column "emails", and
    # nothing renames it — so an exact-name-only match dropped it here, and the
    # derived file (a ready-for-Reoon file!) came out with no addresses in it.
    for name, aliases in ((URL_COLUMN, URL_COL_ALIASES),
                          (EMAIL_COLUMN, EMAIL_COL_ALIASES)):
        actual = lookup.get(_norm_col(name))
        if actual is None:
            for alias in aliases:
                actual = lookup.get(_norm_col(alias))
                if actual is not None:
                    break
        if actual is not None and actual not in out:
            out.append(actual)
    for name in list(keep):
        actual = lookup.get(_norm_col(name))
        if actual is not None and actual not in out:
            out.append(actual)
    for name in extra:
        if name in fieldnames and name not in out:
            out.append(name)
    return out


def trim_rows(rows, extra=(), keep=None):
    """`rows` (list of dicts) with only the downstream columns, in order."""
    if not rows:
        return [], []
    fields = keep_fields(list(rows[0].keys()), extra=extra, keep=keep)
    return [{k: r.get(k, '') for k in fields} for r in rows], fields


def _emails_in(value):
    """Every real address in one messy cell — junk prefixes ("?sales@",
    "+info@") stripped, any separator, lowercased and de-duplicated.
    Returns [''] when there is none, so the row survives with a blank email."""
    raw = '' if value is None else str(value)
    if raw.strip().lower() in ('nan', 'none'):
        raw = ''
    out, seen = [], set()
    for e in EMAIL_FINDER.findall(raw):
        # leading digits are kept (3dshop7@…); a stray '+' artifact is not
        e = e.strip('.').lower().lstrip('+')
        if e and '@' in e and e not in seen:
            seen.add(e)
            out.append(e)
    return out or ['']


def _rename_to(df, actual, target):
    """Rename `actual` to `target`, dropping any other column already sitting on
    that name — the detected column is the authority. -> (df, new name)"""
    if not target or actual == target:
        return df, actual
    if target in df.columns:
        df = df.drop(columns=[target])
    return df.rename(columns={actual: target}), target


def expand_emails(input_file, url_col=None, email_col=None):
    """Cleanup. One row per email address, duplicates removed.

    EVERY column of the uploaded file is kept — only the order changes, with
    website first and email second. Trimming to the useful columns happens
    later, in the files derived from this one (see keep_fields)."""
    print("=" * 50)
    print("STEP 1: Pre-processing CSV...")
    print("=" * 50)

    df = pd.read_csv(input_file, dtype=str)
    if not len(df.columns):
        raise KeyError("This CSV has no columns.")

    url_col_actual   = detect_url_column(df.columns, url_col)
    email_col_actual = detect_email_column(df, email_col, url_col_actual)
    print(f"  URL column            : {url_col_actual}")

    if email_col_actual is None:
        # A domains-only list. Add the column so every row lands on the no-email
        # side and can be sent to the Email Extractor.
        email_col_actual = EMAIL_COLUMN
        df[email_col_actual] = ''
        print(f"  Email column          : (none found — added, blank)")
    else:
        print(f"  Email column          : {email_col_actual}")

    # Expand with pandas rather than a per-row dict copy: these exports are up
    # to ~120 columns wide and copying each row in Python is what made large
    # files crawl. explode() only touches the email column.
    lists = [_emails_in(v) for v in df[email_col_actual].tolist()]
    no_email_rows  = sum(1 for l in lists if l == [''])
    expanded_multi = sum(1 for l in lists if len(l) > 1)
    # Rows with no email KEEP their place with a blank cell — cleanup then
    # SPLITS them into their own file (split_by_email) and they are only
    # processed if you explicitly ask for them.
    df[email_col_actual] = pd.Series(lists, index=df.index, dtype=object)
    clean_df = df.explode(email_col_actual, ignore_index=True)
    clean_df[email_col_actual] = clean_df[email_col_actual].fillna('')

    # Dedupe on the (website, email) PAIR, normalized so trivial variants
    # collapse: URL scheme/www/trailing-slash/case, and Gmail dot/+tag aliases.
    # The same email on a DIFFERENT website is kept. This trims the cleaned file
    # up front so the (slow) website check and the email step do less work.
    before_dedup = len(clean_df)
    clean_df = clean_df.assign(
        _ukey=clean_df[url_col_actual].map(_normalize_url),
        _ekey=clean_df[email_col_actual].map(_canonical_email),
    )
    clean_df = clean_df.drop_duplicates(subset=['_ukey', '_ekey'], keep='first')
    clean_df = clean_df.drop(columns=['_ukey', '_ekey']).reset_index(drop=True)
    removed_duplicates = before_dedup - len(clean_df)

    # Give the two key columns their standard names ('Root Domain' / 'domain'
    # -> 'website', 'Emails' -> 'email') so every later step, and a re-run of
    # this one, finds them without being told. 'website' also avoids colliding
    # with the 'domain' column Reoon adds (it derives its own from the email).
    clean_df, url_col_actual   = _rename_to(clean_df, url_col_actual, URL_COLUMN)
    clean_df, email_col_actual = _rename_to(clean_df, email_col_actual, EMAIL_COLUMN)

    # website first, email second, then every other column exactly as it came.
    order = [url_col_actual, email_col_actual]
    order += [c for c in clean_df.columns if c not in order]
    clean_df = clean_df[order]

    print(f"\n  Original rows        : {len(df)}")
    print(f"  No-email sites (kept): {no_email_rows}")
    print(f"  Expanded (multi)     : {expanded_multi}")
    print(f"  Removed (duplicates) : {removed_duplicates}")
    print(f"  Final rows           : {len(clean_df)}")
    print(f"  Columns kept ({len(clean_df.columns)}, all of them): "
          f"{', '.join(list(clean_df.columns)[:8])}"
          f"{'…' if len(clean_df.columns) > 8 else ''}")
    print()

    global LAST_RUN_STATS
    LAST_RUN_STATS = {
        "url_column": url_col_actual,
        "email_column": email_col_actual,
        "original_rows": len(df),
        "columns_kept": len(clean_df.columns),
        "no_email_rows_at_clean": no_email_rows,
        "expanded_multi": expanded_multi,
        "removed_duplicates": removed_duplicates,
        "final_rows": len(clean_df),
    }

    return clean_df, url_col_actual, email_col_actual


# ---------------------------------------------------------------------------
# STEP 2: URL checking
# ---------------------------------------------------------------------------

def extract_visible_text(html: str) -> str:
    """
    Extract only the VISIBLE text from HTML, stripping out <script>, <style>,
    <noscript>, and HTML comments. This prevents false positives where dead
    phrases appear in JS error handlers, CSS comments, or hidden meta tags
    on otherwise healthy sites.
    """
    try:
        soup = BeautifulSoup(html, 'html.parser')
        for tag in soup(["script", "style", "noscript", "template"]):
            tag.decompose()
        return soup.get_text(separator=' ').lower()
    except Exception:
        # Fallback to raw HTML if parsing fails
        return html.lower()


def is_dead_content(html: str) -> bool:
    """Check if the VISIBLE page text contains known dead/unavailable store phrases."""
    visible_text = extract_visible_text(html)

    for phrase in DEAD_CONTENT_PHRASES:
        if phrase.lower() in visible_text:
            if DEBUG_DEAD_PHRASES:
                print(f"    [DEAD phrase matched: '{phrase}']")
            return True
    return False


# Number of times DNS / connection attempts are retried before giving up. Bulk
# runs (tens of thousands of domains, many workers) can transiently rate-limit
# the OS/router/ISP resolver; a single failure must NOT permanently mark a live
# store Dead, so we retry with backoff.
DNS_ATTEMPTS = 4
DNS_BACKOFF  = 0.4
HTTP_RETRIES = 2      # extra retries on timeout / connection error


# ---------------------------------------------------------------------------
# IS IT THE SITE, OR IS IT US?
# ---------------------------------------------------------------------------
# When the internet drops, EVERY domain fails to resolve and would be recorded
# as Dead — permanently, because cached verdicts never expire. One 5-minute
# outage silently killed ~4,600 real leads before this guard existed.
#
# So a "Dead" verdict that came from a DNS/connection failure is only believed
# once we have confirmed OUR network is up, by resolving hosts that are always
# reachable. If the network is down we wait for it and re-check the domain,
# rather than blaming the site.

NET_PROBE_HOSTS = ("google.com", "cloudflare.com", "microsoft.com")
NET_PROBE_TTL = 5.0        # seconds a probe result is reused for
NET_WAIT_MAX = 3600.0      # stop waiting for the network after an hour
NET_POLL = 10.0            # seconds between probes while offline

_net_lock = threading.Lock()
_net_state = {"ok": True, "checked_at": 0.0}


def network_is_up(ttl: float = NET_PROBE_TTL) -> bool:
    """True if THIS machine can reach the internet.

    Result is shared between threads and reused for `ttl` seconds — when a
    20-worker run hits an outage all workers ask at once, and one probe is
    enough to answer them all.
    """
    now = time.time()
    with _net_lock:
        if now - _net_state["checked_at"] < ttl:
            return _net_state["ok"]

    ok = False
    for host in NET_PROBE_HOSTS:
        try:
            socket.getaddrinfo(host, None, socket.AF_INET)
            ok = True
            break
        except Exception:
            continue

    with _net_lock:
        _net_state["ok"] = ok
        _net_state["checked_at"] = time.time()
    return ok


def wait_for_network(log=print, should_stop=None, max_wait=None) -> bool:
    """Block while the internet is down. True once it is back, False if we gave
    up or were asked to stop. Nothing is recorded while we wait.

    max_wait/poll default to the module constants at CALL time, not at import
    time — a default argument would freeze them and make the values impossible
    to change once loaded."""
    max_wait = NET_WAIT_MAX if max_wait is None else max_wait
    if network_is_up():
        return True
    started = time.time()
    log("  !! the internet looks DOWN - pausing. Nothing is marked Dead "
        "while offline, so no leads are lost; this resumes by itself.")
    while time.time() - started < max_wait:
        if should_stop and should_stop():
            return False
        time.sleep(NET_POLL)
        if network_is_up(ttl=0):
            log(f"  OK network is back after "
                f"{(time.time() - started) / 60:.1f} min - carrying on.")
            return True
    log(f"  !! still offline after {max_wait / 60:.0f} min - stopping so that "
        f"nothing is wrongly recorded.")
    return False


def check_site_verified(url, log=print, should_stop=None):
    """check_site(), but a Dead verdict is only trusted when our own network is
    verifiably up. Returns (code, status) or None if we had to give up offline.

    A site that answers with ANY http status is genuinely reachable, so only a
    no-response Dead needs this second opinion — that is the one an outage
    fakes."""
    for _ in range(3):
        code, status = check_site(url)
        if status == "Active" or code is not None:
            return code, status              # the site really answered
        if network_is_up():
            return code, status              # our line is fine — it is dead
        if not wait_for_network(log=log, should_stop=should_stop):
            return None                      # offline; record nothing
    return code, status


def resolve_dns(hostname: str, attempts: int = DNS_ATTEMPTS,
                delay: float = DNS_BACKOFF) -> bool:
    """True if the host resolves. Resilient to transient failures under load:
    tries IPv4 (AF_INET) a few times with backoff — IPv4-only avoids slow/flaky
    IPv6 (AAAA) lookups — then one any-family attempt to catch IPv6-only hosts.
    Only returns False when the name genuinely will not resolve."""
    for i in range(attempts):
        try:
            socket.getaddrinfo(hostname, None, socket.AF_INET)
            return True
        except socket.gaierror:
            pass
        except Exception:
            pass
        if i < attempts - 1:
            time.sleep(delay * (i + 1))
    try:
        socket.getaddrinfo(hostname, None)   # IPv6-only / last chance
        return True
    except Exception:
        return False


def extract_hostname(url: str) -> str:
    """Extract hostname from a URL for DNS check."""
    url = url.replace('https://', '').replace('http://', '').split('/')[0]
    return url


def domain_key(url: str) -> str:
    """Cache / dedupe key for a website: bare lowercase hostname.

    'https://WWW.Shop.com/collections/all' -> 'shop.com'.  Every row that maps
    to the same key is the SAME site, so it is checked once per run and
    remembered across runs (see domain_cache.py)."""
    return extract_hostname(_normalize_url(url))


def _classify(status_code, response) -> str:
    """Active/Dead from a real HTTP response. Unknown codes (e.g. 409) count as
    Active as long as a response came back — only DEAD_CODES or a known
    dead-store page are Dead."""
    if status_code in DEAD_CODES:
        return "Dead"
    if status_code in ACTIVE_CODES:
        return "Dead" if is_dead_content(response.text) else "Active"
    return "Active" if (response is not None and response.url) else "Dead"


def check_site(url):
    """Check ONE website -> (status_code, 'Active'|'Dead').

    This is the core network logic (DNS + HTTP + dead-store content). It takes a
    plain URL so the same site is never checked twice: callers key it by
    domain_key() and reuse the verdict for every row of that domain.

    Robust to transient failures: DNS and HTTP are retried with backoff so a
    momentarily rate-limited resolver / connection does not wrongly flag a live
    store as Dead."""
    original_url = str(url or '').strip()

    hostname = extract_hostname(original_url)
    if not hostname or not resolve_dns(hostname):
        return None, 'Dead'

    def attempt(url_to_try, timeout):
        return requests.get(url_to_try, timeout=timeout, allow_redirects=True,
                            headers=HEADERS, verify=False)

    https_url = original_url if original_url.startswith('http') else 'https://' + original_url
    http_url = 'http://' + original_url.replace('https://', '').replace('http://', '')

    # Try https, retrying transient timeout/connection errors with backoff, then
    # fall back to http. Only Dead once every attempt has genuinely failed.
    for i in range(HTTP_RETRIES + 1):
        try:
            response = attempt(https_url, 15 + 5 * i)
            return response.status_code, _classify(response.status_code, response)
        except requests.exceptions.SSLError:
            break  # cert problem — try plain http below
        except (requests.exceptions.Timeout,
                requests.exceptions.ConnectionError):
            if i < HTTP_RETRIES:
                time.sleep(0.5 * (i + 1))
                continue
        except Exception:
            break

    # http fallback (also retried once)
    for i in range(HTTP_RETRIES + 1):
        try:
            response = attempt(http_url, 20)
            return response.status_code, _classify(response.status_code, response)
        except (requests.exceptions.Timeout,
                requests.exceptions.ConnectionError):
            if i < HTTP_RETRIES:
                time.sleep(0.5 * (i + 1))
                continue
            break
        except Exception:
            break

    return None, 'Dead'


def check_url(row_data):
    """Row-level wrapper kept for backwards compatibility: checks the URL in
    row_data[URL_COLUMN] and returns the row with 'Status Code' / 'Status'.
    Prefer check_rows() — it de-duplicates domains and uses the cache."""
    code, status = check_site(row_data.get(URL_COLUMN, ''))
    return {**row_data, 'Status Code': code, 'Status': status}


# ---------------------------------------------------------------------------
# STEP 2b: BULK checking — one network call per unique domain, cache-aware
# ---------------------------------------------------------------------------

def check_rows(rows, url_col, workers=MAX_WORKERS, cache=None, max_age_days=0,
               label_active='Active', label_inactive='Dead',
               log=print, progress=None, should_stop=None):
    """Check every row's website and return (active_rows, inactive_rows, stats).

    Two speed-ups over checking row-by-row:
      * IN-RUN de-duplication — exports repeat the same domain on many rows
        (one per email / technology); each unique domain hits the network once
        and the verdict is copied to all of its rows.
      * ACROSS-RUN cache — domains already verified in an earlier campaign are
        answered from domain_cache and never touched again.

    `cache`         : a domain_cache.DomainCache (or None to disable).
    `max_age_days`  : 0 = cached verdicts never expire; >0 = re-check older ones.
    `progress(done, total)` is called with UNIQUE-domain counts (the real work).
    `should_stop()`  -> True aborts; whatever is unchecked comes back Inactive.
    """
    groups = {}
    for row in rows:
        groups.setdefault(domain_key(row.get(url_col, '')), []).append(row)

    blank_rows = groups.pop('', [])          # rows with no URL at all
    unique = list(groups)

    hits = cache.get_many(unique, max_age_days) if cache is not None else {}
    results = {k: v for k, v in hits.items()}
    to_check = [k for k in unique if k not in results]

    log(f"  {len(rows)} rows -> {len(unique)} unique domains | "
        f"{len(hits)} already verified (cache) | {len(to_check)} to check")

    total = len(to_check)
    done = 0
    stopped = False
    offline = 0
    if to_check:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futs = {ex.submit(check_site_verified, k, log, should_stop): k
                    for k in to_check}
            for fut in as_completed(futs):
                key = futs[fut]
                try:
                    verdict = fut.result()
                except Exception:
                    verdict = (None, 'Dead')
                if verdict is None:
                    # We were offline and could not get a trustworthy answer.
                    # Leave the domain UNKNOWN so the next run checks it again,
                    # instead of poisoning the cache with a false Dead.
                    offline += 1
                    done += 1
                    continue
                code, status = verdict
                results[key] = (status, code)
                if cache is not None:
                    cache.put(key, status, code)
                done += 1
                if progress and (done % 25 == 0 or done == total):
                    progress(done, total)
                if should_stop and not stopped and should_stop():
                    stopped = True
                    for f in futs:
                        f.cancel()
        if cache is not None:
            cache.flush()

    active, inactive = [], []
    unknown_rows = 0
    for key, grouped in groups.items():
        if key not in results:
            # Never got a trustworthy answer (we were offline). These rows are
            # deliberately written NOWHERE: an unchecked site must not be filed
            # as Inactive. Nothing was cached either, so the next run checks
            # them properly — they stay in 01_Cleaned_With_Emails.csv.
            unknown_rows += len(grouped)
            continue
        status, code = results[key]
        label = label_active if status == 'Active' else label_inactive
        for row in grouped:
            out = {**row, 'Status Code': code, 'Status': label}
            (active if status == 'Active' else inactive).append(out)
    for row in blank_rows:
        inactive.append({**row, 'Status Code': None, 'Status': label_inactive})

    if offline:
        log(f"  !! {offline} domain(s) could not be checked while the internet "
            f"was down ({unknown_rows} rows). They were NOT marked Dead and "
            f"NOT cached — re-run this file to finish them.")

    stats = {
        'rows': len(rows),
        'unique_domains': len(unique),
        'cache_hits': len(hits),
        'network_checks': done,
        'no_url_rows': len(blank_rows),
        'active_rows': len(active),
        'inactive_rows': len(inactive),
        'offline_unchecked': offline,
        'offline_rows': unknown_rows,
        'stopped': stopped,
    }
    return active, inactive, stats


# ---------------------------------------------------------------------------
# STEP 1b: drop government / military / education / research records
# ---------------------------------------------------------------------------

def apply_domain_rules(df, url_col=URL_COLUMN, email_col=EMAIL_COLUMN,
                       name_col=None, log=print):
    """Classify every row and split off the ones no campaign may touch.

    Returns (campaign_df, excluded_df, review_df, stats).

    This runs at CLEANUP, before the with-email / no-email split, so a .gov.in
    or .ac.uk record cannot reach ANY later file — not the Reoon-ready folders,
    not the no-email file, not the email extractor.

      * campaign_df — everything that may be mailed. Keeps its REVIEW rows
        (a .org business is not a charity), each marked so you can see it.
      * excluded_df — campaign_eligible = NO. Written to its own file, never
        silently dropped.
      * review_df   — a COPY of the flagged rows, for a human to glance at.
        These are still in campaign_df; nothing is lost either way.

    The rules live in domain_rules.py. See that file to add a country.
    """
    if name_col is None:
        name_col = domain_rules.find_name_column(df.columns)

    verdicts = [
        domain_rules.classify(row.get(url_col, ""),
                              row.get(name_col, "") if name_col else "",
                              row.get(email_col, ""))
        for row in df.to_dict("records")
    ]

    out = df.copy()
    for col in domain_rules.OUTPUT_COLUMNS:
        out[col] = [v[col] for v in verdicts]

    eligible = out["campaign_eligible"]
    campaign_df = out[eligible != "NO"].reset_index(drop=True)
    excluded_df = out[eligible == "NO"].reset_index(drop=True)
    review_df = campaign_df[campaign_df["review_flag"] != ""].reset_index(drop=True)

    counts = excluded_df["domain_category"].value_counts().to_dict()
    stats = {
        "name_column": name_col or "",
        "total": len(out),
        "eligible": len(campaign_df),
        "excluded": len(excluded_df),
        "review": len(review_df),
        "excluded_government": counts.get("GOVERNMENT", 0),
        "excluded_education": counts.get("EDUCATION", 0),
        "excluded_military": counts.get("MILITARY", 0),
        "excluded_research": counts.get("RESEARCH", 0),
        "excluded_institutional": counts.get("INSTITUTIONAL", 0),
        "excluded_invalid_domain": counts.get("UNKNOWN", 0),
    }

    log("\n  --- domain rules (gov / military / education / research) ---")
    log(f"  Name column used     : {name_col or '(none in this file)'}")
    log(f"  Total records        : {stats['total']}")
    log(f"  Commercial/eligible  : {stats['eligible']}")
    log(f"  Government excluded  : {stats['excluded_government']}")
    log(f"  Education excluded   : {stats['excluded_education']}")
    log(f"  Military excluded    : {stats['excluded_military']}")
    log(f"  Research excluded    : {stats['excluded_research']}")
    log(f"  Institutional excl.  : {stats['excluded_institutional']}")
    log(f"  Invalid/missing domain: {stats['excluded_invalid_domain']}")
    log(f"  Flagged for review   : {stats['review']} (kept, listed separately)")
    return campaign_df, excluded_df, review_df, stats


# ---------------------------------------------------------------------------
# STEP 1c: split the cleaned data into "has email" / "no email"
# ---------------------------------------------------------------------------

def split_by_email(df, email_col):
    """(with_email_df, no_email_df) — rows whose email cell is blank are split
    off so the (slow) website check runs ONLY on rows we can actually mail.
    The no-email side is saved to its own file and processed separately, on
    demand, because it cannot produce a Reoon-ready address by itself."""
    if email_col not in df.columns:
        return df.iloc[0:0].copy(), df.copy()
    has = df[email_col].fillna('').astype(str).str.contains('@', regex=False)
    return (df[has].reset_index(drop=True).copy(),
            df[~has].reset_index(drop=True).copy())


# ---------------------------------------------------------------------------
# STEP 3: File writer helper
# ---------------------------------------------------------------------------

def get_new_writer(status, index, fieldnames):
    filename = os.path.join(OUTPUT_DIR, f"{status}_websites_{index}.csv")
    f = open(filename, 'w', newline='', encoding='utf-8')
    writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction='ignore')
    writer.writeheader()
    print(f"  >> Created new file: {filename}")
    return f, writer


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

def _write_rows(rows, status, fieldnames, records_per_file=RECORDS_PER_FILE):
    """Write rows to <status>_websites_N.csv, rolling every records_per_file."""
    idx = 0
    count = records_per_file          # forces the first file to be created
    f = writer = None
    for row in rows:
        if count >= records_per_file:
            if f:
                f.close()
            idx += 1
            count = 0
            f, writer = get_new_writer(status, idx, fieldnames)
        writer.writerow(row)
        count += 1
    if f:
        f.close()
    return idx


if __name__ == '__main__':
    import argparse
    from domain_cache import DomainCache

    ap = argparse.ArgumentParser(
        description="Clean a leads CSV and check every website (Active / Dead).")
    ap.add_argument('input', nargs='?', default=INPUT_FILE)
    ap.add_argument('--output-dir', default=OUTPUT_DIR)
    ap.add_argument('--url-col', default=None,
                    help="the website column (default: auto-detected)")
    ap.add_argument('--email-col', default=None,
                    help="the email column (default: auto-detected)")
    ap.add_argument('--all-columns', action='store_true',
                    help="keep every column in the checked files too "
                         "(default: website, email + KEEP_COLUMNS)")
    ap.add_argument('--workers', type=int, default=MAX_WORKERS)
    ap.add_argument('--no-cache', action='store_true',
                    help="do not read/write the verified-domain cache")
    ap.add_argument('--recheck-days', type=float, default=0,
                    help="re-check cached domains older than N days (0 = never)")
    ap.add_argument('--include-no-email', action='store_true',
                    help="also check rows that have NO email "
                         "(default: they are only saved to a separate file)")
    args = ap.parse_args()

    OUTPUT_DIR = args.output_dir
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    # Step 1 — Pre-process, then SPLIT into "has email" / "no email"
    clean_df, url_col_actual, email_col_actual = expand_emails(
        args.input, args.url_col, args.email_col)

    clean_dir = os.path.join(OUTPUT_DIR, layout.DIR_CLEANED)
    os.makedirs(clean_dir, exist_ok=True)

    # Government / military / education / research records are removed HERE, so
    # nothing downstream can ever mail them.
    clean_df, excluded_df, review_df, _ = apply_domain_rules(
        clean_df, url_col_actual, email_col_actual)
    if len(excluded_df):
        excl_file = os.path.join(clean_dir, layout.EXCLUDED_FILENAME)
        excluded_df.to_csv(excl_file, index=False)
        print(f"  Excluded ({len(excluded_df)} rows) -> {excl_file}")
    if len(review_df):
        rev_file = os.path.join(clean_dir, layout.REVIEW_FILENAME)
        review_df.to_csv(rev_file, index=False)
        print(f"  Review   ({len(review_df)} rows) -> {rev_file}")

    with_df, no_df = split_by_email(clean_df, email_col_actual)
    with_file = os.path.join(clean_dir, layout.CLEANED_WITH_EMAIL_FILENAME)
    no_file   = os.path.join(clean_dir, layout.CLEANED_NO_EMAIL_FILENAME)
    with_df.to_csv(with_file, index=False)
    if len(no_df):
        no_df.to_csv(no_file, index=False)

    print(f"  With emails ({len(with_df)} rows) -> {with_file}")
    print(f"  No  emails  ({len(no_df)} rows) -> "
          f"{no_file if len(no_df) else '(none)'}")
    if len(no_df) and not args.include_no_email:
        print("  No-email rows are NOT website-checked "
              "(re-run with --include-no-email to process them).\n")

    work_df = pd.concat([with_df, no_df]) if args.include_no_email else with_df
    if not len(work_df):
        print("Nothing to check.")
        raise SystemExit(0)

    # Step 2 — Check URLs (once per unique domain, skipping cached ones)
    print("=" * 50)
    print("STEP 2: Checking URLs...")
    print("=" * 50)

    cache = None if args.no_cache else DomainCache()
    if cache:
        print(f"  Cache: {cache.count()} domains already verified "
              f"({cache.path})")

    started = time.time()
    rows = work_df.to_dict('records')
    active, dead, stats = check_rows(
        rows, url_col_actual, workers=args.workers, cache=cache,
        max_age_days=args.recheck_days,
        progress=lambda d, t: print(f"  checked {d}/{t} domains", end='\r'))
    if cache:
        cache.close()

    # Derived files are trimmed to website + email + KEEP_COLUMNS (whatever of
    # it this file has). --all-columns keeps everything instead.
    extra = ['Status Code', 'Status']
    if args.all_columns:
        fieldnames = list(rows[0].keys()) + extra
    else:
        fieldnames = keep_fields(list(rows[0].keys()) + extra, extra=extra)
        print(f"  Columns in the checked files ({len(fieldnames)}): "
              f"{', '.join(fieldnames)}")
    n_active_files = _write_rows(active, 'active', fieldnames)
    n_dead_files   = _write_rows(dead, 'dead', fieldnames)

    print(f"""
==================== DONE ====================
Rows processed       : {stats['rows']}
Unique domains       : {stats['unique_domains']}
Answered from cache  : {stats['cache_hits']}
Actually checked     : {stats['network_checks']}
Total Active         : {len(active)} across {n_active_files} file(s)
Total Dead           : {len(dead)} across {n_dead_files} file(s)
Elapsed              : {time.time() - started:.0f}s
Output folder        : {OUTPUT_DIR}/
==============================================
""")