"""Reed.co.uk transport: plain curl_cffi with browser-impersonated TLS. No
browser, no login, no token (validated 2026-10-14 from direct Indian egress:
every surface below answered 200 on the first try; Cloudflare sits in front
without a challenge for Chrome TLS, only its analytics beacon is present).

Upstream surfaces (all on https://www.reed.co.uk):

  * JOBS (Next.js app "web-jobseeker-jobs")
      /jobs/{slug}?...                  search / sector / employer listing pages.
        The page's __NEXT_DATA__ carries pageProps.searchResults (count, 25..100
        job rows as JSON, promoted rows, facets, similar searches, location
        substitutes) + pageProps.criteria (the normalised query) + the filter
        option lists. `take=N` (1..100) sets the page size, `pageno` the page.
        An employer listing is /jobs/{name}/p{profile_id} (same template).
      /jobs/{slug}/{job_id}             job page: pageProps.consolidatedJobDetails
        (jobDetails in full, similarJobs, similarSearches, recommendedCourses).
        An expired or unknown id answers HTTP 410 with notFoundReason JOB_EXPIRED.
      /company-profile/{Name}-{id}      pageProps.companyProfileDetails (404 when unknown).
      /api/location/getlocationsukonlyautocomplete?term=   JSON list of places
      /api/search/getjobtaxonomyautocomplete?term=         JSON list of job titles
  * RECRUITER DIRECTORY (server-rendered)
      /recruiterdirectory[/agencies|/direct][/{specialism}][/{location}]?keywords=&pageno=
  * SALARY (server-rendered)
      /average-salary/average-{title}-salary[-in-{place}]
  * REED COURSES (server-rendered ASP.NET + Vue islands; every page hands its
    Vue app a JSON blob through `m.init({...})` in an inline module script)
      /courses/all?keywords=&location=&... or /courses/{subject}?...   search
      /courses/{slug}/{course_id}       course page (init blob: Q&A, classrooms, GA item)
      /courses/coursereview/providercoursereviews?providerId=&courseId=&page=&pageSize=&sortBy=
      /courses/provider-profiles/search?searchText=&page=&pageSize=
      /courses/provider-profiles/{slug}  provider profile page
      /courses/{slug}/p{provider_id}     provider course listing
      /courses/api/location/autocomplete?term=

Blocks: none seen. Defensive handling only — a 403 / 429, or HTML where JSON
is expected, moves the sessions one fallback step down for
config.REED_BLOCK_COOLDOWN seconds: since 2026-11-11 first to the London gateway
exit (config.REED_FALLBACK_EXIT = "gateway:gb", exit_gateway.py: a fresh
gateway address on nearly every request; the numbers are in config.py's Reed
block), and only when that is refused too to a sticky residential GB exit
(config.REED_FALLBACK_PROXY_COUNTRY). A call the gateway keeps failing makes
its LAST retry on the residential exit, for that call only. When the
cooldown ends the next call is back on the server's own IP. The same shape
as the vinted / woolworths / soundcloud transports.

Failure taxonomy (scraper_errors, mapped to HTTP by route_glue):
  ReedUpstreamError  transport failure / 5xx            — retryable
  ReedBlocked        403 / 429 / challenge page         — retryable on a new exit
  ReedBadRequest     upstream 400                       — never retried
  ReedNotFound       404 / 410 / missing entity         — never retried
"""
import json
import fastjson
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import egress
from scraper_errors import BadRequest, Blocked, NotFound, UpstreamError
from scraper_utils import debug, fanout, ladder, retry, sessions

SITE = "https://www.reed.co.uk"
IMPERSONATE = "chrome"
TIMEOUT = 60
FANOUT_WORKERS = 12

PAGE_HEADERS = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "accept-language": egress.site_accept_language("reed"),
    "upgrade-insecure-requests": "1",
}
JSON_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": egress.site_accept_language("reed"),
    "x-requested-with": "XMLHttpRequest",
    "referer": SITE + "/",
}

_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)
_INIT_RE = re.compile(r"import\('(/courses/resources/js-build/([a-z.-]+)\.js[^']*)'\)\.then\(function\(m\) "
                      r"\{ if \(m\.init\) \{ m\.init\((\{.*?\})\); \} \}\);", re.S)
_CHALLENGE_RE = re.compile(r"cf-mitigated|_cf_chl_opt|Just a moment|Access Denied|Pardon Our Interruption", re.I)


class ReedUpstreamError(UpstreamError):
    """Transport failure or 5xx — retryable."""


class ReedBlocked(ReedUpstreamError, Blocked):
    """403 / 429 or a challenge page — retryable on a fresh exit."""


class ReedBadRequest(BadRequest):
    """Upstream 400 — the params were rejected. Never retried."""


class ReedNotFound(NotFound):
    """Entity / page does not exist (404, 410, JOB_EXPIRED) — never retried."""


