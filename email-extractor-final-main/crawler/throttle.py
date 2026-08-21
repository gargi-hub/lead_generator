"""
throttle.py

The brake the crawler never had.

Before this module every download went out the moment a worker thread was free.
With 20 workers pointed at a list where thousands of rows are Wix (or Square
Online, or Squarespace) stores, that reads to the host as one client hammering
their edge from a single IP - so they answer 429 "Too Many Requests", and from
then on the whole run is crawling block pages instead of websites.

Three brakes, smallest to largest:

    per host      never two requests to the same hostname closer than
                  HOST_MIN_INTERVAL apart, and a host that answers 429 goes
                  into an exponential cooldown of its own.

    per platform  the interesting one. Wix stores live on custom domains, so
                  per-host limits do nothing: it is a thousand DIFFERENT hosts
                  sharing one edge. The platform is recognised from the
                  response headers (x-wix-*, server: Pepyaka, Weebly, ...), so
                  when enough of them rate-limit us, EVERY site on that
                  platform is paused at once - and the run carries on with the
                  rows that are not affected.

    global        if 429s are arriving from everywhere at once, the IP itself
                  is being throttled. Everything pauses briefly.

A cooldown longer than THROTTLE_MAX_WAIT is not waited out - wait() returns
False and the caller defers that site, so a 30-minute Wix pause parks the Wix
rows for later instead of holding 20 threads hostage. The extraction core turns
that into a retry round (see email_extract_core.run_extraction).

Every setting is read from config.py and can be overridden by an environment
variable of the same name, so a run can be made gentler without a code change:

    set THROTTLE_HOST_MIN_INTERVAL=2.0
    set THROTTLE_MAX_RPS=4
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from urllib.parse import urlparse

try:
    import config
except Exception:                                    # importable stand-alone
    config = None


# --------------------------------------------------------------------------- #
# Settings - config.py value, overridable by an env var of the same name
# --------------------------------------------------------------------------- #

def _setting(name, default):
    raw = os.environ.get(name)
    if raw is None:
        raw = getattr(config, name, None) if config is not None else None
    if raw is None:
        return default
    try:
        return type(default)(raw)
    except (TypeError, ValueError):
        return default


def _reload():
    global ENABLED, HOST_MIN_INTERVAL, MAX_RPS, MAX_WAIT
    global HOST_COOLDOWN_BASE, HOST_COOLDOWN_MAX
    global PLATFORM_STRIKES, PLATFORM_WINDOW
    global PLATFORM_COOLDOWN_BASE, PLATFORM_COOLDOWN_MAX
    global GLOBAL_STRIKES, GLOBAL_WINDOW, GLOBAL_COOLDOWN

    ENABLED = bool(_setting("THROTTLE_ENABLED", 1))
    # One request per host per this many seconds.
    HOST_MIN_INTERVAL = _setting("THROTTLE_HOST_MIN_INTERVAL", 1.0)
    # Ceiling on requests per second across every host together.
    MAX_RPS = _setting("THROTTLE_MAX_RPS", 8.0)
    # A cooldown longer than this is not slept through: the site is deferred.
    MAX_WAIT = _setting("THROTTLE_MAX_WAIT", 300.0)

    HOST_COOLDOWN_BASE = _setting("THROTTLE_HOST_COOLDOWN", 60.0)
    HOST_COOLDOWN_MAX = _setting("THROTTLE_HOST_COOLDOWN_MAX", 900.0)

    # 429s from one platform, inside PLATFORM_WINDOW, before it is paused.
    PLATFORM_STRIKES = _setting("THROTTLE_PLATFORM_STRIKES", 5)
    PLATFORM_WINDOW = _setting("THROTTLE_PLATFORM_WINDOW", 120.0)
    PLATFORM_COOLDOWN_BASE = _setting("THROTTLE_PLATFORM_COOLDOWN", 300.0)
    PLATFORM_COOLDOWN_MAX = _setting("THROTTLE_PLATFORM_COOLDOWN_MAX", 3600.0)

    GLOBAL_STRIKES = _setting("THROTTLE_GLOBAL_STRIKES", 25)
    GLOBAL_WINDOW = _setting("THROTTLE_GLOBAL_WINDOW", 60.0)
    GLOBAL_COOLDOWN = _setting("THROTTLE_GLOBAL_COOLDOWN", 180.0)


_reload()

# Statuses that mean "you are going too fast", as opposed to "go away" (403) or
# "broken" (500). 509 is bandwidth-limit-exceeded, used by cheap shared hosts.
RATE_LIMIT_STATUSES = (429, 503, 509)


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #

_lock = threading.Lock()

_host_next = {}        # host -> earliest next request
_host_until = {}       # host -> cooldown end
_host_strikes = {}     # host -> consecutive rate-limit hits
_host_platform = {}    # host -> platform, learned from its headers

_platform_until = {}
_platform_strikes = {}

_global_next = 0.0                    # rate-limiter slot
_global_until = 0.0                   # cooldown end

_recent = deque()                     # (when, platform) per rate-limit hit
_counters = {"requests": 0, "rate_limited": 0, "deferred": 0, "slept": 0.0}

_stop_check = None                    # () -> bool, set by the caller
_logger = None                        # fn(str), set by the caller
_events = deque(maxlen=50)


def set_stop_check(fn):
    """Give the throttle a way to abandon a sleep when the run is stopping."""
    global _stop_check
    _stop_check = fn


def set_logger(fn):
    """Where 'paused wix for 5 min' notices go. Defaults to silence."""
    global _logger
    _logger = fn


def configure(**kwargs):
    """Override settings at runtime, e.g. configure(HOST_MIN_INTERVAL=2.0)."""
    for key, value in kwargs.items():
        if value is None:
            continue
        if key in globals() and not key.startswith("_"):
            globals()[key] = value


def _say(text):
    _events.append((time.time(), text))
    if _logger:
        try:
            _logger(text)
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# Recognising which platform a site is hosted on
# --------------------------------------------------------------------------- #

# Server names that say nothing about who runs the site - every second host on
# the internet answers with one of these, so they must never become a platform
# key or a single 429 would pause the entire run.
_GENERIC_SERVERS = {
    "nginx", "apache", "apache2", "httpd", "cloudflare", "microsoft-iis",
    "litespeed", "openresty", "gunicorn", "caddy", "envoy", "istio-envoy",
    "awselb", "amazons3", "cloudfront", "gse", "gws", "ats", "tengine",
    "varnish", "jetty", "tomcat", "server", "lighttpd", "cowboy", "unknown",
}

# Header prefixes that identify a platform outright.
_HEADER_SIGNS = (
    ("wix", ("x-wix-", "x-seen-by")),
    ("shopify", ("x-shopify-", "x-shopid", "x-sorting-hat-")),
    ("squarespace", ("x-contextid",)),
    ("weebly", ("x-weebly-",)),           # Square Online runs on Weebly
    ("bigcommerce", ("x-bc-",)),
    ("wordpress-com", ("x-hacker", "x-ac")),
    ("hubspot", ("x-hs-",)),
    ("webflow", ("x-wf-",)),
)

_SERVER_SIGNS = (
    ("wix", ("pepyaka",)),
    ("shopify", ("shopify",)),
    ("squarespace", ("squarespace",)),
    ("weebly", ("weebly",)),
    ("godaddy", ("godaddy", "secureserver")),
    ("sucuri", ("sucuri",)),
)


def platform_of(headers):
    """Which hosting platform answered, as far as the headers give it away.

    Falls back to the `server` header itself when it names something specific -
    that is how a platform we have never heard of still gets grouped and paused
    together rather than one host at a time.
    """
    if not headers:
        return None
    try:
        low = {str(k).lower(): str(v).lower() for k, v in headers.items()}
    except Exception:
        return None

    names = tuple(low)
    for platform, prefixes in _HEADER_SIGNS:
        for prefix in prefixes:
            if any(n.startswith(prefix) for n in names):
                return platform

    server = low.get("server", "")
    powered = low.get("x-powered-by", "")
    for platform, marks in _SERVER_SIGNS:
        if any(m in server for m in marks) or any(m in powered for m in marks):
            return platform

    token = server.split("/")[0].strip()
    if token and token not in _GENERIC_SERVERS and len(token) <= 24:
        return token
    return None


def host_of(url):
    try:
        netloc = urlparse(str(url)).netloc or str(url)
    except Exception:
        netloc = str(url)
    host = netloc.lower().split("@")[-1].split("/")[0].split(":")[0]
    return host[4:] if host.startswith("www.") else host


def _retry_after(headers):
    """The server's own Retry-After, in seconds. 0 when it did not say."""
    if not headers:
        return 0.0
    try:
        for key, value in headers.items():
            if str(key).lower() == "retry-after":
                return max(0.0, min(float(str(value).strip()), HOST_COOLDOWN_MAX))
    except (TypeError, ValueError):
        pass
    return 0.0


