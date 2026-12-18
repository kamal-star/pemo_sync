# Copyright (c) 2026, Designsmith and contributors
# For license information, please see license.txt
"""
Thin client for the Pemo External API (v1).

Facts from Pemo's OpenAPI spec (v1.2.0) that shape this code:
  - Auth (since Dec 2026): OAuth 2.0 client credentials -> 1-hour Bearer token,
    from POST <host>/oauth/token. The old single `apiKey` header is still
    supported for existing keys. Both are environment-bound: sandbox credentials
    do not work against production.
  - Listings are page based, `limit` is capped at 50, and there is NO total
    count: keep paging until a page comes back shorter than the limit asked for.
  - Records are newest first, so `endDate` must be pinned for the whole run or
    new spend can shift rows between pages.
  - 429 carries an optional Retry-After; 429 and 5xx are retryable, other 4xx
    are terminal.
  - PATCH markAsExported is idempotent, so a retried confirmation is safe.
  - Receipt links are signed CloudFront URLs that expire ~30 minutes after the
    listing response, so they are downloaded page by page, straight away.
"""

import time

import frappe
import requests
from frappe import _

HOSTS = {
    "Production": "https://external-api.pemo.io/v1",
    "Sandbox": "https://external-api-sandbox.pemo.io/v1",
}
PAGE_SIZE = 50
MAX_PAGES = 2000
TIMEOUT = 60
MAX_RETRIES = 5
MAX_BACKOFF = 60
PATCH_CHUNK = 50


class PemoAPIError(Exception):
    pass