# ---- sessions ------------------------------------------------------------------
# One session per worker thread (egress.new_session: curl_cffi, or the gateway
# exit's look-alike). Direct egress by default; after a block the sessions
# move down the fallback steps (config.reed_fallback_exits(): the London gateway
# exit, then a sticky residential exit) until `_fallback_until`, then go
# back to direct.
_local = threading.local()
_fallback_until = 0.0
_fallback_step = 1              # which fallback exit serves while the cooldown runs (1 = the first)
_fallback_lock = threading.Lock()


def _gateway_step(step):
    """True when fallback step `step` is the gateway exit with another exit
    configured behind it."""
    exits = config.reed_fallback_exits()
    return 0 < step < len(exits) and bool(config.gateway_exit(exits[step - 1]))


def _step():
    """The fallback step a session built NOW rides: 0 = the configured exit
    (the server's own IP), 1, 2 = config.reed_fallback_proxy(step) while the
    cooldown runs; one step past the gateway for the last retry of a call
    (_retrying)."""
    return ladder.current_step(_fallback_step, _fallback_until, _local, _gateway_step)


def _proxy_for_new_session(step=None):
    forced = config.reed_proxy()
    if forced:
        return forced
    step = _step() if step is None else step
    return config.reed_fallback_proxy(step) if step else None


def _session():
    sess = getattr(_local, "session", None)
    step = _step()
    if sess is not None and getattr(sess, "_reed_step", 0) != step:
        # 2026-11-11: a session follows its step. Before, a thread that took a
        # fallback exit during a cooldown stayed on it until that exit failed.
        _drop_session()
        sess = None
    if sess is None:
        # None (direct), a proxy URL, or the gateway exit ("gateway:gb")
        exit = _proxy_for_new_session(step)
        sess = egress.new_session(exit, impersonate=IMPERSONATE)
        sess._reed_step = step
        # a session on a country's exit ("gateway:gb", a GB residential port)
        # announces that country's language; the others keep the
        # module-level headers (the policy's first tier)
        sess._reed_language = egress.accept_language(exit) if egress.exit_country(exit) else None
        _local.session = sess
    return sess


def _exit_headers(sess, headers):
    """`headers` with the Accept-Language of the session's exit."""
    language = getattr(sess, "_reed_language", None)
    return {**headers, "accept-language": language} if language else headers


def _drop_session():
    sessions.drop(_local)


def _note_block():
    """The exit this thread's session rides was refused: new sessions move
    one fallback step down for a cooldown (own IP -> the gateway exit ->
    residential; on the last step they stay there, each on a fresh exit)."""
    global _fallback_until, _fallback_step
    exits = config.reed_fallback_exits()
    if not exits:
        return
    own = getattr(getattr(_local, "session", None), "_reed_step", _step())
    if getattr(_local, "past_gateway", False) and own > (_fallback_step if time.time() < _fallback_until else 0):
        # the exit borrowed behind the gateway for this call's last retry
        # (_retrying) was refused: no verdict on the gateway, the step stays
        return
    step = min(own + 1, len(exits))
    with _fallback_lock:
        if time.time() >= _fallback_until or step > _fallback_step:
            _fallback_step = step
        _fallback_until = time.time() + config.REED_BLOCK_COOLDOWN
    if len(exits) > 1:      # how often each step is refused is the number to watch
        print(f"reed: exit refused, sessions on fallback step {_fallback_step} "
              f"({exits[_fallback_step - 1]}) for {config.REED_BLOCK_COOLDOWN} s")


def dump_debug(name, text):
    debug.dump("REED_DEBUG_DIR", name, text, encoding="utf-8")


# ---- requests --------------------------------------------------------------------

def _retrying(fn):
    """Run fn() under the shared retry policy, each retry on a fresh session
    / exit. While the sessions are on the gateway exit step the LAST retry of
    a call rides the next step (the residential exit), for that call only:
    a gateway failure then costs latency, not the call."""
    return retry.run_flagged(fn, config, ReedUpstreamError, lambda e: _drop_session(), _local)


def clean_params(params):
    """Drop None / empty values; lists become comma strings; booleans become
    the site's lower-case `true` (a false flag is simply not sent)."""
    query = {}
    for key, value in (params or {}).items():
        if value is None or value == "" or value == [] or value is False:
            continue
        if value is True:
            value = "true"
        elif isinstance(value, (list, tuple)):
            value = ",".join(str(v) for v in value)
        query[key] = value
    return query


def _url(path):
    return path if path.startswith("http") else SITE + path