# --------------------------------------------------------------------------- #
# Waiting
# --------------------------------------------------------------------------- #

def _sleep(seconds):
    """Sleep in slices so a STOP is noticed. False = give up, we are stopping."""
    end = time.monotonic() + seconds
    while True:
        left = end - time.monotonic()
        if left <= 0:
            with _lock:
                _counters["slept"] += seconds
            return True
        if _stop_check is not None:
            try:
                if _stop_check():
                    return False
            except Exception:
                pass
        time.sleep(min(0.5, left))


def _cooldown_until(host):
    """When this host may be touched again, and what is holding it back.
    Caller holds the lock."""
    until, why = 0.0, ""
    if _global_until > until:
        until, why = _global_until, "the whole run"
    platform = _host_platform.get(host)
    if platform:
        p_until = _platform_until.get(platform, 0.0)
        if p_until > until:
            until, why = p_until, platform
    h_until = _host_until.get(host, 0.0)
    if h_until > until:
        until, why = h_until, host
    return until, why


def wait(url):
    """Block until it is polite to fetch `url`.

    True  - go ahead.
    False - do not fetch: either the run is stopping, or the cooldown in force
            is longer than THROTTLE_MAX_WAIT and the caller should defer this
            site to a later retry round rather than sit on a thread.
    """
    if not ENABLED:
        return True
    host = host_of(url)
    if not host:
        return True

    global _global_next
    while True:
        now = time.monotonic()
        with _lock:
            until, _why = _cooldown_until(host)
        if until > now:
            if until - now > MAX_WAIT:
                with _lock:
                    _counters["deferred"] += 1
                return False
            if not _sleep(until - now):
                return False
            continue

        # Reserve this request's slot: one per host per HOST_MIN_INTERVAL, and
        # no more than MAX_RPS across every host together.
        with _lock:
            now = time.monotonic()
            until, _why = _cooldown_until(host)
            if until > now:
                continue                       # a cooldown landed meanwhile
            gap = (1.0 / MAX_RPS) if MAX_RPS > 0 else 0.0
            when = max(now, _host_next.get(host, 0.0), _global_next)
            _host_next[host] = when + HOST_MIN_INTERVAL
            _global_next = when + gap
            _counters["requests"] += 1
            if len(_host_next) > 20000:
                _prune(now)

        delay = when - time.monotonic()
        if delay > 0 and not _sleep(delay):
            return False
        return True