class PemoClient:
    """Two auth modes:
    - OAuth 2.0 client credentials (Pemo's current API apps, ids pac_... / pcs_...):
      POST <host>/oauth/token with HTTP Basic + grant_type=client_credentials gives a
      bearer token valid for 1 hour, no refresh token. The token is cached in Redis
      (the token endpoint allows only 30 requests a minute per IP) and re-requested
      once when a call comes back 401.
    - Legacy `apiKey` header, used when no Client ID is set (Designsmith's existing key).
    """

    def __init__(self, settings=None):
        settings = settings or frappe.get_single("Pemo Settings")
        environment = settings.environment or "Production"
        self.base_url = HOSTS.get(environment, HOSTS["Production"])
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})

        self.client_id = (settings.get("client_id") or "").strip()
        if self.client_id:
            self.client_secret = settings.get_password("client_secret", raise_exception=False)
            if not self.client_secret:
                frappe.throw(_("Set the Client Secret in Pemo Settings first."))
            self.token_url = self.base_url.rsplit("/v1", 1)[0] + "/oauth/token"
            self.cache_key = "pemo_sync:token:{0}:{1}".format(environment, self.client_id)
            self._set_bearer(self._token())
        else:
            key = settings.get_password("api_key", raise_exception=False)
            if not key:
                frappe.throw(_("Set the Client ID and Client Secret (or a legacy API Key) in Pemo Settings first."))
            self.session.headers.update({"apiKey": key})

    # ------------------------------------------------------------------ #
    # OAuth
    # ------------------------------------------------------------------ #
    def _token(self, force=False):
        cache = frappe.cache()
        if not force:
            cached = cache.get_value(self.cache_key)
            if cached:
                return cached
        try:
            response = requests.post(
                self.token_url,
                auth=(self.client_id, self.client_secret),
                data={"grant_type": "client_credentials"},
                headers={"Accept": "application/json"},
                timeout=TIMEOUT,
            )
        except requests.RequestException as e:
            raise PemoAPIError(_("Could not reach the Pemo token endpoint: {0}").format(e))
        if response.status_code >= 400:
            raise PemoAPIError(
                _("Pemo token request failed with HTTP {0}: {1}. Check the Client ID / Secret and that the API app belongs to the {2} environment.").format(
                    response.status_code, _error_message(response), "Sandbox" if "sandbox" in self.token_url else "Production"
                )
            )
        body = response.json() if response.content else {}
        token = body.get("access_token")
        if not token:
            raise PemoAPIError(_("Pemo token response had no access_token."))
        expires_in = int(body.get("expires_in") or 3600)
        # renew 5 minutes early so a long run never sends an expired token
        cache.set_value(self.cache_key, token, expires_in_sec=max(60, expires_in - 300))
        return token

    def _set_bearer(self, token):
        self.session.headers["Authorization"] = "Bearer " + token

    # ------------------------------------------------------------------ #
    # Transactions
    # ------------------------------------------------------------------ #
    def iter_transaction_pages(self, start_iso, end_iso, export_status="readyToExport"):
        """Yield one page (a list of transaction dicts) at a time.

        Yielding per page lets the caller download that page's receipts while
        their signed links are still fresh.
        """
        page = 1
        while page <= MAX_PAGES:
            data = self._request(
                "GET",
                "/transactions",
                params={
                    "startDate": start_iso,
                    "endDate": end_iso,
                    "exportStatus": export_status,
                    "page": page,
                    "limit": PAGE_SIZE,
                },
            )
            rows = (data or {}).get("transactions") or []
            yield rows
            if len(rows) < PAGE_SIZE:
                return
            page += 1
        raise PemoAPIError(_("Pemo returned more than {0} pages; narrow the date range.").format(MAX_PAGES))

    def mark_transactions_exported(self, transaction_ids):
        ids = [i for i in dict.fromkeys(transaction_ids) if i]
        for start in range(0, len(ids), PATCH_CHUNK):
            self._request(
                "PATCH",
                "/transactions",
                json={"operation": "markAsExported", "transactionIds": ids[start : start + PATCH_CHUNK]},
            )
        return len(ids)

    # ------------------------------------------------------------------ #
    # Receipts
    # ------------------------------------------------------------------ #
    @staticmethod
    def download(url):
        """Fetch a signed receipt URL. Returns (bytes, content_type).

        Deliberately NOT sent through self.session: the apiKey / Bearer header
        must not leak to the CDN.
        """
        response = requests.get(url, timeout=TIMEOUT)
        response.raise_for_status()
        if not response.content:
            raise PemoAPIError(_("Receipt download returned an empty file."))
        return response.content, (response.headers.get("content-type") or "").split(";")[0].strip()

    # ------------------------------------------------------------------ #
    # Plumbing
    # ------------------------------------------------------------------ #
    def _request(self, method, path, **kwargs):
        url = self.base_url + path
        last_error = None
        token_renewed = False
        for attempt in range(MAX_RETRIES):
            try:
                response = self.session.request(method, url, timeout=TIMEOUT, **kwargs)
            except requests.RequestException as e:
                last_error = str(e)
                time.sleep(min(2**attempt, MAX_BACKOFF))
                continue

            if response.status_code == 401 and self.client_id and not token_renewed:
                # cached token expired or was revoked: get a fresh one and retry once
                token_renewed = True
                self._set_bearer(self._token(force=True))
                continue

            if response.status_code == 429 or response.status_code >= 500:
                last_error = f"HTTP {response.status_code}"
                time.sleep(_retry_after(response, attempt))
                continue

            if response.status_code >= 400:
                raise PemoAPIError(
                    _("Pemo {0} {1} failed with HTTP {2}: {3}").format(
                        method, path, response.status_code, _error_message(response)
                    )
                )
            return response.json() if response.content else {}

        raise PemoAPIError(
            _("Pemo {0} {1} still failing after {2} attempts: {3}").format(method, path, MAX_RETRIES, last_error)
        )


def _retry_after(response, attempt):
    try:
        return min(int(response.headers.get("Retry-After")), MAX_BACKOFF)
    except (TypeError, ValueError):
        return min(2**attempt, MAX_BACKOFF)


def _error_message(response):
    try:
        body = response.json()
        return body.get("message") or body.get("code") or response.text[:300]
    except ValueError:
        return response.text[:300]
