"""
py/jsearch.py — live JSearch (RapidAPI) client (renamed from the source
project's earlier live client, matching py/adzuna.py's same renaming —
this project doesn't keep a separate mock module alongside it).

Confirmed live against the /search-v2 endpoint during testing — the
older /search endpoint returns 404, it was deprecated on RapidAPI's
side. Auth is header-based (X-RapidAPI-Key), not URL params like Adzuna.
Cursor-paginated, not page-numbered — pass back the cursor from the
previous response's data.cursor to get the next page; None/empty means
no more results.

Timeout is 59s, not the usual 15s — search-v2 does live aggregation
under the hood (not a pre-indexed lookup like Adzuna), and real testing
showed successful calls already taking up to 12s. A tight timeout was
killing entire workflows over normal latency variance, not real
failures. A timeout gets exactly ONE retry at the same 59s limit, then
fails — if the vendor is genuinely this slow twice in a row, retrying
further just burns quota for no benefit.

Transient 5xx errors are retried with backoff (unchanged, same pattern
as py/adzuna.py). 4xx errors (bad key, bad query) are not retried,
since those won't fix themselves. With no key configured at all, no request
is sent: real_search raises a clear RuntimeError first. A 429 raises JSearchQuotaExceeded with
a message built by _describe_429 (monthly quota used up / rate limit hit /
quota not known, plus RapidAPI's own message text, masked).
"""

import re
import time
import requests
from py.jsearch_config import JSEARCH_API_KEY

URL = 'https://jsearch.p.rapidapi.com/search-v2'

REQUEST_TIMEOUT = 59
MAX_TIMEOUT_RETRIES = 1  # one retry on a slow/no response, then fail — not a backoff loop
MAX_RETRIES = 3           # for 5xx errors specifically
RETRY_DELAY_SECONDS = 5   # doubles each retry: 5s, 10s, 20s


class JSearchQuotaExceeded(RuntimeError):
    """Raised specifically when RapidAPI returns 429 for this subscription.
    RapidAPI uses 429 both for a used-up monthly quota AND for too many
    requests in a short window, so the message (see _describe_429) says
    which one the quota header points to, or that it is not known.
    Kept distinct from the generic RuntimeError other 4xx/5xx errors raise
    so callers (workflow_engine) can choose to gracefully stop remaining
    JSearch fetch work instead of failing the whole workflow outright.

    .kind says WHICH 429 it was, decided from the reply content (the status
    code is always 429): 'subscription' = plan quota used up (header
    says 0 left, or the message talks about the quota/plan); 'rate_limit'
    = "Too many requests" (a short-window limit, worth waiting out);
    'other' = any other 429."""
    def __init__(self, message, kind='other'):
        super().__init__(message)
        self.kind = kind


def _redact(message):
    return re.sub(r'(key["\']?\s*[:=]\s*["\']?)[\w-]+', r'\1***', message, flags=re.IGNORECASE)


def _mask_key(text):
    """_redact()'s key-like patterns, plus the exact API key value itself
    in case it ever appears in text we log."""
    text = _redact(text)
    if JSEARCH_API_KEY:
        text = text.replace(JSEARCH_API_KEY, '***')
    return text


def _describe_429(response):
    """Plain-words reason AND kind for a 429, from RapidAPI's quota header
    and the reply's own 'message' text (at most 200 characters, masked).
    Returns (text, kind). Header 0 -> monthly quota used up. Header above
    0 -> rate limit hit, quota left shown. Header missing/unreadable ->
    says quota not known instead of guessing. kind: 'subscription' if the
    header is 0 or the message mentions quota/upgrade/exceeded; else
    'rate_limit' if the message says "too many"; else 'other'.
    Never raises."""
    remaining = None
    message = ''
    if response is not None:
        try:
            raw = response.headers.get('X-RateLimit-Requests-Remaining')
            if raw is not None and str(raw).strip().isdigit():
                remaining = int(str(raw).strip())
        except Exception:
            remaining = None
        try:
            body = response.json()
            if isinstance(body, dict):
                message = str(body.get('message') or '')
        except Exception:
            message = ''
    if remaining == 0:
        text = 'JSearch monthly quota used up (HTTP 429)'
    elif remaining is not None:
        text = 'JSearch rate limit hit (HTTP 429), quota left: ' + str(remaining)
    else:
        text = 'JSearch refused the request (HTTP 429), quota not known'
    message = _mask_key(' '.join(message.split()))[:200]
    if message:
        text += ' - RapidAPI says: ' + message
    low = message.lower()
    if remaining == 0 or any(w in low for w in ('quota', 'upgrade', 'exceeded')):
        kind = 'subscription'
    elif 'too many' in low:
        kind = 'rate_limit'
    else:
        kind = 'other'
    return text, kind


def real_search(query, country='in', cursor=None):
    # No key configured: stop here, before any request leaves this PC.
    # Without this the call goes out keyless and RapidAPI's gateway
    # answers 401 or 429 more or less at random (seen in QA), which looks
    # like a quota problem and is not. A plain RuntimeError (not
    # JSearchQuotaExceeded) so the workflow ends Failed with a clear
    # reason and no Pass button. The message never contains the key.
    if JSEARCH_API_KEY is None or not str(JSEARCH_API_KEY).strip():
        raise RuntimeError('JSearch API key is missing - set JSEARCH_API_KEY in the vault .env file '
                           '(no request was sent to JSearch)')
    headers = {
        'X-RapidAPI-Key': JSEARCH_API_KEY,
        'X-RapidAPI-Host': 'jsearch.p.rapidapi.com',
    }
    params = {'query': query, 'country': country}
    if cursor:
        params['cursor'] = cursor

    delay = RETRY_DELAY_SECONDS
    timeout_retries_used = 0
    attempt = 1

    while True:
        try:
            response = requests.get(URL, headers=headers, params=params, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            data = response.json()
            # RapidAPI returns quota info as headers on every response —
            # free to read, no extra API call. Guarded with .get() so a
            # missing/renamed header just means no quota info this call,
            # never a crash.
            limit = response.headers.get('X-RateLimit-Requests-Limit')
            remaining = response.headers.get('X-RateLimit-Requests-Remaining')
            if limit is not None and remaining is not None:
                data['_quota'] = {'limit': limit, 'remaining': remaining}
            return data
        except requests.exceptions.Timeout as e:
            if timeout_retries_used < MAX_TIMEOUT_RETRIES:
                timeout_retries_used += 1
                continue  # one immediate retry, same 59s timeout, no backoff delay
            raise RuntimeError('JSearch API request timed out after ' + str(REQUEST_TIMEOUT) +
                                's (retried once, still no response): ' + _redact(str(e)))
        except requests.exceptions.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if status == 429:
                text, kind = _describe_429(e.response)
                raise JSearchQuotaExceeded(text, kind)
            if status is not None and 500 <= status < 600 and attempt < MAX_RETRIES:
                time.sleep(delay)
                delay *= 2
                attempt += 1
                continue
            raise RuntimeError('JSearch API request failed (' + type(e).__name__ + '): ' + _redact(str(e)))
        except requests.exceptions.RequestException as e:
            raise RuntimeError('JSearch API request failed (' + type(e).__name__ + '): ' + _redact(str(e)))