def _prune(now):
    """Drop hosts we hold nothing against any more (caller holds the lock)."""
    for store in (_host_next, _host_until):
        for key in [k for k, v in store.items() if v <= now]:
            store.pop(key, None)
    if len(_host_platform) > 40000:
        _host_platform.clear()


# --------------------------------------------------------------------------- #
# Recording what came back
# --------------------------------------------------------------------------- #

def note(url, status_code, headers=None):
    """Feed one response back in. This is what makes the brakes bite."""
    if not ENABLED:
        return
    host = host_of(url)
    if not host:
        return

    global _global_until
    platform = platform_of(headers)
    now = time.monotonic()
    with _lock:
        if platform:
            _host_platform[host] = platform
        else:
            platform = _host_platform.get(host)

        if is_rate_limited(status_code):
            _counters["rate_limited"] += 1
            asked = _retry_after(headers)
            strikes = _host_strikes[host] = _host_strikes.get(host, 0) + 1
            cooldown = min(HOST_COOLDOWN_MAX,
                           HOST_COOLDOWN_BASE * (2 ** (strikes - 1)))
            _host_until[host] = now + max(cooldown, asked)

            _recent.append((now, platform or ""))
            cutoff = now - max(PLATFORM_WINDOW, GLOBAL_WINDOW)
            while _recent and _recent[0][0] < cutoff:
                _recent.popleft()

            # ---- platform brake ------------------------------------------ #
            if platform:
                hits = sum(1 for when, p in _recent
                           if p == platform and when >= now - PLATFORM_WINDOW)
                if hits >= PLATFORM_STRIKES and _platform_until.get(platform, 0) <= now:
                    n = _platform_strikes[platform] = _platform_strikes.get(platform, 0) + 1
                    pause = min(PLATFORM_COOLDOWN_MAX,
                                PLATFORM_COOLDOWN_BASE * (2 ** (n - 1)))
                    pause = max(pause, asked)
                    _platform_until[platform] = now + pause
                    _say(f"rate limited by {platform} ({hits} hits) - pausing "
                         f"every {platform} site for {pause / 60:.0f} min")

            # ---- global brake -------------------------------------------- #
            recent_all = sum(1 for when, _p in _recent if when >= now - GLOBAL_WINDOW)
            if recent_all >= GLOBAL_STRIKES and _global_until <= now:
                _global_until = now + GLOBAL_COOLDOWN
                _say(f"{recent_all} rate-limits in {GLOBAL_WINDOW:.0f}s - this "
                     f"IP is being throttled; pausing everything for "
                     f"{GLOBAL_COOLDOWN / 60:.0f} min")
            return

        try:
            code = int(status_code or 0)
        except (TypeError, ValueError):
            code = 0
        if 200 <= code < 400:
            # A clean answer clears this host's record. Platform strikes are
            # kept: they are what makes the next pause longer than the last.
            _host_strikes.pop(host, None)
            _host_until.pop(host, None)