def get_page(path, params=None, *, label=None, not_found_status=(404, 410)):
    """GET one HTML page. 404 / 410 raise ReedNotFound; 403 / 429 and
    challenge pages are blocks; anything else non-200 is upstream."""
    label = label or path
    query = clean_params(params)

    def once():
        sess = _session()
        try:
            resp = sess.get(_url(path), params=query, headers=_exit_headers(sess, PAGE_HEADERS), timeout=TIMEOUT,
                            allow_redirects=True)
        except Exception as e:
            raise ReedUpstreamError(f"request failed: {type(e).__name__}: {e}")
        finally:
            sess.cookies.clear()
        status = resp.status_code
        body = resp.text or ""
        if status in not_found_status:
            # a Next.js 404/410 still carries __NEXT_DATA__; callers read the reason
            return status, body, str(resp.url)
        if status in (403, 429) or (status == 200 and _CHALLENGE_RE.search(body[:4000])):
            dump_debug("blocked", body)
            _note_block()
            raise ReedBlocked(f"HTTP {status} on {label}")
        if status == 400:
            raise ReedBadRequest(f"upstream rejected {label}")
        if status != 200:
            raise ReedUpstreamError(f"HTTP {status} on {label}")
        if not body.strip():
            raise ReedUpstreamError(f"empty body on {label}")
        return status, body, str(resp.url)

    return _retrying(once)


def get_html(path, params=None, *, label=None):
    """GET one HTML page that must exist (404 / 410 -> ReedNotFound)."""
    label = label or path
    status, body, _ = get_page(path, params, label=label)
    if status != 200:
        raise ReedNotFound(f"{label} not found")
    return body


def get_json(path, params=None, *, label=None, referer=None):
    """GET one JSON route. HTML where JSON is expected is a block."""
    label = label or path
    query = clean_params(params)
    headers = dict(JSON_HEADERS)
    if referer:
        headers["referer"] = referer

    def once():
        sess = _session()
        try:
            resp = sess.get(_url(path), params=query, headers=_exit_headers(sess, headers), timeout=TIMEOUT,
                            allow_redirects=True)
        except Exception as e:
            raise ReedUpstreamError(f"request failed: {type(e).__name__}: {e}")
        finally:
            sess.cookies.clear()
        status = resp.status_code
        body = resp.text or ""
        if status == 404:
            raise ReedNotFound(f"{label} not found")
        if status in (403, 429):
            dump_debug("blocked", body)
            _note_block()
            raise ReedBlocked(f"HTTP {status} on {label}")
        if status == 400:
            raise ReedBadRequest(f"upstream rejected {label}")
        if status == 204:
            return None
        if status != 200:
            raise ReedUpstreamError(f"HTTP {status} on {label}")
        if not body.strip():
            return None
        if not body.lstrip().startswith(("{", "[")):
            dump_debug("nonjson", body)
            raise ReedBlocked(f"{label} returned HTML, not JSON")
        try:
            return resp.json()
        except Exception:
            dump_debug("badjson", body)
            raise ReedUpstreamError(f"could not parse JSON from {label}")

    return _retrying(once)


# ---- embedded data ---------------------------------------------------------------

def next_data(html):
    """The Next.js __NEXT_DATA__ object of a jobs page (None when absent)."""
    match = _NEXT_DATA_RE.search(html or "")
    if not match:
        return None
    try:
        return fastjson.loads(match.group(1))
    except json.JSONDecodeError:
        return None


def page_props(html, label="page"):
    data = next_data(html)
    props = (data or {}).get("props", {}).get("pageProps") if isinstance(data, dict) else None
    if not isinstance(props, dict):
        dump_debug("no_next_data", html)
        raise ReedUpstreamError(f"{label} carried no page data (layout changed?)")
    return props


def init_blobs(html):
    """{bundle name: init payload} of a Reed Courses page, e.g.
    'course-view.view', 'course-search.index', 'provider-profile.details'."""
    out = {}
    for match in _INIT_RE.finditer(html or ""):
        try:
            out[match.group(2)] = fastjson.loads(match.group(3))
        except json.JSONDecodeError:
            continue
    return out


# ---- fan-out ------------------------------------------------------------------------
_pool = ThreadPoolExecutor(max_workers=FANOUT_WORKERS, thread_name_prefix="reed")


def run_parallel(fns):
    return fanout.on_pool(_pool, fns)


def gather(mapping, optional=()):
    """{key: callable} in parallel -> {key: result}. Keys named in
    `optional` yield None instead of failing the set when they raise any
    scraper error (an enrichment must not sink the endpoint)."""
    return fanout.gather_optional(run_parallel, mapping, optional, (UpstreamError, BadRequest, NotFound))


if __name__ == "__main__":
    # Smoke test: python reed/fetch.py [keywords] [location]
    kw = sys.argv[1] if len(sys.argv) > 1 else "python developer"
    loc = sys.argv[2] if len(sys.argv) > 2 else "london"
    props = page_props(get_html("/jobs", {"keywords": kw, "location": loc, "take": 3}))
    results = props["searchResults"]
    print("search:", results["count"], [(j["jobDetail"]["jobId"], j["jobDetail"]["jobTitle"]) for j in results["jobs"]])
    job_id = results["jobs"][0]["jobDetail"]["jobId"]
    job = page_props(get_html(f"/jobs/x/{job_id}"))["consolidatedJobDetails"]["jobDetails"]
    print("job:", job["id"], job["title"], job["jobSalary"]["displaySalary"])
    print("places:", get_json("/api/location/getlocationsukonlyautocomplete", {"term": "lee"})[:3])