def is_rate_limited(status_code):
    try:
        return int(status_code) in RATE_LIMIT_STATUSES
    except (TypeError, ValueError):
        return False


def paused_platforms():
    """{platform: seconds still to wait} for whatever is currently paused."""
    now = time.monotonic()
    with _lock:
        return {p: round(t - now, 1) for p, t in _platform_until.items() if t > now}


def snapshot():
    """Everything a caller might want to log about how the brakes are doing."""
    now = time.monotonic()
    with _lock:
        return {
            "requests": _counters["requests"],
            "rate_limited": _counters["rate_limited"],
            "deferred": _counters["deferred"],
            "slept_seconds": round(_counters["slept"], 1),
            "paused_platforms": {p: round(t - now, 1)
                                 for p, t in _platform_until.items() if t > now},
            "paused_hosts": sum(1 for t in _host_until.values() if t > now),
            "global_pause": max(0.0, round(_global_until - now, 1)),
            "events": [text for _when, text in list(_events)[-10:]],
        }


def reset():
    """Forget every strike and cooldown (used between runs, and by tests)."""
    global _global_next, _global_until
    with _lock:
        _host_next.clear()
        _host_until.clear()
        _host_strikes.clear()
        _host_platform.clear()
        _platform_until.clear()
        _platform_strikes.clear()
        _recent.clear()
        _events.clear()
        _global_next = 0.0
        _global_until = 0.0
        _counters["requests"] = 0
        _counters["rate_limited"] = 0
        _counters["deferred"] = 0
        _counters["slept"] = 0.0
